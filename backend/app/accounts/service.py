"""Account business logic. No FastAPI types here.

Balance is computed on read, every time — never stored (Invariant 1).
The aggregate SQL mirrors docs/plan/00-architecture.md §"Two Fixed
Design Decisions": opening_balance + confirmed inflows − confirmed outflows.
"""

import uuid
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts.schemas import AccountCreate, AccountUpdate
from app.currency.service import RateUnavailable, get_rate
from app.models import Account, Holding, Split, Transaction

ZERO = Decimal("0.00")
TWO_DP = Decimal("0.01")


class AccountError(Exception):
    """Raised for account failures; router maps to HTTP responses."""


class AccountValidationError(AccountError):
    """Request violates an account rule (mapped to 422)."""


class AccountNotFound(AccountError):
    """Account does not exist or belongs to another user (mapped to 404)."""


def _balance_stmt(account_ids: list[uuid.UUID]):
    """One query computing balances for many accounts (no N+1).

    Balance = opening_balance
              + SUM(total_amount WHERE destination_account_id = a.id)
              − SUM(total_amount WHERE source_account_id = a.id),
    restricted to status = 'confirmed' on every leg.
    """
    confirmed_inflows = (
        select(func.coalesce(func.sum(Transaction.total_amount), ZERO))
        .where(
            Transaction.destination_account_id == Account.id,
            Transaction.status == "confirmed",
        )
        .correlate(Account)
        .scalar_subquery()
    )
    confirmed_outflows = (
        select(func.coalesce(func.sum(Transaction.total_amount), ZERO))
        .where(
            Transaction.source_account_id == Account.id,
            Transaction.status == "confirmed",
        )
        .correlate(Account)
        .scalar_subquery()
    )
    split_delta = (
        select(
            # Round PER SPLIT (not the sum) so the delta matches settle()'s
            # per-split rounding and a settled pair nets to exactly zero.
            func.coalesce(
                func.sum(
                    case(
                        (Split.type == "owed_to_me", func.round(Split.amount * Transaction.exchange_rate, 2)),
                        else_=-func.round(Split.amount * Transaction.exchange_rate, 2),
                    )
                ),
                ZERO,
            )
        )
        .select_from(Split)
        .join(Transaction, Transaction.id == Split.transaction_id)
        .where(Transaction.user_id == Account.user_id, Transaction.status == "confirmed")
        .correlate(Account)
        .scalar_subquery()
    )
    return select(
        Account.id,
        (
            Account.opening_balance
            + confirmed_inflows
            - confirmed_outflows
            + case((Account.type == "splits", split_delta), else_=ZERO)
        ).label("balance"),
    ).where(Account.id.in_(account_ids))


