"""Split business logic (NEXT_TASK.md §B7–§B12). No FastAPI types.

R2 — settlement is a ledger event: flipping is_settled and writing the
transfer happen in one DB transaction, because a settled flag without its
transfer permanently corrupts the Splits account balance.
"""

import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import cash
from app.accounts.service import AccountNotFound, get_account as get_owned_account
from app.ai.parsing import day_stamp
from app.models import Account, Split, Transaction, TransactionComponent
from app.timeutil import today_ist
from app.splits.schemas import SplitCreate, SettleRequest
from app.transactions.service import TransactionNotFound, get_owned

ZERO = Decimal("0.00")
TWO_DP = Decimal("0.01")


class SplitError(Exception):
    """Raised for split failures; router maps to HTTP responses."""


class SplitNotFound(SplitError):
    """Split/transaction/account does not exist or belongs to another user (404)."""


class SplitConflict(SplitError):
    """The split is already settled and therefore immutable (409)."""


class SplitValidationError(SplitError):
    """The request is valid JSON but violates a split rule (422)."""


def _person_name(data: SplitCreate) -> str:
    stripped = data.person_name.strip()
    if not stripped:
        raise SplitValidationError("person_name cannot be blank")
    return stripped


async def _resolve_component(
    session: AsyncSession, tx_id: uuid.UUID, component_id: uuid.UUID | None
) -> uuid.UUID | None:
    """B7 component resolution.

    Given id -> must belong to the transaction (404). Omitted + exactly one
    component -> attach to it. Omitted + more than one -> 422 (a split that
    hangs off no component nets against nothing — the view joins on
    component_id). Omitted + no components (income/transfer) -> null.
    """
    if component_id is not None:
        result = await session.execute(
            select(TransactionComponent.id).where(
                TransactionComponent.id == component_id,
                TransactionComponent.transaction_id == tx_id,
            )
        )
        if result.scalar_one_or_none() is None:
            raise SplitNotFound("Component not found")
        return component_id

    result = await session.execute(
        select(TransactionComponent.id)
        .where(TransactionComponent.transaction_id == tx_id)
        .limit(2)
    )
    rows = result.all()
    if len(rows) == 1:
        return rows[0][0]
    if len(rows) > 1:
        raise SplitValidationError(
            "component_id is required when a transaction has more than one component"
        )
    return None


async def _check_owed_to_me_cap(
    session: AsyncSession,
    tx: Transaction,
    component_id: uuid.UUID | None,
    amount: Decimal,
) -> None:
    """SUM(owed_to_me) must never exceed what it nets against — a negative
    net_amount would corrupt every aggregation downstream (Invariant 2).
    Counts settled splits too: settlement does not change the view."""
    if component_id is not None:
        result = await session.execute(
            select(TransactionComponent.amount).where(TransactionComponent.id == component_id)
        )
        cap = result.scalar_one()
        stmt = select(func.coalesce(func.sum(Split.amount), ZERO)).where(
            Split.component_id == component_id, Split.type == "owed_to_me"
        )
    else:
        cap = tx.total_amount
        stmt = select(func.coalesce(func.sum(Split.amount), ZERO)).where(
            Split.transaction_id == tx.id,
            Split.component_id.is_(None),
            Split.type == "owed_to_me",
        )
    existing = (await session.execute(stmt)).scalar_one()
    if existing + amount > cap:
        raise SplitValidationError(
            f"Split exceeds what is available to split (owed_to_me would total "
            f"{existing + amount}, limit {cap})"
        )


