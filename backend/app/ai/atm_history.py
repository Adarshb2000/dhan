"""Phase 22.9: "Move past ATM withdrawals into Cash" for one Cash account.

The same rule a fresh read follows (``transfers`` rule ``atm_cash``) applied to what is already booked: a confirmed
bank or card debit that reads as an ATM withdrawal (or a statement row, which stays pending until its statement is
approved) becomes a transfer to this Cash account. Idempotent: a converted debit is a transfer and no longer a
candidate, one the user separated again (``pair_snapshot`` declined) is never touched, and a second run finds nothing.
Bounded: ``CONVERT_CAP`` per call, so a long history takes a few presses. Runs under the user's duplicate lock.
"""

import uuid

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import cash
from app.ai import duplicates as dup
from app.ai import transfers
from app.models import Account, Transaction

CONVERT_CAP = 500
_WORDS = ("%atm%", "%cash%", "%withdraw%", "%wdl%")


class NotCashAccount(Exception):
    """The account is not one of the user's active Cash accounts (404)."""


async def _cash_account(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, *, lock: bool = False) -> Account:
    stmt = select(Account).where(Account.id == account_id, Account.user_id == user_id, Account.type == "cash", Account.is_active.is_(True))
    account = (await session.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
    if account is None:
        raise NotCashAccount("Cash account not found")
    return account


async def _candidates(session: AsyncSession, user_id: uuid.UUID, account: Account) -> list[Transaction]:
    """The debits that would move, oldest first. A cheap word filter in SQL, then the exact reading in Python."""
    rows = (
        await session.execute(
            select(Transaction)
            .join(Account, Account.id == Transaction.source_account_id)
            .where(
                Transaction.user_id == user_id,
                Transaction.type == "expense",
                Transaction.pair_snapshot.is_(None),
                Transaction.currency == account.currency,
                or_(
                    Transaction.status == "confirmed",
                    and_(Transaction.status == "pending_review", Transaction.ai_source == "statement"),
                ),
                Account.type.in_(transfers.AUTO_TYPES),
                Account.is_active.is_(True),
                or_(*(Transaction.description.ilike(w) for w in _WORDS), *(Transaction.notes.ilike(w) for w in _WORDS)),
            )
            .order_by(Transaction.date, Transaction.id)
        )
    ).scalars().all()
    out = []
    for tx in rows:
        leg = await transfers.load_leg(session, tx)
        if leg is not None and leg.direction == "debit" and not leg.one_sided and transfers._plain(leg.account) and transfers.is_atm_withdrawal(leg.text):
            out.append(tx)
    return out


async def preview(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> int:
    account = await _cash_account(session, user_id, account_id)
    return len(await _candidates(session, user_id, account))


async def convert(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> dict:
    """Move up to CONVERT_CAP past ATM withdrawals into the account. Commits. {"moved": n, "left": n}."""
    try:
        await dup.lock_user(session, user_id)
        await cash.lock_cash(session, user_id)  # before the Cash account row lock (the order every rebuild follows)
        account = await _cash_account(session, user_id, account_id, lock=True)
        found = await _candidates(session, user_id, account)
        moved = 0
        for tx in found[:CONVERT_CAP]:
            hit = transfers.Hit("possible", transfers.ATM_RULE, "A past cash withdrawal moved to Cash.", card=account)
            hit.defer_cash = True
            try:
                async with session.begin_nested():
                    await transfers.apply(session, user_id, tx, hit, auto=False)
            except transfers.PairRefused:
                continue
            moved += 1
        if moved:
            await cash.recompute(session, user_id, {account.id})
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return {"moved": moved, "left": max(len(found) - moved, 0)}
