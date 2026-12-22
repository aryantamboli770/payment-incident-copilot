from contextlib import asynccontextmanager
import logging
import sys
import time

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.db import engine
from app.redis_client import redis_client
from app.routes import health, ledger, payments, refunds
from app.services.idempotency import IdempotencyConflictError, IdempotencyMismatchError
from app.services.payment_service import PaymentNotFoundError, RefundAmountExceededError
from app.services.rate_limit import RateLimitExceededError
from app.services.state_machine import InvalidStateTransitionError

settings = get_settings()

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stdout,
)
access_logger = logging.getLogger("payment_copilot.access")


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await redis_client.aclose()
    await engine.dispose()


app = FastAPI(
    title="Payment Incident Copilot (lite)",
    version="0.1.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    start = time.perf_counter()
    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        duration_ms = (time.perf_counter() - start) * 1000.0
        payment_id = getattr(request.state, "payment_id", None) or request.path_params.get("payment_id")
        pid_str = str(payment_id) if payment_id else "-"
        access_logger.info(
            "method=%s path=%s status=%d duration_ms=%.2f payment_id=%s",
            request.method,
            request.url.path,
            status_code,
            duration_ms,
            pid_str,
        )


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