async def create_split(
    session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID, data: SplitCreate
) -> Split:
    """B7 — create a split on the caller's transaction."""
    try:
        tx = await get_owned(session, user_id, tx_id)
    except TransactionNotFound as exc:
        raise SplitNotFound(str(exc)) from exc

    if tx.type == "transfer":
        raise SplitValidationError("Splits cannot be added to a transfer")
    if cash.is_rollup(tx):
        raise SplitValidationError("paisa keeps this line up to date from your cash entries; it cannot be split")
    component_id = await _resolve_component(session, tx_id, data.component_id)
    name = _person_name(data)
    if data.type == "owed_to_me":
        await _check_owed_to_me_cap(session, tx, component_id, data.amount)

    split = Split(
        transaction_id=tx_id,
        component_id=component_id,
        person_name=name,
        amount=data.amount,
        type=data.type,
        is_settled=False,
        notes=data.notes,
    )
    session.add(split)
    await session.commit()
    await session.refresh(split)
    return split


async def list_for_transaction(
    session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID
) -> list[Split]:
    """B8 — the transaction's splits (404 if not the caller's)."""
    try:
        await get_owned(session, user_id, tx_id)
    except TransactionNotFound as exc:
        raise SplitNotFound(str(exc)) from exc
    result = await session.execute(
        select(Split).where(Split.transaction_id == tx_id).order_by(Split.person_name, Split.id)
    )
    return list(result.scalars().all())


async def summary(session: AsyncSession, user_id: uuid.UUID) -> list[dict]:
    """B9 — one grouped query over the user's unsettled splits.

    Grouped by exact person_name (stripped on write); casing is not folded.
    Amounts are converted to the user's default currency by each parent
    transaction's stored exchange_rate, so the whole aggregation happens in
    SQL — no per-person query.
    """
    # Round per split (2 dp) inside the SUM — same as the balance delta and
    # settle(), so summary, balance and settlement transfers always agree.
    converted = func.round(Split.amount * Transaction.exchange_rate, 2)
    owed = case((Split.type == "owed_to_me", converted), else_=ZERO)
    i_owe = case((Split.type == "i_owe", converted), else_=ZERO)
    stmt = (
        select(
            Split.person_name,
            func.coalesce(func.sum(owed), ZERO).label("owed_to_me"),
            func.coalesce(func.sum(i_owe), ZERO).label("i_owe"),
            func.count().label("split_count"),
        )
        .join(Transaction, Transaction.id == Split.transaction_id)
        .where(
            Transaction.user_id == user_id,
            Transaction.status == "confirmed",
            Split.is_settled.is_(False),
        )
        .group_by(Split.person_name)
        .order_by(Split.person_name)
    )
    result = await session.execute(stmt)
    rows = []
    for row in result:
        rows.append(
            {
                "person_name": row.person_name,
                "owed_to_me": row.owed_to_me.quantize(TWO_DP, rounding=ROUND_HALF_UP),
                "i_owe": row.i_owe.quantize(TWO_DP, rounding=ROUND_HALF_UP),
                "split_count": row.split_count,
            }
        )
    return rows


async def list_splits(
    session: AsyncSession,
    user_id: uuid.UUID,
    person_name: str | None = None,
    is_settled: bool | None = None,
) -> list[tuple[Split, str, datetime, str]]:
    """B10 — flat list for the person drill-down, newest transaction first."""
    stmt = (
        select(Split, Transaction.description, Transaction.date, Transaction.currency)
        .join(Transaction, Transaction.id == Split.transaction_id)
        .where(Transaction.user_id == user_id)
        .order_by(Transaction.date.desc(), Transaction.id, Split.id)
    )
    if person_name is not None:
        stmt = stmt.where(Split.person_name == person_name)
    if is_settled is not None:
        stmt = stmt.where(Split.is_settled.is_(is_settled))
    result = await session.execute(stmt)
    return [(split, description, tx_date, currency) for split, description, tx_date, currency in result]


async def _get_owned_split(
    session: AsyncSession, user_id: uuid.UUID, split_id: uuid.UUID, *, lock: bool = False
) -> tuple[Split, Transaction]:
    """Fetch a split scoped through its transaction's user (the splits table
    has no user_id — another user's split is a 404, never a 403)."""
    stmt = (
        select(Split, Transaction)
        .join(Transaction, Transaction.id == Split.transaction_id)
        .where(Split.id == split_id, Transaction.user_id == user_id)
    )
    if lock:
        # Row lock on the split serialises concurrent settle/delete so a
        # double settle cannot book two transfers.
        stmt = stmt.with_for_update(of=Split)
    result = await session.execute(stmt)
    row = result.first()
    if row is None:
        raise SplitNotFound("Split not found")
    return row[0], row[1]


