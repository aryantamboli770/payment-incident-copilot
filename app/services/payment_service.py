from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import time
from typing import Any
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import DB_EXCEPTIONS

from app.logging_config import log_event, merchant_id_ctx, payment_id_ctx
from app.metrics import (
    DB_ERRORS_TOTAL,
    GATEWAY_CALL_DURATION_SECONDS,
    IDEMPOTENCY_CONFLICTS_TOTAL,
    IDEMPOTENCY_REPLAYS_TOTAL,
    PAYMENTS_TOTAL,
    record_redis_fallback,
)
from app.models import Payment, Refund
from app.schemas import (
    PaymentCreateRequest,
    PaymentResponse,
    RefundCreateRequest,
    RefundResponse,
)
from app.services import ledger_service
from app.services.gateway import GatewayTimeoutError, PaymentGateway
from app.services.idempotency import (
    IdempotencyConflictError,
    IdempotencyMismatchError,
    IdempotencyService,
    compute_request_hash,
)
from app.services.rate_limit import FixedWindowRateLimiter
from app.services.state_machine import InvalidStateTransitionError, PaymentStatus, transition_payment

logger = logging.getLogger("payment_copilot.payments")


class PaymentNotFoundError(Exception):
    """Raised when a requested payment does not exist."""


class RefundAmountExceededError(Exception):
    """Raised when a refund exceeds the remaining refundable amount."""


@dataclass(frozen=True, slots=True)
class ServiceResult:
    status_code: int
    body: dict[str, Any]
    idempotent_replay: bool = False
    payment_id: UUID | None = None


