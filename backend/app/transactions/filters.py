"""Transaction list filters.

A WHERE builder — the base statement selects only from ``transactions``.
Component/tag filters are EXISTS subqueries, so pagination math never sees
row multiplication from joining against child tables.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import aliased

from app.models import Category, Transaction, TransactionComponent, TransactionTag


@dataclass
class TransactionFilters:
    page: int = 1
    per_page: int = 20
    date_from: date | None = None
    date_to: date | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    account_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    type: str | None = None
    status: str | None = None
    search: str | None = None
    tag_ids: list[uuid.UUID] = field(default_factory=list)
    sort_by: Literal["date", "amount"] = "date"
    sort_dir: Literal["asc", "desc"] = "desc"


def apply_filters(
    stmt,
    filters: TransactionFilters,
    *,
    category_path: str | None = None,
):
    """Add WHERE conditions. ``category_path`` is the resolved path for
    ``filters.category_id``; prefix-matching it includes child categories."""
    if filters.date_from is not None:
        stmt = stmt.where(
            Transaction.date
            >= datetime.combine(filters.date_from, time.min, tzinfo=timezone.utc)
        )
    if filters.date_to is not None:
        # Inclusive: everything strictly before the start of the next day.
        stmt = stmt.where(
            Transaction.date
            < datetime.combine(filters.date_to + timedelta(days=1), time.min, tzinfo=timezone.utc)
        )
    if filters.amount_min is not None:
        stmt = stmt.where(Transaction.total_amount >= filters.amount_min)
    if filters.amount_max is not None:
        stmt = stmt.where(Transaction.total_amount <= filters.amount_max)
    if filters.account_id is not None:
        stmt = stmt.where(
            or_(
                Transaction.source_account_id == filters.account_id,
                Transaction.destination_account_id == filters.account_id,
            )
        )
    if category_path is not None:
        component = aliased(TransactionComponent)
        category = aliased(Category)
        stmt = stmt.where(
            select(component.id)
            .join(category, category.id == component.category_id)
            .where(
                component.transaction_id == Transaction.id,
                category.path.like(f"{category_path}%"),
            )
            .exists()
        )
    if filters.type is not None:
        stmt = stmt.where(Transaction.type == filters.type)
    if filters.status is not None:
        stmt = stmt.where(Transaction.status == filters.status)
    if filters.search:
        pattern = f"%{filters.search.strip().lower()}%"
        stmt = stmt.where(
            or_(
                func.lower(Transaction.description).like(pattern),
                func.lower(func.coalesce(Transaction.notes, "")).like(pattern),
            )
        )
    if filters.tag_ids:
        link = aliased(TransactionTag)
        stmt = stmt.where(
            select(link.tag_id)
            .where(link.transaction_id == Transaction.id, link.tag_id.in_(filters.tag_ids))
            .exists()
        )
    return stmt


def apply_sort(stmt, filters: TransactionFilters):
    column = Transaction.date if filters.sort_by == "date" else Transaction.total_amount
    column = column.asc() if filters.sort_dir == "asc" else column.desc()
    return stmt.order_by(column, Transaction.created_at.desc(), Transaction.id)
