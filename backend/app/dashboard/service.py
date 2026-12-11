"""Dashboard business logic (R2). No FastAPI types.

All spend figures come from the categories aggregation functions (the single
source of truth, net of splits, in the default currency). Income is the only
figure computed here, and it is not spend. Everything is computed on read.
"""

import calendar
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import service as account_service
from app.budgets.service import list_budgets
from app.categories.service import (
    aggregate_net_by_category,
    aggregate_net_by_merchant,
    aggregate_net_by_month,
    list_categories,
)
from app.models import Transaction
from app.timeutil import day_start
from app.transactions import service as tx_service
from app.transactions.filters import TransactionFilters
from app.transactions.schemas import tx_out

ZERO = Decimal("0.00")
PERIODS = ("weekly", "monthly", "yearly")


class DashboardValidationError(Exception):
    """Bad query values (mapped to 422)."""


def period_bounds(period: str, today: date) -> tuple[date, date]:
    """Inclusive [start, end] of the calendar period containing `today`.

    weekly = ISO week (Mon-Sun); monthly = calendar month; yearly = calendar
    year. Not budget-anchored, so compute_period_bounds is not reused.
    """
    if period == "weekly":
        start = today - timedelta(days=today.weekday())
        return start, start + timedelta(days=6)
    if period == "monthly":
        last = calendar.monthrange(today.year, today.month)[1]
        return today.replace(day=1), today.replace(day=last)
    if period == "yearly":
        return date(today.year, 1, 1), date(today.year, 12, 31)
    raise DashboardValidationError(f"period must be one of {list(PERIODS)}")


def previous_period_bounds(period: str, start: date) -> tuple[date, date]:
    """The period immediately before the one starting at `start`."""
    return period_bounds(period, start - timedelta(days=1))


def _add_months(month_start: date, months: int) -> date:
    index = month_start.year * 12 + month_start.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _pct_change(current: Decimal, previous: Decimal) -> Decimal | None:
    if previous == 0:
        return None
    return ((current - previous) / abs(previous) * 100).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def _day_start(day: date) -> datetime:
    return day_start(day)


async def _income_for_periods(
    session: AsyncSession,
    user_id: uuid.UUID,
    current: tuple[date, date],
    previous: tuple[date, date],
) -> tuple[Decimal, Decimal]:
    """Confirmed income in default currency for both periods, one query."""
    converted = func.round(Transaction.total_amount * Transaction.exchange_rate, 2)

    def window(bounds: tuple[date, date]):
        return func.coalesce(
            func.sum(
                case(
                    (
                        (Transaction.date >= _day_start(bounds[0]))
                        & (Transaction.date < _day_start(bounds[1] + timedelta(days=1))),
                        converted,
                    ),
                    else_=ZERO,
                )
            ),
            ZERO,
        )

    stmt = select(window(current), window(previous)).where(
        Transaction.user_id == user_id,
        Transaction.status == "confirmed",
        Transaction.type == "income",
        Transaction.date >= _day_start(previous[0]),
        Transaction.date < _day_start(current[1] + timedelta(days=1)),
    )
    cur, prev = (await session.execute(stmt)).one()
    return Decimal(str(cur)), Decimal(str(prev))


async def get_summary(
    session: AsyncSession,
    user_id: uuid.UUID,
    default_currency: str,
    period: str,
    today: date,
) -> dict:
    cur_bounds = period_bounds(period, today)
    prev_bounds = previous_period_bounds(period, cur_bounds[0])

    cur_spent = sum((await aggregate_net_by_category(session, user_id, *cur_bounds)).values(), ZERO)
    prev_spent = sum((await aggregate_net_by_category(session, user_id, *prev_bounds)).values(), ZERO)
    cur_income, prev_income = await _income_for_periods(session, user_id, cur_bounds, prev_bounds)

    def figures(bounds, spent, income) -> dict:
        return {
            "date_from": bounds[0],
            "date_to": bounds[1],
            "spent": spent,
            "income": income,
            "net": income - spent,
        }

    current = figures(cur_bounds, cur_spent, cur_income)
    previous = figures(prev_bounds, prev_spent, prev_income)
    return {
        "period": period,
        "currency": default_currency,
        "current": current,
        "previous": previous,
        "change": {
            key: _pct_change(current[key], previous[key]) for key in ("spent", "income", "net")
        },
    }


