from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas import LedgerVerifyResponse
from app.services import ledger_service

router = APIRouter(prefix="/ledger", tags=["ledger"])


@router.get("/verify", response_model=LedgerVerifyResponse)
async def verify_ledger(session: AsyncSession = Depends(get_db)) -> LedgerVerifyResponse:
    """Verify total debits equal total credits globally and per payment."""
    async with session.begin():
        return await ledger_service.verify_ledger(session)
