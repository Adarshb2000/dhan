"""Budget business logic (NEXT_TASK.md §C). No FastAPI types.

Spend is always read through aggregate_net_by_category (Invariant 2) —
budgets never touch transaction_components. The list endpoint groups
budgets by their computed (period_start, period_end) window and runs one
aggregation query per distinct window (usually one).
"""

import calendar
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.budgets.schemas import BudgetCreate, BudgetUpdate
from app.categories.kinds import category_kind
from app.categories.service import aggregate_net_by_category, limit_band
from app.models import Budget, BudgetCategory, Category
from app.timeutil import IST, today_ist

ZERO = Decimal("0.00")

_FIXED_STRIDE_DAYS = {"daily": 1, "weekly": 7, "biweekly": 14}
_CALENDAR_STRIDE_MONTHS = {
    "monthly": 1,
    "quarterly": 3,
    "half_yearly": 6,
    "yearly": 12,
}


class BudgetError(Exception):
    """Raised for budget failures; router maps to HTTP responses."""


class BudgetNotFound(BudgetError):
    """Budget does not exist or belongs to another user (mapped to 404)."""


class BudgetValidationError(BudgetError):
    """Bad field values (mapped to 422)."""


def _add_months(d: date, months: int) -> date:
    """d shifted by whole months, day clamped to the target month's length
    (Jan 31 + 1 month = Feb 28/29). Hand-rolled — no dateutil (Invariant 3)."""
    month_index = d.month - 1 + months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def compute_period_bounds(
    period_type: str, start_date: date, today: date
) -> tuple[date, date]:
    """Inclusive [start, end] of the budget period containing `today`.

    Fixed strides (daily/weekly/biweekly) count whole strides from
    start_date. Calendar strides (monthly/quarterly/half_yearly/yearly)
    count whole stride-months, then step back until the clamped period
    start is not in the future — so a budget anchored on the 31st flips
    to its next window on the 28th/29th, not on the 1st.
    """
    if period_type in _FIXED_STRIDE_DAYS:
        stride = _FIXED_STRIDE_DAYS[period_type]
        index = max(0, (today - start_date).days // stride)
        period_start = start_date + timedelta(days=index * stride)
        return period_start, period_start + timedelta(days=stride - 1)

    stride = _CALENDAR_STRIDE_MONTHS[period_type]
    total_months = (today.year - start_date.year) * 12 + (
        today.month - start_date.month
    )
    index = max(0, total_months // stride)
    period_start = _add_months(start_date, index * stride)
    while period_start > today and index > 0:
        index -= 1
        period_start = _add_months(start_date, index * stride)
    period_end = _add_months(start_date, (index + 1) * stride) - timedelta(days=1)
    return period_start, period_end


def _period_label(period_type: str, start: date, end: date) -> str:
    if period_type == "daily":
        return start.strftime("%d %b %Y")
    if period_type == "weekly" or period_type == "biweekly":
        if start.month == end.month:
            return f"{start.day}–{end.day} {start.strftime('%b %Y')}"
        return f"{start.strftime('%d %b')} – {end.strftime('%d %b %Y')}"
    if period_type == "monthly":
        return start.strftime("%b %Y")
    if period_type == "yearly":
        return str(start.year)
    return f"{start.strftime('%d %b')} – {end.strftime('%d %b %Y')}"


def get_budget_progress(
    budget: Budget,
    period_start: date,
    period_end: date,
    totals: dict[uuid.UUID, Decimal],
) -> dict:
    """Per-budget progress (NEXT_TASK.md §C13). Public by name — Phase 9's
    casino module calls `get_budget_progress` in-process for its "leisure
    remaining" figure; nothing else enforces that contract before then."""
    category_ids = [bc.category_id for bc in budget.budget_categories]
    spent = sum((totals.get(category_id, ZERO) for category_id in category_ids), ZERO)
    percent_used = round(float(spent / budget.amount * 100), 2)
    return {
        "period_start": period_start,
        "period_end": period_end,
        "period_label": _period_label(budget.period_type, period_start, period_end),
        "spent": spent,
        "remaining": budget.amount - spent,
        "percent_used": percent_used,
        "status": limit_band(percent_used),
    }


def _budget_dict(budget: Budget, category_ids: list[uuid.UUID]) -> dict:
    return {
        "id": budget.id,
        "name": budget.name,
        "amount": budget.amount,
        "period_type": budget.period_type,
        "start_date": budget.start_date,
        "is_active": budget.is_active,
        "created_at": budget.created_at,
        "category_ids": category_ids,
    }


async def _owned_budget(
    session: AsyncSession, user_id: uuid.UUID, budget_id: uuid.UUID
) -> Budget:
    stmt = (
        select(Budget)
        .where(Budget.id == budget_id, Budget.user_id == user_id)
        .options(selectinload(Budget.budget_categories))
    )
    budget = (await session.execute(stmt)).scalar_one_or_none()
    if budget is None:
        raise BudgetNotFound("Budget not found")
    return budget


async def _validate_category_ids(
    session: AsyncSession, user_id: uuid.UUID, category_ids: list[uuid.UUID]
) -> None:
    """Every referenced category must exist, belong to the caller, and be a
    leaf (a parent would double-count its children in the aggregation)."""
    if not category_ids:
        raise BudgetValidationError("category_ids must not be empty")
    stmt = select(Category.id).where(
        Category.user_id == user_id, Category.id.in_(category_ids)
    )
    owned = set((await session.execute(stmt)).scalars().all())
    missing = [str(cid) for cid in category_ids if cid not in owned]
    if missing:
        raise BudgetValidationError(f"Unknown categories: {', '.join(missing)}")
    stmt = select(Category.id, Category.path).where(
        Category.id.in_(category_ids)
    )
    wrong_kind = [str(cid) for cid, path in (await session.execute(stmt)).all() if category_kind(path) != "expense"]
    if wrong_kind:
        raise BudgetValidationError(
            f"Budget categories must be expense categories: {', '.join(wrong_kind)}"
        )
    stmt = select(Category.id).where(
        Category.id.in_(category_ids), Category.is_leaf.is_(False)
    )
    non_leaf = list((await session.execute(stmt)).scalars().all())
    if non_leaf:
        raise BudgetValidationError(
            f"Budget categories must be leaves: {', '.join(str(c) for c in non_leaf)}"
        )


async def create_budget(
    session: AsyncSession, user_id: uuid.UUID, data: BudgetCreate
) -> dict:
    """Create a budget and its BudgetCategory rows. Returns the response
    dict — the relationship is populated via FK inserts, so the caller
    must not touch budget.budget_categories (async lazy load)."""
    await _validate_category_ids(session, user_id, data.category_ids)
    budget = Budget(
        user_id=user_id,
        name=data.name,
        amount=data.amount,
        period_type=data.period_type,
        start_date=data.start_date,
    )
    session.add(budget)
    await session.flush()
    for category_id in data.category_ids:
        session.add(BudgetCategory(budget_id=budget.id, category_id=category_id))
    await session.commit()
    return _budget_dict(budget, list(data.category_ids))


async def list_budgets(
    session: AsyncSession,
    user_id: uuid.UUID,
    include_inactive: bool = False,
    today: date | None = None,
) -> list[dict]:
    today = today or today_ist()
    stmt = select(Budget).where(Budget.user_id == user_id)
    if not include_inactive:
        stmt = stmt.where(Budget.is_active.is_(True))
    stmt = stmt.options(selectinload(Budget.budget_categories))
    budgets = list((await session.execute(stmt)).scalars().all())

    # Group by computed window: one aggregation query per distinct
    # (period_start, period_end), not per budget (NEXT_TASK.md §C13).
    windows: dict[tuple[date, date], list[Budget]] = {}
    for budget in budgets:
        anchor = budget.start_date or budget.created_at.astimezone(IST).date()
        window = compute_period_bounds(budget.period_type, anchor, today)
        windows.setdefault(window, []).append(budget)

    totals_by_window = {
        window: await aggregate_net_by_category(session, user_id, window[0], window[1])
        for window in windows
    }

    results = []
    for budget in budgets:
        anchor = budget.start_date or budget.created_at.date()
        window = compute_period_bounds(budget.period_type, anchor, today)
        base = _budget_dict(budget, [bc.category_id for bc in budget.budget_categories])
        base.update(get_budget_progress(budget, window[0], window[1], totals_by_window[window]))
        results.append(base)
    return results


async def get_budget(
    session: AsyncSession,
    user_id: uuid.UUID,
    budget_id: uuid.UUID,
    today: date | None = None,
) -> dict:
    budget = await _owned_budget(session, user_id, budget_id)
    anchor = budget.start_date or budget.created_at.date()
    window = compute_period_bounds(budget.period_type, anchor, today or today_ist())
    totals = await aggregate_net_by_category(
        session, user_id, window[0], window[1]
    )
    category_ids = [bc.category_id for bc in budget.budget_categories]

    breakdown = []
    if category_ids:
        stmt = select(Category).where(Category.id.in_(category_ids))
        categories = {cat.id: cat for cat in (await session.execute(stmt)).scalars()}
        breakdown = [
            {
                "category_id": category_id,
                "name": categories[category_id].name,
                "path": categories[category_id].path,
                "spent": totals.get(category_id, ZERO),
            }
            for category_id in sorted(
                category_ids, key=lambda cid: categories[cid].path
            )
        ]

    result = _budget_dict(budget, category_ids)
    result.update(get_budget_progress(budget, window[0], window[1], totals))
    result["categories"] = breakdown
    return result


async def update_budget(
    session: AsyncSession,
    user_id: uuid.UUID,
    budget_id: uuid.UUID,
    data: BudgetUpdate,
) -> dict:
    """Partial update; `category_ids` replaces the whole set. Returns the
    response dict — after the bulk delete / re-insert the in-memory
    relationship is stale, so it must not be read."""
    budget = await _owned_budget(session, user_id, budget_id)
    updates = data.model_dump(exclude_unset=True)

    for field in ("name", "amount", "period_type", "start_date", "is_active"):
        if field in updates:
            setattr(budget, field, updates[field])

    if "category_ids" in updates:
        await _validate_category_ids(session, user_id, updates["category_ids"])
        await session.execute(
            delete(BudgetCategory).where(BudgetCategory.budget_id == budget.id)
        )
        for category_id in updates["category_ids"]:
            session.add(BudgetCategory(budget_id=budget.id, category_id=category_id))
        category_ids = list(updates["category_ids"])
    else:
        category_ids = [bc.category_id for bc in budget.budget_categories]

    await session.commit()
    return _budget_dict(budget, category_ids)


async def delete_budget(
    session: AsyncSession, user_id: uuid.UUID, budget_id: uuid.UUID
) -> None:
    budget = await _owned_budget(session, user_id, budget_id)
    await session.delete(budget)
    await session.commit()