async def spending_by_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    default_currency: str,
    date_from: date,
    date_to: date,
    depth: int,
) -> dict:
    """Rollup of the one aggregation by path prefix: a leaf's spend is added to
    its ancestor at `depth` below the root (depth 1 = top-level categories)."""
    categories = await list_categories(session, user_id)
    totals = await aggregate_net_by_category(session, user_id, date_from, date_to)
    by_id = {category.id: category for category in categories}
    names = {category.path: (category.id, category.name) for category in categories}

    rolled: dict[str, Decimal] = {}
    for category_id, amount in totals.items():
        category = by_id.get(category_id)
        if category is None:
            continue
        key = "/".join(category.path.split("/")[: depth + 1])
        rolled[key] = rolled.get(key, ZERO) + amount

    total = sum(rolled.values(), ZERO)
    items = []
    for path, spent in sorted(rolled.items(), key=lambda kv: (-kv[1], kv[0])):
        category_id, name = names.get(path, (None, path.rsplit("/", 1)[-1]))
        percent = (spent / total * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if total else ZERO
        items.append(
            {"category_id": category_id, "name": name, "path": path, "spent": spent, "percent": percent}
        )
    return {
        "date_from": date_from,
        "date_to": date_to,
        "depth": depth,
        "currency": default_currency,
        "total": total,
        "items": items,
    }


async def spending_trend(
    session: AsyncSession, user_id: uuid.UUID, months: int, today: date
) -> list[dict]:
    """Net spend for the last `months` calendar months, oldest first,
    zero-filled. One aggregation query."""
    first = _add_months(today.replace(day=1), -(months - 1))
    last_day = calendar.monthrange(today.year, today.month)[1]
    totals = await aggregate_net_by_month(session, user_id, first, today.replace(day=last_day))
    points = []
    for offset in range(months):
        month_start = _add_months(first, offset)
        points.append(
            {
                "month": month_start.strftime("%Y-%m"),
                "month_start": month_start,
                "spent": totals.get(month_start, ZERO),
            }
        )
    return points


async def budget_progress(session: AsyncSession, user_id: uuid.UUID, today: date) -> list[dict]:
    """Active budgets through the existing budgets service (no re-derived math)."""
    return await list_budgets(session, user_id, include_inactive=False, today=today)


async def recent_transactions(session: AsyncSession, user_id: uuid.UUID, limit: int) -> list:
    filters = TransactionFilters(
        page=1, per_page=limit, status="confirmed", sort_by="date", sort_dir="desc"
    )
    items, _ = await tx_service.list_transactions(session, user_id, filters)
    primary_names = await tx_service.primary_category_names(session, [tx.id for tx in items])
    leg_ids = [
        account_id
        for tx in items
        for account_id in (tx.source_account_id, tx.destination_account_id)
        if account_id is not None
    ]
    names = await tx_service.account_names(session, leg_ids)
    return [
        tx_out(
            tx,
            category_name=primary_names.get(tx.id),
            source_account_name=names.get(tx.source_account_id),
            destination_account_name=names.get(tx.destination_account_id),
        )
        for tx in items
    ]


async def account_balances(
    session: AsyncSession, user_id: uuid.UUID, default_currency: str
) -> dict:
    accounts = await account_service.list_accounts(session, user_id, False)
    balances = await account_service.get_balances(session, [a.id for a in accounts])
    in_default = await account_service.balances_in_default(
        session, accounts, balances, default_currency
    )
    # Persist any FX rates fetched while resolving (reads must cache them).
    await session.commit()
    return {
        "currency": default_currency,
        "total_in_default": sum((v for v in in_default.values() if v is not None), ZERO),
        "accounts": [
            {
                "id": a.id,
                "name": a.name,
                "type": a.type,
                "currency": a.currency,
                "last_four_digits": a.last_four_digits,
                "client_id": a.client_id,
                "bank_name": a.bank_name,
                "opening_balance": a.opening_balance,
                "icon": a.icon,
                "is_active": a.is_active,
                "balance": balances[a.id],
                "balance_in_default": in_default[a.id],
            }
            for a in accounts
        ],
    }


async def top_merchants(
    session: AsyncSession,
    user_id: uuid.UUID,
    date_from: date,
    date_to: date,
    limit: int,
) -> list[dict]:
    return await aggregate_net_by_merchant(session, user_id, date_from, date_to, limit)
