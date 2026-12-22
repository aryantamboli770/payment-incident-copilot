import logging

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import DB_EXCEPTIONS, get_db
from app.logging_config import log_event
from app.metrics import DB_ERRORS_TOTAL
from app.schemas import LedgerVerifyResponse
from app.services import ledger_service

router = APIRouter(prefix="/ledger", tags=["ledger"])
logger = logging.getLogger("payment_copilot.ledger")


@router.get("/verify", response_model=LedgerVerifyResponse)
async def verify_ledger(session: AsyncSession = Depends(get_db)) -> LedgerVerifyResponse:
    """Verify total debits equal total credits globally and per payment."""
    try:
        async with session.begin():
            return await ledger_service.verify_ledger(session)
    except DB_EXCEPTIONS as exc:
        DB_ERRORS_TOTAL.labels(operation="ledger_verify").inc()
        short_msg = str(exc).splitlines()[0][:200] if str(exc) else ""
        log_event(
            logger,
            logging.ERROR,
            "db_error",
            "Database error during ledger verification",
            operation="ledger_verify",
            error_class=type(exc).__name__,
            error_message=short_msg,
        )
        raise
