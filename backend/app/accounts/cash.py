"""Phase 22.9: the Cash account. ATM withdrawals fill it, itemised cash spends come out of it, and each closed month
the cash that was withdrawn but never itemised shows as ONE system-owned line, "Cash spent, not itemised".

The monthly line is derived data, never typed in. For every closed month (IST) in which the Cash account received
money, in order, its amount is

    balance at the end of that month (before this month's own line, after the earlier months' lines)
    minus the account's ``cash_kept`` (what the user keeps on hand), never below 0.

``recompute`` rebuilds every line of a Cash account from its confirmed transactions: it creates a missing line,
changes one whose amount moved, removes one that is 0 (or whose month is not closed or no longer received money) and
removes duplicates, so running it twice, or concurrently, books nothing twice. It runs inside the caller's database
transaction and never commits. The line is marked by ``pair_snapshot = {"cash_rollup": "YYYY-MM"}``;
``is_rollup`` is what the transaction service checks to refuse a direct edit or delete.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Account, Category, Transaction, TransactionComponent, User
from app.timeutil import IST

logger = logging.getLogger(__name__)

NOT_ITEMISED_PATH = "expenses/miscellaneous/cash-not-itemised"
NOT_ITEMISED_NAME = "Cash (not itemised)"
PARENT_PATH = "expenses/miscellaneous"
DESCRIPTION = "Cash spent, not itemised"
KEY = "cash_rollup"
TWO_DP = Decimal("0.01")
SYSTEM_NOTE = "paisa keeps this up to date from your cash entries"


def is_rollup(tx: Transaction) -> bool:
    return isinstance(tx.pair_snapshot, dict) and KEY in tx.pair_snapshot


def _month_key(moment: datetime) -> str:
    local = moment.astimezone(IST)
    return f"{local.year:04d}-{local.month:02d}"


def _next_month(key: str) -> str:
    year, month = int(key[:4]), int(key[5:])
    return f"{year + (month == 12):04d}-{month % 12 + 1:02d}"


def _month_start(key: str) -> datetime:
    return datetime(int(key[:4]), int(key[5:]), 1, tzinfo=IST)


def _last_day_noon(key: str) -> datetime:
    last = (_month_start(_next_month(key)) - timedelta(days=1)).date()
    return datetime(last.year, last.month, last.day, 12, tzinfo=IST).astimezone(timezone.utc)


async def lock_cash(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Rebuilds of one user's lines run one after the other (its own key: never the duplicate lock, whose order
    rule is "first, before any row lock")."""
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"paisa-cash:{user_id}", 0))))


async def cash_accounts(session: AsyncSession, user_id: uuid.UUID) -> list[Account]:
    return list(
        (
            await session.execute(
                select(Account)
                .where(Account.user_id == user_id, Account.type == "cash", Account.is_active.is_(True))
                .order_by(Account.created_at, Account.id)
            )
        ).scalars()
    )


async def account_for_cash_payment(session: AsyncSession, user_id: uuid.UUID, currency: str | None = None) -> Account | None:
    """The Cash account a "paid in cash" receipt goes to: the user's one active Cash account (of that currency, when
    the receipt names one), or a new one named "Cash" when they have none. With several, None: Review asks."""
    accounts = await cash_accounts(session, user_id)
    fits = [a for a in accounts if currency is None or a.currency == currency]
    if len(fits) == 1:
        return fits[0]
    if accounts:
        return None
    user_currency = (await session.execute(select(User.default_currency).where(User.id == user_id))).scalar_one()
    if currency not in (None, user_currency):
        return None
    made = Account(user_id=user_id, name="Cash", type="cash", currency=user_currency, opening_balance=0)
    session.add(made)
    await session.flush()
    return made


async def _category_id(session: AsyncSession, user_id: uuid.UUID) -> uuid.UUID | None:
    """The "Cash (not itemised)" leaf, created under Miscellaneous when missing; None when Miscellaneous is gone."""
    found = (
        await session.execute(select(Category.id).where(Category.user_id == user_id, Category.path == NOT_ITEMISED_PATH))
    ).scalar_one_or_none()
    if found is not None:
        return found
    parent = (
        await session.execute(select(Category).where(Category.user_id == user_id, Category.path == PARENT_PATH))
    ).scalar_one_or_none()
    if parent is None:
        return None
    siblings = (
        await session.execute(select(func.count()).select_from(Category).where(Category.user_id == user_id, Category.parent_id == parent.id))
    ).scalar_one()
    category = Category(
        user_id=user_id, name=NOT_ITEMISED_NAME, parent_id=parent.id, path=NOT_ITEMISED_PATH, level=parent.level + 1,
        sort_order=siblings, is_leaf=True, is_default=False,
    )
    session.add(category)
    await session.flush()
    return category.id


async def _exchange_rate(session: AsyncSession, currency: str, default_currency: str) -> Decimal | None:
    if currency == default_currency:
        return Decimal("1.0")
    from app.currency.service import RateUnavailable, get_rate  # noqa: PLC0415

    try:
        return await get_rate(session, currency, default_currency)
    except RateUnavailable:
        return None


def _wanted(account: Account, rows: list, now: datetime) -> dict[str, Decimal]:
    """{month: amount} of the lines the account should have. ``rows`` are the confirmed (date, in, out, is_line)
    flows of the account, oldest first."""
    this_month = _month_key(now)
    received = {_month_key(d) for d, inflow, _, line in rows if inflow and not line}
    if not received:
        return {}
    wanted: dict[str, Decimal] = {}
    deducted = Decimal("0")
    month = min(received)
    while month < this_month:
        end = _month_start(_next_month(month))
        balance = Decimal(account.opening_balance) - deducted
        for moment, inflow, outflow, line in rows:
            if line or moment >= end:
                continue
            balance += inflow - outflow
        if month in received:
            amount = max(balance - Decimal(account.cash_kept), Decimal("0")).quantize(TWO_DP)
            if amount > 0:
                wanted[month] = amount
                deducted += amount
        month = _next_month(month)
    return wanted