async def get_balances(session: AsyncSession, account_ids: list[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
    """Computed balances for many accounts in a single query."""
    if not account_ids:
        return {}
    result = await session.execute(_balance_stmt(account_ids))
    return {row.id: row.balance for row in result}


async def get_account_balance(session: AsyncSession, account_id: uuid.UUID) -> Decimal:
    """Balance for one account — delegates to the shared aggregate query."""
    balances = await get_balances(session, [account_id])
    return balances.get(account_id, ZERO)


async def balances_in_default(
    session: AsyncSession,
    accounts: list[Account],
    balances: dict[uuid.UUID, Decimal],
    default_currency: str,
) -> dict[uuid.UUID, Decimal | None]:
    """§18 — each balance converted to the user's default currency; None when the
    rate is unavailable.

    One get_rate per DISTINCT currency among the accounts — never one per
    account (no N+1). The account's own currency converts at 1.0 without a
    lookup.
    """
    distinct = {account.currency for account in accounts if account.currency != default_currency}
    rates: dict[str, Decimal | None] = {}
    for currency in distinct:
        try:
            rates[currency] = await get_rate(session, currency, default_currency)
        except RateUnavailable:
            rates[currency] = None  # one missing rate must not fail the whole list
    result: dict[uuid.UUID, Decimal | None] = {}
    for account in accounts:
        if account.currency == default_currency:
            rate = Decimal("1.0")
        else:
            rate = rates[account.currency]
        result[account.id] = (
            None
            if rate is None
            else (balances[account.id] * rate).quantize(TWO_DP, rounding=ROUND_HALF_UP)
        )
    return result


async def get_account(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> Account:
    """Fetch an account owned by user_id; other users' rows raise 404."""
    result = await session.execute(
        select(Account).where(Account.id == account_id, Account.user_id == user_id)
    )
    account = result.scalar_one_or_none()
    if account is None:
        raise AccountNotFound("Account not found")
    return account


async def list_accounts(
    session: AsyncSession, user_id: uuid.UUID, include_inactive: bool = False
) -> list[Account]:
    stmt = select(Account).where(Account.user_id == user_id)
    if not include_inactive:
        stmt = stmt.where(Account.is_active.is_(True))
    stmt = stmt.order_by(Account.created_at, Account.id)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def _recheck_messages(session: AsyncSession, user_id: uuid.UUID, account_type: str, last_four: str | None) -> None:
    """Messages that found no account ending in these digits get another go. Never fails the account save."""
    if last_four and account_type != "splits":
        from app.ai.processing import recheck_unmatched  # noqa: PLC0415 - ai.processing imports review, which imports accounts

        await recheck_unmatched(session, user_id, last_four)


async def create_account(session: AsyncSession, user_id: uuid.UUID, data: AccountCreate) -> Account:
    account = Account(
        user_id=user_id,
        name=data.name,
        type=data.type,
        currency=data.currency,
        last_four_digits=data.last_four_digits,
        bank_name=data.bank_name,
        opening_balance=data.opening_balance,
        icon=data.icon,
    )
    session.add(account)
    await session.commit()
    await _recheck_messages(session, user_id, account.type, account.last_four_digits)
    await session.refresh(account)
    return account


async def update_account(
    session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, data: AccountUpdate
) -> Account:
    account = await get_account(session, user_id, account_id)
    # The Splits account is system-owned; its type is immutable.
    if account.type == "splits" and data.type is not None:
        raise AccountError("The Splits account type is immutable")
    updates = data.model_dump(exclude_unset=True)
    if "currency" in updates and updates["currency"] != account.currency:
        # Balances sum in the account's own currency, so changing it under
        # existing transactions would silently re-denominate them.
        if account.type == "splits":
            raise AccountValidationError("The Splits account currency cannot be changed")
        used = (
            await session.execute(
                select(func.count())
                .select_from(Transaction)
                .where(
                    or_(
                        Transaction.source_account_id == account.id,
                        Transaction.destination_account_id == account.id,
                    )
                )
            )
        ).scalar_one()
        if used:
            raise AccountValidationError(
                "Account currency cannot be changed once it has transactions"
            )
    if account.type == "brokerage" and updates.get("type", "brokerage") != "brokerage":
        held = (
            await session.execute(select(func.count()).select_from(Holding).where(Holding.account_id == account.id))
        ).scalar_one()
        if held:
            raise AccountValidationError("A brokerage account with holdings cannot change type")
    if account.type == "deposit" and updates.get("type", "deposit") != "deposit":
        from app.models import FixedDeposit  # noqa: PLC0415

        has_terms = (
            await session.execute(select(func.count()).select_from(FixedDeposit).where(FixedDeposit.account_id == account.id))
        ).scalar_one()
        if has_terms:
            raise AccountValidationError("A fixed deposit account made from an advice cannot change type")
    previous_last_four = account.last_four_digits
    for field, value in updates.items():
        setattr(account, field, value)
    await session.commit()
    if account.last_four_digits != previous_last_four:
        await _recheck_messages(session, user_id, account.type, account.last_four_digits)
    await session.refresh(account)
    return account


async def soft_delete_account(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> None:
    """Soft delete only (is_active = False) — never session.delete()."""
    account = await get_account(session, user_id, account_id)
    if account.type == "splits":
        raise AccountError("The Splits account cannot be deleted")
    account.is_active = False
    await session.commit()


async def get_recent_transactions(
    session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, limit: int = 20
) -> list[Transaction]:
    """The most recent transactions touching either leg of the account."""
    stmt = (
        select(Transaction)
        .where(
            Transaction.user_id == user_id,
            or_(
                Transaction.source_account_id == account_id,
                Transaction.destination_account_id == account_id,
            ),
        )
        .order_by(Transaction.date.desc(), Transaction.created_at.desc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())