class PaymentService:
    """Core orchestration for payments and refunds."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        idempotency: IdempotencyService,
        rate_limiter: FixedWindowRateLimiter,
        gateway: PaymentGateway,
    ) -> None:
        self.session = session
        self.idempotency = idempotency
        self.rate_limiter = rate_limiter
        self.gateway = gateway

    async def _get_refunded_total(self, payment_id: UUID) -> int:
        stmt = select(func.coalesce(func.sum(Refund.amount_minor), 0)).where(
            Refund.payment_id == payment_id
        )
        return int((await self.session.execute(stmt)).scalar_one())

    def _serialize_payment(self, payment: Payment, refunded_amount_minor: int = 0) -> dict[str, Any]:
        payload = PaymentResponse(
            id=payment.id,
            idempotency_key=payment.idempotency_key,
            merchant_id=payment.merchant_id,
            amount_minor=payment.amount_minor,
            currency=payment.currency,
            status=payment.status,
            failure_reason=payment.failure_reason,
            refunded_amount_minor=refunded_amount_minor,
            created_at=payment.created_at,
            updated_at=payment.updated_at,
        )
        return jsonable_encoder(payload)

    def _serialize_refund(self, refund: Refund, payment_status: str) -> dict[str, Any]:
        payload = RefundResponse(
            id=refund.id,
            payment_id=refund.payment_id,
            idempotency_key=refund.idempotency_key,
            amount_minor=refund.amount_minor,
            status=refund.status,
            payment_status=payment_status,
            created_at=refund.created_at,
        )
        return jsonable_encoder(payload)

    def _log_db_error(self, operation: str, exc: Exception) -> None:
        DB_ERRORS_TOTAL.labels(operation=operation).inc()
        short_msg = str(exc).splitlines()[0][:200] if str(exc) else ""
        log_event(
            logger,
            logging.ERROR,
            "db_error",
            "Database error during payment operation",
            operation=operation,
            error_class=type(exc).__name__,
            error_message=short_msg,
        )

    async def _replay_payment_from_db(
        self,
        *,
        existing: Payment,
        idempotency_key: str,
        request_hash: str,
    ) -> ServiceResult:
        payment_id_ctx.set(str(existing.id))
        record_redis_fallback("idempotency_lookup")

        if existing.request_hash != request_hash:
            IDEMPOTENCY_CONFLICTS_TOTAL.labels(type="payload_mismatch").inc()
            log_event(
                logger,
                logging.WARNING,
                "idempotency_payload_mismatch",
                "Idempotency-Key reused with a different payload (Postgres fallback)",
                scope="payment",
                source="postgres",
            )
            raise IdempotencyMismatchError("Idempotency-Key reused with a different request payload")

        if existing.status in (PaymentStatus.CREATED, PaymentStatus.PROCESSING):
            IDEMPOTENCY_CONFLICTS_TOTAL.labels(type="in_flight").inc()
            log_event(
                logger,
                logging.WARNING,
                "idempotency_conflict",
                "Concurrent payment with same Idempotency-Key is in flight (Postgres fallback)",
                scope="payment",
                source="postgres",
            )
            raise IdempotencyConflictError("A request with this Idempotency-Key is currently in progress")

        if existing.status == PaymentStatus.FAILED and existing.failure_reason == "gateway_timeout":
            status_code = 504
            body: dict[str, Any] = {
                "detail": "Gateway timeout",
                "payment_id": str(existing.id),
                "status": existing.status,
            }
        else:
            status_code = 201
            refunded_total = await self._get_refunded_total(existing.id)
            body = self._serialize_payment(existing, refunded_amount_minor=refunded_total)

        IDEMPOTENCY_REPLAYS_TOTAL.inc()
        log_event(
            logger,
            logging.INFO,
            "idempotency_replay",
            "Serving replayed payment response from Postgres fallback",
            scope="payment",
            source="postgres",
        )
        await self.idempotency.save_response(
            scope="payment",
            key=idempotency_key,
            request_hash=request_hash,
            status_code=status_code,
            body=body,
        )
        return ServiceResult(
            status_code=status_code,
            body=body,
            idempotent_replay=True,
            payment_id=existing.id,
        )

    async def create_payment(
        self,
        *,
        idempotency_key: str,
        request: PaymentCreateRequest,
    ) -> ServiceResult:
        merchant_id_ctx.set(request.merchant_id)
        await self.rate_limiter.check_and_increment(request.merchant_id)

        request_hash = compute_request_hash(request.model_dump())

        cached = await self.idempotency.get_cached_response(
            scope="payment",
            key=idempotency_key,
            request_hash=request_hash,
        )
        if cached is not None:
            pid = cached.body.get("id") or cached.body.get("payment_id")
            if pid:
                payment_id_ctx.set(str(pid))
            return ServiceResult(
                status_code=cached.status_code,
                body=cached.body,
                idempotent_replay=True,
                payment_id=UUID(pid) if pid else None,
            )

        lock_token, raced_cached = await self.idempotency.acquire_lock(
            scope="payment",
            key=idempotency_key,
            request_hash=request_hash,
        )
        if raced_cached is not None:
            pid = raced_cached.body.get("id") or raced_cached.body.get("payment_id")
            if pid:
                payment_id_ctx.set(str(pid))
            return ServiceResult(
                status_code=raced_cached.status_code,
                body=raced_cached.body,
                idempotent_replay=True,
                payment_id=UUID(pid) if pid else None,
            )

        try:
            payment_id: UUID | None = None
            try:
                async with self.session.begin():
                    existing = (
                        await self.session.execute(
                            select(Payment).where(Payment.idempotency_key == idempotency_key)
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        return await self._replay_payment_from_db(
                            existing=existing,
                            idempotency_key=idempotency_key,
                            request_hash=request_hash,
                        )

                    processing_status = transition_payment(
                        PaymentStatus.CREATED,
                        PaymentStatus.PROCESSING,
                    )
                    payment = Payment(
                        idempotency_key=idempotency_key,
                        request_hash=request_hash,
                        merchant_id=request.merchant_id,
                        amount_minor=request.amount_minor,
                        currency=request.currency,
                        status=processing_status.value,
                    )
                    self.session.add(payment)
                    await self.session.flush()
                    payment_id = payment.id
            except IntegrityError:
                try:
                    async with self.session.begin():
                        existing = (
                            await self.session.execute(
                                select(Payment).where(Payment.idempotency_key == idempotency_key)
                            )
                        ).scalar_one_or_none()
                        if existing is None:
                            raise
                        return await self._replay_payment_from_db(
                            existing=existing,
                            idempotency_key=idempotency_key,
                            request_hash=request_hash,
                        )
                except DB_EXCEPTIONS as exc:
                    self._log_db_error("create_payment_fallback", exc)
                    raise
            except DB_EXCEPTIONS as exc:
                self._log_db_error("create_payment", exc)
                raise

            assert payment_id is not None
            payment_id_ctx.set(str(payment_id))
            log_event(
                logger,
                logging.INFO,
                "payment_created",
                "Payment record created and moved to processing",
                amount_minor=request.amount_minor,
                currency=request.currency,
            )

            gw_start = time.perf_counter()
            try:
                gateway_result = await self.gateway.charge(
                    payment_id=payment_id,
                    merchant_id=request.merchant_id,
                    amount_minor=request.amount_minor,
                    currency=request.currency,
                    payment_token=request.payment_token,
                )
            except GatewayTimeoutError:
                GATEWAY_CALL_DURATION_SECONDS.labels(outcome="timeout").observe(
                    time.perf_counter() - gw_start
                )
                PAYMENTS_TOTAL.labels(status="timeout").inc()
                log_event(
                    logger,
                    logging.ERROR,
                    "gateway_timeout",
                    "Upstream gateway timed out while charging payment",
                )
                try:
                    async with self.session.begin():
                        locked_payment = (
                            await self.session.execute(
                                select(Payment).where(Payment.id == payment_id).with_for_update()
                            )
                        ).scalar_one()
                        locked_payment.status = transition_payment(
                            locked_payment.status,
                            PaymentStatus.FAILED,
                        ).value
                        locked_payment.failure_reason = "gateway_timeout"
                        locked_payment.updated_at = datetime.now(timezone.utc)
                except DB_EXCEPTIONS as exc:
                    self._log_db_error("payment_timeout_update", exc)
                    raise

                log_event(
                    logger,
                    logging.WARNING,
                    "payment_failed",
                    "Payment marked failed due to gateway timeout",
                    failure_reason="gateway_timeout",
                )

                timeout_body: dict[str, Any] = {
                    "detail": "Gateway timeout",
                    "payment_id": str(payment_id),
                    "status": PaymentStatus.FAILED.value,
                }
                await self.idempotency.save_response(
                    scope="payment",
                    key=idempotency_key,
                    request_hash=request_hash,
                    status_code=504,
                    body=timeout_body,
                )
                return ServiceResult(
                    status_code=504,
                    body=timeout_body,
                    idempotent_replay=False,
                    payment_id=payment_id,
                )

            gw_duration = time.perf_counter() - gw_start
            GATEWAY_CALL_DURATION_SECONDS.labels(
                outcome="approved" if gateway_result.approved else "declined"
            ).observe(gw_duration)

            try:
                async with self.session.begin():
                    locked_payment = (
                        await self.session.execute(
                            select(Payment).where(Payment.id == payment_id).with_for_update()
                        )
                    ).scalar_one()
                    if gateway_result.approved:
                        locked_payment.status = transition_payment(
                            locked_payment.status,
                            PaymentStatus.SUCCESS,
                        ).value
                        locked_payment.updated_at = datetime.now(timezone.utc)
                        await ledger_service.record_payment_entries(
                            self.session,
                            payment_id=locked_payment.id,
                            amount_minor=locked_payment.amount_minor,
                        )
                    else:
                        locked_payment.status = transition_payment(
                            locked_payment.status,
                            PaymentStatus.FAILED,
                        ).value
                        locked_payment.failure_reason = gateway_result.failure_reason
                        locked_payment.updated_at = datetime.now(timezone.utc)

                    response_body = self._serialize_payment(locked_payment, refunded_amount_minor=0)
            except DB_EXCEPTIONS as exc:
                self._log_db_error("payment_finalize", exc)
                raise

            if gateway_result.approved:
                PAYMENTS_TOTAL.labels(status="success").inc()
                log_event(
                    logger,
                    logging.INFO,
                    "payment_succeeded",
                    "Payment captured successfully",
                    amount_minor=request.amount_minor,
                    currency=request.currency,
                )
            else:
                if gateway_result.failure_reason == "card_declined":
                    PAYMENTS_TOTAL.labels(status="declined").inc()
                    log_event(
                        logger,
                        logging.WARNING,
                        "gateway_declined",
                        "Gateway declined payment charge",
                        failure_reason=gateway_result.failure_reason,
                    )
                else:
                    PAYMENTS_TOTAL.labels(status="failed").inc()
                log_event(
                    logger,
                    logging.WARNING,
                    "payment_failed",
                    "Payment failed after gateway response",
                    failure_reason=gateway_result.failure_reason,
                )

            await self.idempotency.save_response(
                scope="payment",
                key=idempotency_key,
                request_hash=request_hash,
                status_code=201,
                body=response_body,
            )
            return ServiceResult(
                status_code=201,
                body=response_body,
                idempotent_replay=False,
                payment_id=payment_id,
            )
        finally:
            await self.idempotency.release_lock(
                scope="payment",
                key=idempotency_key,
                token=lock_token,
            )

    async def get_payment(self, payment_id: UUID) -> PaymentResponse:
        payment_id_ctx.set(str(payment_id))
        try:
            async with self.session.begin():
                payment = (
                    await self.session.execute(select(Payment).where(Payment.id == payment_id))
                ).scalar_one_or_none()
                if payment is None:
                    raise PaymentNotFoundError(f"Payment {payment_id} not found")
                merchant_id_ctx.set(payment.merchant_id)
                refunded_total = await self._get_refunded_total(payment.id)
                return PaymentResponse(
                    id=payment.id,
                    idempotency_key=payment.idempotency_key,
                    merchant_id=payment.merchant_id,
                    amount_minor=payment.amount_minor,
                    currency=payment.currency,
                    status=payment.status,
                    failure_reason=payment.failure_reason,
                    refunded_amount_minor=refunded_total,
                    created_at=payment.created_at,
                    updated_at=payment.updated_at,
                )
        except DB_EXCEPTIONS as exc:
            self._log_db_error("get_payment", exc)
            raise

    async def _replay_refund_from_db(
        self,
        *,
        existing_refund: Refund,
        payment_id: UUID,
        amount_minor: int,
        idempotency_key: str,
        request_hash: str,
    ) -> ServiceResult:
        record_redis_fallback("idempotency_lookup")
        if existing_refund.payment_id != payment_id or existing_refund.amount_minor != amount_minor:
            IDEMPOTENCY_CONFLICTS_TOTAL.labels(type="payload_mismatch").inc()
            log_event(
                logger,
                logging.WARNING,
                "idempotency_payload_mismatch",
                "Refund Idempotency-Key reused with a different payload (Postgres fallback)",
                scope="refund",
                source="postgres",
            )
            raise IdempotencyMismatchError("Idempotency-Key reused with a different refund payload")

        parent_payment = (
            await self.session.execute(select(Payment).where(Payment.id == existing_refund.payment_id))
        ).scalar_one()
        merchant_id_ctx.set(parent_payment.merchant_id)
        body = self._serialize_refund(existing_refund, payment_status=parent_payment.status)
        IDEMPOTENCY_REPLAYS_TOTAL.inc()
        log_event(
            logger,
            logging.INFO,
            "idempotency_replay",
            "Serving replayed refund response from Postgres fallback",
            scope="refund",
            source="postgres",
        )
        await self.idempotency.save_response(
            scope="refund",
            key=idempotency_key,
            request_hash=request_hash,
            status_code=201,
            body=body,
        )
        return ServiceResult(
            status_code=201,
            body=body,
            idempotent_replay=True,
            payment_id=payment_id,
        )

    async def create_refund(
        self,
        *,
        payment_id: UUID,
        idempotency_key: str,
        request: RefundCreateRequest,
    ) -> ServiceResult:
        payment_id_ctx.set(str(payment_id))
        request_hash = compute_request_hash(
            {"payment_id": str(payment_id), "amount_minor": request.amount_minor}
        )

        cached = await self.idempotency.get_cached_response(
            scope="refund",
            key=idempotency_key,
            request_hash=request_hash,
        )
        if cached is not None:
            return ServiceResult(
                status_code=cached.status_code,
                body=cached.body,
                idempotent_replay=True,
                payment_id=payment_id,
            )

        lock_token, raced_cached = await self.idempotency.acquire_lock(
            scope="refund",
            key=idempotency_key,
            request_hash=request_hash,
        )
        if raced_cached is not None:
            return ServiceResult(
                status_code=raced_cached.status_code,
                body=raced_cached.body,
                idempotent_replay=True,
                payment_id=payment_id,
            )

        try:
            try:
                async with self.session.begin():
                    existing_refund = (
                        await self.session.execute(
                            select(Refund).where(Refund.idempotency_key == idempotency_key)
                        )
                    ).scalar_one_or_none()
                    if existing_refund is not None:
                        return await self._replay_refund_from_db(
                            existing_refund=existing_refund,
                            payment_id=payment_id,
                            amount_minor=request.amount_minor,
                            idempotency_key=idempotency_key,
                            request_hash=request_hash,
                        )

                    payment = (
                        await self.session.execute(
                            select(Payment).where(Payment.id == payment_id).with_for_update()
                        )
                    ).scalar_one_or_none()
                    if payment is None:
                        log_event(
                            logger,
                            logging.WARNING,
                            "refund_rejected",
                            "Refund rejected because payment was not found",
                            reason="payment_not_found",
                        )
                        raise PaymentNotFoundError(f"Payment {payment_id} not found")

                    merchant_id_ctx.set(payment.merchant_id)

                    if payment.status not in (
                        PaymentStatus.SUCCESS.value,
                        PaymentStatus.PARTIALLY_REFUNDED.value,
                    ):
                        log_event(
                            logger,
                            logging.WARNING,
                            "refund_rejected",
                            "Refund rejected due to invalid payment state",
                            reason="invalid_state",
                            current_status=payment.status,
                        )
                        transition_payment(payment.status, PaymentStatus.REFUNDED)

                    already_refunded = await self._get_refunded_total(payment.id)
                    new_total = already_refunded + request.amount_minor
                    if new_total > payment.amount_minor:
                        log_event(
                            logger,
                            logging.WARNING,
                            "refund_rejected",
                            "Refund rejected because amount exceeds remaining refundable balance",
                            reason="amount_exceeded",
                            requested_minor=request.amount_minor,
                            remaining_minor=payment.amount_minor - already_refunded,
                        )
                        raise RefundAmountExceededError(
                            f"Refund amount {request.amount_minor} exceeds remaining refundable amount "
                            f"{payment.amount_minor - already_refunded}"
                        )

                    target_status = (
                        PaymentStatus.REFUNDED
                        if new_total == payment.amount_minor
                        else PaymentStatus.PARTIALLY_REFUNDED
                    )
                    payment.status = transition_payment(payment.status, target_status).value
                    payment.updated_at = datetime.now(timezone.utc)

                    refund = Refund(
                        payment_id=payment.id,
                        idempotency_key=idempotency_key,
                        amount_minor=request.amount_minor,
                        status="succeeded",
                    )
                    self.session.add(refund)
                    await self.session.flush()

                    await ledger_service.record_refund_entries(
                        self.session,
                        payment_id=payment.id,
                        refund_id=refund.id,
                        amount_minor=request.amount_minor,
                    )
                    response_body = self._serialize_refund(refund, payment_status=payment.status)
            except IntegrityError:
                try:
                    async with self.session.begin():
                        existing_refund = (
                            await self.session.execute(
                                select(Refund).where(Refund.idempotency_key == idempotency_key)
                            )
                        ).scalar_one_or_none()
                        if existing_refund is None:
                            raise
                        return await self._replay_refund_from_db(
                            existing_refund=existing_refund,
                            payment_id=payment_id,
                            amount_minor=request.amount_minor,
                            idempotency_key=idempotency_key,
                            request_hash=request_hash,
                        )
                except DB_EXCEPTIONS as exc:
                    self._log_db_error("create_refund_fallback", exc)
                    raise
            except (PaymentNotFoundError, InvalidStateTransitionError, RefundAmountExceededError):
                raise
            except DB_EXCEPTIONS as exc:
                self._log_db_error("create_refund", exc)
                raise

            log_event(
                logger,
                logging.INFO,
                "refund_created",
                "Refund created and ledger reversed",
                refund_id=response_body["id"],
                amount_minor=request.amount_minor,
                payment_status=response_body["payment_status"],
            )

            await self.idempotency.save_response(
                scope="refund",
                key=idempotency_key,
                request_hash=request_hash,
                status_code=201,
                body=response_body,
            )
            return ServiceResult(
                status_code=201,
                body=response_body,
                idempotent_replay=False,
                payment_id=payment_id,
            )
        finally:
            await self.idempotency.release_lock(
                scope="refund",
                key=idempotency_key,
                token=lock_token,
            )