async def recompute(session: AsyncSession, user_id: uuid.UUID, account_ids: set[uuid.UUID] | None = None) -> int:
    """Rebuild the monthly lines of the user's Cash accounts (all, or only ``account_ids``). Flushes, never commits.
    Returns how many lines were created, changed or removed."""
    accounts = [a for a in await cash_accounts(session, user_id) if account_ids is None or a.id in account_ids]
    if not accounts:
        return 0
    await lock_cash(session, user_id)
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
    now = datetime.now(timezone.utc)
    touched = 0
    for account in accounts:
        await session.refresh(account)
        flows = (
            await session.execute(
                select(Transaction.date, Transaction.destination_account_id, Transaction.source_account_id, Transaction.total_amount, Transaction.pair_snapshot)
                .where(
                    Transaction.user_id == user_id,
                    Transaction.status == "confirmed",
                    (Transaction.destination_account_id == account.id) | (Transaction.source_account_id == account.id),
                )
                .order_by(Transaction.date, Transaction.id)
            )
        ).all()
        rows = []
        for moment, destination, source, amount, snap in flows:
            amount = Decimal(amount)
            rows.append(
                (
                    moment, amount if destination == account.id else Decimal("0"),
                    amount if source == account.id else Decimal("0"), isinstance(snap, dict) and KEY in snap,
                )
            )
        wanted = _wanted(account, rows, now)
        existing: dict[str, list[Transaction]] = {}
        lines = (
            await session.execute(
                select(Transaction)
                .where(Transaction.user_id == user_id, Transaction.source_account_id == account.id, Transaction.pair_snapshot[KEY].is_not(None))
                .order_by(Transaction.created_at, Transaction.id)
                .with_for_update()
            )
        ).scalars().all()
        for line in lines:
            existing.setdefault(line.pair_snapshot[KEY], []).append(line)
        for month, rows_of_month in existing.items():
            keep = rows_of_month[0] if month in wanted else None
            for extra in rows_of_month:
                if extra is not keep:
                    await session.delete(extra)
                    touched += 1
        category_id = None
        for month, amount in wanted.items():
            current = (existing.get(month) or [None])[0]
            if current is not None:
                if Decimal(current.total_amount) != amount or current.currency != account.currency:
                    if current.currency != account.currency:  # the account's currency was changed
                        rate = await _exchange_rate(session, account.currency, user.default_currency)
                        if rate is None:
                            logger.warning("cash line for %s kept: no rate", month)
                            continue
                        current.currency, current.exchange_rate = account.currency, rate
                    current.total_amount = amount
                    await session.execute(
                        delete(TransactionComponent).where(TransactionComponent.transaction_id == current.id)
                    )
                    category_id = category_id or await _category_id(session, user_id)
                    session.add(TransactionComponent(transaction_id=current.id, category_id=category_id, amount=amount))
                    touched += 1
                continue
            category_id = category_id or await _category_id(session, user_id)
            rate = await _exchange_rate(session, account.currency, user.default_currency)
            if category_id is None or rate is None:
                logger.warning("cash line for %s skipped: no category or rate", month)
                continue
            tx = Transaction(
                user_id=user_id, date=_last_day_noon(month), description=DESCRIPTION, total_amount=amount,
                currency=account.currency, exchange_rate=rate, type="expense", source_account_id=account.id,
                status="confirmed", ai_source="manual", time_precision="day", time_source="system",
                pair_snapshot={KEY: month},
            )
            session.add(tx)
            await session.flush()
            session.add(TransactionComponent(transaction_id=tx.id, category_id=category_id, amount=amount))
            touched += 1
    await session.flush()
    return touched


async def remove_lines(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> None:
    """The account is no longer Cash: its monthly lines go. Flushes, never commits."""
    await lock_cash(session, user_id)
    await session.execute(
        delete(Transaction).where(
            Transaction.user_id == user_id,
            Transaction.source_account_id == account_id,
            Transaction.pair_snapshot[KEY].is_not(None),
        )
    )
    await session.flush()


async def recompute_user(session: AsyncSession, user_id: uuid.UUID) -> int:
    """Every Cash account of the user; a no-op for a user without one."""
    return await recompute(session, user_id)


async def recompute_for_legs(session: AsyncSession, user_id: uuid.UUID, *account_ids: uuid.UUID | None) -> int:
    """After a transaction changed: rebuild the Cash accounts among its legs, if any."""
    ids = {a for a in account_ids if a is not None}
    if not ids:
        return 0
    cash = set(
        (await session.execute(select(Account.id).where(Account.id.in_(ids), Account.user_id == user_id, Account.type == "cash"))).scalars()
    )
    return await recompute(session, user_id, cash) if cash else 0


async def recompute_all_users(session_maker) -> int:
    """The daily job: close the month that just ended for every user with a Cash account. One transaction per user;
    a failure for one user is logged and never stops the others."""
    async with session_maker() as session:
        user_ids = list((await session.execute(select(Account.user_id).where(Account.type == "cash", Account.is_active.is_(True)).distinct())).scalars())
    total = 0
    for user_id in user_ids:
        try:
            async with session_maker() as session:
                total += await recompute(session, user_id)
                await session.commit()
        except Exception:  # noqa: BLE001 - one user's failure must not stop the rest
            logger.exception("cash lines for one user failed")
    return total