async def settle(
    session: AsyncSession,
    user_id: uuid.UUID,
    split_id: uuid.UUID,
    data: SettleRequest,
) -> tuple[Split, uuid.UUID]:
    """B11 — settle: flip is_settled AND write a confirmed transfer, atomically.

    R2: the transfer is what cancels the split's contribution to the Splits
    account balance (the R1 delta counts every split, settled or not), so the
    two writes must land in one DB transaction.
    """
    split, tx = await _get_owned_split(session, user_id, split_id, lock=True)
    if split.is_settled:
        raise SplitConflict("Split is already settled")
    if tx.status != "confirmed":
        raise SplitConflict("Transaction is not confirmed; approve it before settling")

    try:
        account = await get_owned_account(session, user_id, data.account_id)
    except AccountNotFound as exc:
        raise SplitNotFound(str(exc)) from exc

    result = await session.execute(
        select(Account).where(Account.user_id == user_id, Account.type == "splits")
    )
    splits_account = result.scalar_one_or_none()
    if splits_account is None:
        raise SplitConflict("Splits account not found — contact support")
    if not account.is_active:
        raise SplitValidationError("Settlement account is not active")
    if account.id == splits_account.id:
        raise SplitValidationError("Settlement account must differ from the Splits account")
    # R3 — no cross-currency transfers. One leg of the settlement transfer is
    # always the Splits account (currency = the user's default_currency,
    # auth/seed.py), and _balance_stmt sums total_amount per leg with no
    # conversion. A settlement account in any other currency would make the
    # transfer cross-currency, corrupting the Splits balance — reject it.
    if account.currency != splits_account.currency:
        raise SplitValidationError(
            f"Cannot settle into a {account.currency} account — the Splits account "
            f"is in {splits_account.currency}; settle into a {splits_account.currency} account"
        )

    # Book the transfer in the Splits account's own currency, at the parent
    # transaction's FROZEN exchange_rate. The R1 delta contribution of this
    # split is split.amount * tx.exchange_rate, so this amount cancels it
    # exactly and the Splits balance returns to zero (§E step 4) — a
    # re-converted rate fetched today would leave a residual.
    amount = (split.amount * tx.exchange_rate).quantize(TWO_DP, rounding=ROUND_HALF_UP)

    settled_date = data.settled_date or today_ist()
    if split.type == "owed_to_me":
        source_account_id, destination_account_id = splits_account.id, account.id
    else:
        source_account_id, destination_account_id = account.id, splits_account.id

    transfer = Transaction(
        user_id=user_id,
        date=day_stamp(settled_date),
        description=f"Split settlement — {split.person_name}",
        total_amount=amount,
        currency=splits_account.currency,
        exchange_rate=Decimal("1.0"),
        type="transfer",
        source_account_id=source_account_id,
        destination_account_id=destination_account_id,
        status="confirmed",
        ai_source="manual",
    )
    split.is_settled = True
    split.settled_date = settled_date
    session.add(transfer)
    await session.flush()  # get transfer.id while still in the same DB transaction
    await session.commit()
    await session.refresh(split)
    return split, transfer.id


async def delete_split(session: AsyncSession, user_id: uuid.UUID, split_id: uuid.UUID) -> None:
    """B12 — delete an unsettled split. Settled splits are immutable (409, R2):
    the ledger transfer standing against them cannot be found and reversed."""
    split, _ = await _get_owned_split(session, user_id, split_id, lock=True)
    if split.is_settled:
        raise SplitConflict("Cannot delete a settled split")
    await session.delete(split)
    await session.commit()
