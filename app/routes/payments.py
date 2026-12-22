from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_db
from app.redis_client import get_redis
from app.schemas import PaymentCreateRequest, PaymentResponse
from app.services.gateway import TestModeGateway
from app.services.idempotency import IdempotencyService
from app.services.payment_service import PaymentService
from app.services.rate_limit import FixedWindowRateLimiter

router = APIRouter(prefix="/payments", tags=["payments"])


def get_payment_service(
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> PaymentService:
    """Construct a PaymentService wired with configured dependencies."""
    redis_client = get_redis()
    idempotency = IdempotencyService(
        redis_client,
        ttl_seconds=settings.idempotency_ttl_seconds,
        lock_ttl_seconds=settings.idempotency_lock_ttl_seconds,
    )
    rate_limiter = FixedWindowRateLimiter(
        redis_client,
        limit=settings.rate_limit_requests_per_minute,
        window_seconds=settings.rate_limit_window_seconds,
    )
    gateway = TestModeGateway(
        latency_ms=settings.gateway_latency_ms,
        timeout_ms=settings.gateway_timeout_ms,
        api_key=settings.gateway_api_key,
        expected_api_key=settings.gateway_expected_api_key,
    )
    return PaymentService(
        session=session,
        idempotency=idempotency,
        rate_limiter=rate_limiter,
        gateway=gateway,
    )


@router.post("", response_model=PaymentResponse, status_code=status.HTTP_201_CREATED)
async def create_payment(
    request: Request,
    payload: PaymentCreateRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=255),
    service: PaymentService = Depends(get_payment_service),
) -> JSONResponse:
    """Create and process a payment with idempotency and rate limiting."""
    clean_key = idempotency_key.strip()
    if not clean_key:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Idempotency-Key header must not be blank",
        )

    result = await service.create_payment(idempotency_key=clean_key, request=payload)
    if result.payment_id is not None:
        request.state.payment_id = str(result.payment_id)

    headers = {"Idempotent-Replay": "true"} if result.idempotent_replay else {}
    return JSONResponse(status_code=result.status_code, content=result.body, headers=headers)


@router.get("/{payment_id}", response_model=PaymentResponse)
async def get_payment(
    payment_id: UUID,
    request: Request,
    service: PaymentService = Depends(get_payment_service),
) -> PaymentResponse:
    """Fetch a payment by ID."""
    request.state.payment_id = str(payment_id)
    return await service.get_payment(payment_id)
