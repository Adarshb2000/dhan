"""Investments business logic. No FastAPI types here.

Holdings are snapshots (what is held now). Prices are global end-of-day rows.
Every query on user data is scoped by user_id. Money is Decimal throughout and
is quantised only at the output.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.currency.service import RateUnavailable, get_rate
from app.investments import parsing
from app.models import Account, Holding, HoldingImport, JobRun, SecurityPrice

IST = ZoneInfo("Asia/Kolkata")
HOLDINGS_CURRENCY = "INR"
STALE_AFTER_DAYS = 5
TWO_DP = Decimal("0.01")
ZERO = Decimal(0)


class InvestmentError(Exception):
    pass


class NotFound(InvestmentError):
    """Mapped to 404."""


class ValidationError(InvestmentError):
    """Mapped to 422."""


class Conflict(InvestmentError):
    """Mapped to 409."""


class RateLimited(InvestmentError):
    """Mapped to 429."""


def today_ist(now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(IST).date()


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


# --- guards ---------------------------------------------------------------


async def get_brokerage_account(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> Account:
    """404 if not the caller's; 422 if it is not an active brokerage account."""
    account = (
        await session.execute(select(Account).where(Account.id == account_id, Account.user_id == user_id))
    ).scalar_one_or_none()
    if account is None:
        raise NotFound("Account not found")
    if account.type != "brokerage":
        raise ValidationError("Holdings can only be attached to a brokerage account")
    if not account.is_active:
        raise ValidationError("Account is not active")
    return account


# --- imports ----------------------------------------------------------------


async def _current_holdings(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> list[Holding]:
    result = await session.execute(
        select(Holding).where(Holding.user_id == user_id, Holding.account_id == account_id).order_by(Holding.name, Holding.isin)
    )
    return list(result.scalars().all())


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(value)


def compute_diff(current: list[Holding], rows: list[dict]) -> dict:
    now_by_isin = {h.isin: h for h in current}
    snapshot = {r["isin"]: r for r in rows}
    added, changed = [], []
    for isin, row in snapshot.items():
        held = now_by_isin.get(isin)
        if held is None:
            added.append(row)
            continue
        new_qty, new_cost = Decimal(row["quantity"]), _dec(row["avg_cost"])
        if held.quantity != new_qty or held.avg_cost != new_cost:
            changed.append(
                {
                    "isin": isin,
                    "name": row["name"],
                    "old_quantity": held.quantity,
                    "new_quantity": new_qty,
                    "old_avg_cost": held.avg_cost,
                    "new_avg_cost": new_cost,
                }
            )
    removed = [
        {"isin": h.isin, "name": h.name, "quantity": h.quantity, "avg_cost": h.avg_cost}
        for isin, h in now_by_isin.items()
        if isin not in snapshot
    ]
    return {"added": added, "changed": changed, "removed": removed}


async def import_view(session: AsyncSession, imp: HoldingImport) -> dict:
    current = await _current_holdings(session, imp.user_id, imp.account_id)
    return {
        "id": imp.id,
        "account_id": imp.account_id,
        "source": imp.source,
        "filename": imp.filename,
        "as_of": imp.as_of,
        "status": imp.status,
        "created_at": imp.created_at,
        "applied_at": imp.applied_at,
        "row_count": len(imp.rows),
        "warnings": imp.warnings,
        "diff": compute_diff(current, imp.rows),
    }


async def create_import(
    session: AsyncSession,
    user_id: uuid.UUID,
    account_id: uuid.UUID,
    filename: str,
    content: bytes,
    as_of: date | None,
) -> HoldingImport:
    await get_brokerage_account(session, user_id, account_id)
    if len(content) > parsing.MAX_FILE_BYTES:
        raise ValidationError("File is larger than 5 MB")
    today = today_ist()
    as_of = as_of or today
    if as_of > today:
        raise ValidationError("as_of cannot be in the future")
    try:
        result = parsing.parse_holdings_file(filename, content)
    except parsing.ParseError as exc:
        raise ValidationError(str(exc)) from exc
    imp = HoldingImport(
        user_id=user_id,
        account_id=account_id,
        source=result.source,
        filename=(filename or "upload")[:255],
        as_of=as_of,
        status="pending_review",
        rows=[r.as_json() for r in result.rows],
        warnings=result.warnings[:200],
    )
    session.add(imp)
    await session.commit()
    await session.refresh(imp)
    return imp


async def get_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID, *, lock: bool = False) -> HoldingImport:
    stmt = select(HoldingImport).where(HoldingImport.id == import_id, HoldingImport.user_id == user_id)
    if lock:
        stmt = stmt.with_for_update()
    imp = (await session.execute(stmt)).scalar_one_or_none()
    if imp is None:
        raise NotFound("Import not found")
    return imp


