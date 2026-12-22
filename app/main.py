import asyncio
from contextlib import asynccontextmanager, suppress
import logging
import time
from uuid import uuid4

from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.config import get_settings
from app.db import AsyncSessionFactory, DB_EXCEPTIONS, check_postgres, engine
from app.logging_config import (
    configure_logging,
    log_event,
    merchant_id_ctx,
    payment_id_ctx,
    request_id_ctx,
)
from app.metrics import (
    APP_DEPENDENCY_UP,
    HTTP_REQUEST_DURATION_SECONDS,
    HTTP_REQUESTS_IN_PROGRESS,
    HTTP_REQUESTS_TOTAL,
    LEDGER_BALANCED,
    LEDGER_CHECK_ERRORS_TOTAL,
    LEDGER_CREDITS_MINOR,
    LEDGER_DEBITS_MINOR,
    update_db_pool_metrics,
)
from app.redis_client import check_redis, redis_client
from app.routes import health, ledger, payments, refunds
from app.services import ledger_service
from app.services.idempotency import IdempotencyConflictError, IdempotencyMismatchError
from app.services.payment_service import PaymentNotFoundError, RefundAmountExceededError
from app.services.rate_limit import RateLimitExceededError
from app.services.state_machine import InvalidStateTransitionError

settings = get_settings()
configure_logging(settings.log_level)
access_logger = logging.getLogger("payment_copilot.access")
bg_logger = logging.getLogger("payment_copilot.background")
_audit_cache: list[bytearray] = []


async def _refresh_gauges_once() -> None:
    """Refresh dependency health, DB pool, and ledger invariant gauges."""
    pg_ok = await check_postgres()
    redis_ok = await check_redis()
    APP_DEPENDENCY_UP.labels(dependency="postgres").set(1 if pg_ok else 0)
    APP_DEPENDENCY_UP.labels(dependency="redis").set(1 if redis_ok else 0)

    update_db_pool_metrics(engine.sync_engine)

    if not pg_ok:
        LEDGER_CHECK_ERRORS_TOTAL.inc()
        return

    try:
        async with AsyncSessionFactory() as session:
            async with session.begin():
                result = await ledger_service.verify_ledger(session)
        LEDGER_BALANCED.set(1 if result.balanced else 0)
        LEDGER_DEBITS_MINOR.set(result.total_debits)
        LEDGER_CREDITS_MINOR.set(result.total_credits)
    except DB_EXCEPTIONS as exc:
        LEDGER_CHECK_ERRORS_TOTAL.inc()
        log_event(
            bg_logger,
            logging.ERROR,
            "db_error",
            "Background ledger verification failed",
            operation="ledger_verify_bg",
            error_class=type(exc).__name__,
            error_message=str(exc).splitlines()[0][:200] if str(exc) else "",
        )


async def _metrics_refresher_loop() -> None:
    """Periodically update background gauges every 15 seconds."""
    while True:
        await _refresh_gauges_once()
        await asyncio.sleep(15)


@asynccontextmanager
async def lifespan(_: FastAPI):
    task = asyncio.create_task(_metrics_refresher_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await redis_client.aclose()
        await engine.dispose()


app = FastAPI(
    title="Payment Incident Copilot (lite)",
    version="0.2.0",
    lifespan=lifespan,
)


def _route_template(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if path:
        return path
    return "unmatched"


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    incoming_req_id = request.headers.get("X-Request-ID")
    req_id = incoming_req_id.strip() if incoming_req_id and incoming_req_id.strip() else str(uuid4())

    req_token = request_id_ctx.set(req_id)
    pid_token = payment_id_ctx.set(None)
    mid_token = merchant_id_ctx.set(None)

    if settings.request_audit_cache_bytes > 0:
        _audit_cache.append(bytearray(settings.request_audit_cache_bytes))

    start = time.perf_counter()
    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
    HTTP_REQUESTS_IN_PROGRESS.inc()
    try:
        response = await call_next(request)
        status_code = response.status_code
        response.headers["X-Request-ID"] = req_id
        return response
    finally:
        duration_s = time.perf_counter() - start
        duration_ms = round(duration_s * 1000.0, 2)
        route_tmpl = _route_template(request)

        HTTP_REQUESTS_IN_PROGRESS.dec()
        if route_tmpl != "/metrics":
            HTTP_REQUESTS_TOTAL.labels(
                method=request.method,
                route=route_tmpl,
                status=str(status_code),
            ).inc()
            HTTP_REQUEST_DURATION_SECONDS.labels(
                method=request.method,
                route=route_tmpl,
            ).observe(duration_s)

        payment_id = payment_id_ctx.get() or getattr(request.state, "payment_id", None)
        if payment_id is None:
            payment_id = request.path_params.get("payment_id")

        log_event(
            access_logger,
            logging.INFO,
            "http_request",
            f"{request.method} {route_tmpl} -> {status_code}",
            method=request.method,
            route=route_tmpl,
            status=status_code,
            duration_ms=duration_ms,
            payment_id=str(payment_id) if payment_id else None,
        )

        request_id_ctx.reset(req_token)
        payment_id_ctx.reset(pid_token)
        merchant_id_ctx.reset(mid_token)


@app.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    """Expose Prometheus metrics in text exposition format."""
    update_db_pool_metrics(engine.sync_engine)
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.exception_handler(IdempotencyMismatchError)
async def idempotency_mismatch_handler(_: Request, exc: IdempotencyMismatchError) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, content={"detail": str(exc)})


@app.exception_handler(IdempotencyConflictError)
async def idempotency_conflict_handler(_: Request, exc: IdempotencyConflictError) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})


@app.exception_handler(InvalidStateTransitionError)
async def invalid_state_handler(_: Request, exc: InvalidStateTransitionError) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})


@app.exception_handler(RateLimitExceededError)
async def rate_limit_handler(_: Request, exc: RateLimitExceededError) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        content={"detail": str(exc)},
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.exception_handler(PaymentNotFoundError)
async def payment_not_found_handler(_: Request, exc: PaymentNotFoundError) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": str(exc)})


@app.exception_handler(RefundAmountExceededError)
async def refund_amount_exceeded_handler(_: Request, exc: RefundAmountExceededError) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, content={"detail": str(exc)})


app.include_router(health.router)
app.include_router(payments.router)
app.include_router(refunds.router)
app.include_router(ledger.router)
