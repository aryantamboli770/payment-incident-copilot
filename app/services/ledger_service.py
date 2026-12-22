import logging
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.logging_config import log_event
from app.models import Account, LedgerEntry
from app.schemas import LedgerVerifyResponse

logger = logging.getLogger("payment_copilot.ledger")

CUSTOMER_CLEARING_ACCOUNT = "customer_clearing"
MERCHANT_PAYABLE_ACCOUNT = "merchant_payable"


async def _get_account_ids(session: AsyncSession) -> tuple[int, int]:
    stmt = select(Account.name, Account.id).where(
        Account.name.in_([CUSTOMER_CLEARING_ACCOUNT, MERCHANT_PAYABLE_ACCOUNT])
    )
    rows = (await session.execute(stmt)).all()
    mapping = {name: account_id for name, account_id in rows}
    if CUSTOMER_CLEARING_ACCOUNT not in mapping or MERCHANT_PAYABLE_ACCOUNT not in mapping:
        raise RuntimeError("Required ledger accounts are missing in database")
    return mapping[CUSTOMER_CLEARING_ACCOUNT], mapping[MERCHANT_PAYABLE_ACCOUNT]


async def record_payment_entries(
    session: AsyncSession,
    *,
    payment_id: UUID,
    amount_minor: int,
) -> None:
    """Append balanced debit/credit entries for a captured payment in the current transaction."""
    customer_clearing_id, merchant_payable_id = await _get_account_ids(session)
    session.add_all(
        [
            LedgerEntry(
                payment_id=payment_id,
                refund_id=None,
                account_id=customer_clearing_id,
                direction="debit",
                amount_minor=amount_minor,
            ),
            LedgerEntry(
                payment_id=payment_id,
                refund_id=None,
                account_id=merchant_payable_id,
                direction="credit",
                amount_minor=amount_minor,
            ),
        ]
    )
    log_event(
        logger,
        logging.INFO,
        "ledger_written",
        "Appended payment ledger entries",
        entry_type="payment",
        payment_id=str(payment_id),
        amount_minor=amount_minor,
    )


async def record_refund_entries(
    session: AsyncSession,
    *,
    payment_id: UUID,
    refund_id: UUID,
    amount_minor: int,
) -> None:
    """Append reverse balanced debit/credit entries for a refund in the current transaction."""
    customer_clearing_id, merchant_payable_id = await _get_account_ids(session)
    session.add_all(
        [
            LedgerEntry(
                payment_id=payment_id,
                refund_id=refund_id,
                account_id=merchant_payable_id,
                direction="debit",
                amount_minor=amount_minor,
            ),
            LedgerEntry(
                payment_id=payment_id,
                refund_id=refund_id,
                account_id=customer_clearing_id,
                direction="credit",
                amount_minor=amount_minor,
            ),
        ]
    )
    log_event(
        logger,
        logging.INFO,
        "ledger_written",
        "Appended refund ledger entries",
        entry_type="refund",
        payment_id=str(payment_id),
        refund_id=str(refund_id),
        amount_minor=amount_minor,
    )


async def verify_ledger(session: AsyncSession) -> LedgerVerifyResponse:
    """Verify global and per-payment ledger balance invariants."""
    debit_expr = func.coalesce(
        func.sum(case((LedgerEntry.direction == "debit", LedgerEntry.amount_minor), else_=0)),
        0,
    )
    credit_expr = func.coalesce(
        func.sum(case((LedgerEntry.direction == "credit", LedgerEntry.amount_minor), else_=0)),
        0,
    )

    totals_row = (await session.execute(select(debit_expr, credit_expr))).one()
    total_debits = int(totals_row[0])
    total_credits = int(totals_row[1])

    per_payment_stmt = (
        select(LedgerEntry.payment_id)
        .group_by(LedgerEntry.payment_id)
        .having(debit_expr != credit_expr)
    )
    unbalanced_rows = (await session.execute(per_payment_stmt)).scalars().all()
    unbalanced_payment_ids = [str(pid) for pid in unbalanced_rows]

    balanced = (total_debits == total_credits) and (len(unbalanced_payment_ids) == 0)
    return LedgerVerifyResponse(
        total_debits=total_debits,
        total_credits=total_credits,
        balanced=balanced,
        unbalanced_payment_ids=unbalanced_payment_ids,
    )