async def apply_import(
    session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID, force: bool = False
) -> HoldingImport:
    """Replace the account's holdings with the snapshot, in one transaction."""
    imp = await get_import(session, user_id, import_id, lock=True)
    if imp.status != "pending_review":
        raise Conflict(f"Import is already {imp.status}")
    await get_brokerage_account(session, user_id, imp.account_id)
    newest = (
        await session.execute(
            select(func.max(Holding.as_of)).where(Holding.user_id == user_id, Holding.account_id == imp.account_id)
        )
    ).scalar_one()
    if newest is not None and imp.as_of < newest and not force:
        raise Conflict(f"Import is older than the current holdings ({newest.isoformat()}); use force to apply anyway")
    isins = [r["isin"] for r in imp.rows]
    await session.execute(
        delete(Holding).where(
            Holding.user_id == user_id, Holding.account_id == imp.account_id, Holding.isin.notin_(isins)
        )
    )
    if imp.rows:
        stmt = pg_insert(Holding).values(
            [
                {
                    "id": uuid.uuid4(),
                    "user_id": user_id,
                    "account_id": imp.account_id,
                    "isin": r["isin"],
                    "symbol": r["symbol"],
                    "name": r["name"],
                    "asset_class": r["asset_class"],
                    "quantity": Decimal(r["quantity"]),
                    "avg_cost": _dec(r["avg_cost"]),
                    "as_of": imp.as_of,
                    "import_id": imp.id,
                }
                for r in imp.rows
            ]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["account_id", "isin"],
            set_={
                "symbol": stmt.excluded.symbol,
                "name": stmt.excluded.name,
                "asset_class": stmt.excluded.asset_class,
                "quantity": stmt.excluded.quantity,
                "avg_cost": stmt.excluded.avg_cost,
                "as_of": stmt.excluded.as_of,
                "import_id": stmt.excluded.import_id,
                "updated_at": func.now(),
            },
        )
        await session.execute(stmt)
    imp.status = "applied"
    imp.applied_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(imp)
    return imp


async def discard_import(session: AsyncSession, user_id: uuid.UUID, import_id: uuid.UUID) -> HoldingImport:
    imp = await get_import(session, user_id, import_id, lock=True)
    if imp.status != "pending_review":
        raise Conflict(f"Import is already {imp.status}")
    imp.status = "discarded"
    await session.commit()
    await session.refresh(imp)
    return imp


async def account_has_holdings(session: AsyncSession, account_id: uuid.UUID) -> bool:
    return (
        await session.execute(select(func.count()).select_from(Holding).where(Holding.account_id == account_id))
    ).scalar_one() > 0


# --- valuation --------------------------------------------------------------


async def _latest_prices(session: AsyncSession, isins: set[str]) -> dict[str, SecurityPrice]:
    if not isins:
        return {}
    stmt = (
        select(SecurityPrice)
        .where(SecurityPrice.isin.in_(isins))
        .distinct(SecurityPrice.isin)
        .order_by(SecurityPrice.isin, SecurityPrice.price_date.desc())
    )
    return {p.isin: p for p in (await session.execute(stmt)).scalars().all()}


class _Acc:
    def __init__(self) -> None:
        self.value = ZERO
        self.invested = ZERO
        self.gain = ZERO
        self.gain_basis = ZERO
        self.unpriced = 0

    def add(self, value, invested, gain) -> None:
        if value is None:
            self.unpriced += 1
        else:
            self.value += value
        if invested is not None:
            self.invested += invested
        if gain is not None:
            self.gain += gain
            self.gain_basis += invested

    def totals(self, rate: Decimal = Decimal(1)) -> dict:
        return {
            "value": _q2(self.value * rate),
            "invested": _q2(self.invested * rate),
            "gain": _q2(self.gain * rate),
            "gain_pct": _q2(self.gain / self.gain_basis * 100) if self.gain_basis > 0 else None,
            "unpriced": self.unpriced,
        }


def _value_holding(h: Holding, price: SecurityPrice | None, today: date) -> tuple[dict, Decimal | None, Decimal | None, Decimal | None]:
    invested = None if h.avg_cost is None else h.quantity * h.avg_cost
    value = None if price is None else h.quantity * price.close
    gain = value - invested if value is not None and invested is not None else None
    stale = price is None or (today - price.price_date).days > STALE_AFTER_DAYS
    out = {
        "id": h.id,
        "account_id": h.account_id,
        "isin": h.isin,
        "symbol": h.symbol,
        "name": h.name,
        "asset_class": h.asset_class,
        "quantity": h.quantity,
        "avg_cost": h.avg_cost,
        "invested": None if invested is None else _q2(invested),
        "price": None if price is None else price.close,
        "price_date": None if price is None else price.price_date,
        "value": None if value is None else _q2(value),
        "gain": None if gain is None else _q2(gain),
        "gain_pct": _q2(gain / invested * 100) if gain is not None and invested > 0 else None,
        "stale": stale,
    }
    return out, value, invested, gain


async def portfolio(
    session: AsyncSession,
    user_id: uuid.UUID,
    account_id: uuid.UUID | None = None,
    default_currency: str = HOLDINGS_CURRENCY,
    today: date | None = None,
) -> dict:
    today = today or today_ist()
    acc_stmt = select(Account).where(Account.user_id == user_id, Account.type == "brokerage", Account.is_active.is_(True))
    if account_id is not None:
        await get_brokerage_account(session, user_id, account_id)
        acc_stmt = acc_stmt.where(Account.id == account_id)
    accounts = list((await session.execute(acc_stmt.order_by(Account.created_at, Account.id))).scalars().all())
    holdings: list[Holding] = []
    if accounts:
        holdings = list(
            (
                await session.execute(
                    select(Holding)
                    .where(Holding.user_id == user_id, Holding.account_id.in_([a.id for a in accounts]))
                    .order_by(Holding.name, Holding.isin)
                )
            ).scalars().all()
        )
    prices = await _latest_prices(session, {h.isin for h in holdings})
    overall = _Acc()
    per_account: list[dict] = []
    for account in accounts:
        acc = _Acc()
        rows = []
        as_of = None
        for h in (h for h in holdings if h.account_id == account.id):
            out, value, invested, gain = _value_holding(h, prices.get(h.isin), today)
            rows.append(out)
            acc.add(value, invested, gain)
            overall.add(value, invested, gain)
            as_of = h.as_of if as_of is None else max(as_of, h.as_of)
        per_account.append(
            {
                "account_id": account.id,
                "account_name": account.name,
                "snapshot_as_of": as_of,
                "holdings": rows,
                "totals": acc.totals(),
            }
        )
    rate, currency, converted = Decimal(1), HOLDINGS_CURRENCY, False
    if default_currency.upper() != HOLDINGS_CURRENCY:
        try:
            rate = await get_rate(session, HOLDINGS_CURRENCY, default_currency)
            currency, converted = default_currency.upper(), True
        except RateUnavailable:
            rate = Decimal(1)  # graceful: report in INR rather than fail
    return {
        "holdings_currency": HOLDINGS_CURRENCY,
        "currency": currency,
        "converted": converted,
        "totals": overall.totals(rate),
        "accounts": per_account,
    }


async def account_holdings_values(
    session: AsyncSession, user_id: uuid.UUID, account_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Decimal]:
    """Priced holdings value per brokerage account (holdings currency). One pair of queries."""
    if not account_ids:
        return {}
    holdings = list(
        (
            await session.execute(
                select(Holding).where(Holding.user_id == user_id, Holding.account_id.in_(account_ids))
            )
        ).scalars().all()
    )
    prices = await _latest_prices(session, {h.isin for h in holdings})
    totals: dict[uuid.UUID, Decimal] = {a: ZERO for a in account_ids}
    for h in holdings:
        price = prices.get(h.isin)
        if price is not None:
            totals[h.account_id] += h.quantity * price.close
    return {a: _q2(v) for a, v in totals.items()}


# --- run markers / rate limit ---------------------------------------------------


async def try_mark_run(session: AsyncSession, name: str, now: datetime, not_after: datetime) -> bool:
    """Atomically record a run at ``now`` if the last run was before ``not_after``
    (or never). Commits. Returns whether this caller won the run."""
    stmt = pg_insert(JobRun).values(name=name, last_run_at=now)
    stmt = stmt.on_conflict_do_update(
        index_elements=["name"], set_={"last_run_at": stmt.excluded.last_run_at}, where=JobRun.last_run_at < not_after
    ).returning(JobRun.name)
    won = (await session.execute(stmt)).first() is not None
    await session.commit()
    return won


async def manual_refresh_gate(session: AsyncSession, user_id: uuid.UUID, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    if not await try_mark_run(session, f"prices_manual:{user_id}", now, now - timedelta(minutes=10)):
        raise RateLimited("Prices were refreshed recently. Try again in a few minutes.")
