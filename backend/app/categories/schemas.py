"""Category schemas (NEXT_TASK.md §B).

The flat list keeps exactly the Phase 2 key set: `CategoryOut` must not
grow (tests assert the exact keys). Tree nodes add the parent/limit
fields and a recursive `children` list.
"""

import uuid
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from app.icons import Icon


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    parent_id: uuid.UUID | None
    path: str
    level: int
    sort_order: int
    is_leaf: bool
    icon: str | None = None


class CategoryNodeOut(BaseModel):
    """One node of the nested tree (GET /categories/tree)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    parent_id: uuid.UUID | None
    path: str
    level: int
    sort_order: int
    spending_limit: Decimal | None
    spending_limit_period: str | None
    is_leaf: bool
    is_default: bool
    icon: str | None = None
    children: list["CategoryNodeOut"] = []


class AggregatedCategoryNodeOut(CategoryNodeOut):
    """Tree node plus net spend and limit state (GET /categories/tree/aggregated).

    `spent` is Decimal so JSON carries it as a string ("750.00") — never a
    lossy float. `limit_status` ∈ {ok, warning, over, none} (NEXT_TASK.md §10).
    `children` must be re-declared so nested nodes keep the aggregated
    fields instead of being coerced back to CategoryNodeOut.
    """

    spent: Decimal
    limit_used_pct: float | None
    limit_status: str
    children: list["AggregatedCategoryNodeOut"] = []


class CategoryCreate(BaseModel):
    name: str
    parent_id: uuid.UUID | None = None
    spending_limit: Decimal | None = None
    spending_limit_period: str | None = None
    sort_order: int | None = None
    icon: Icon = None


class CategoryUpdate(BaseModel):
    name: str | None = None
    spending_limit: Decimal | None = None
    spending_limit_period: str | None = None
    sort_order: int | None = None
    icon: Icon = None


class CategoryMove(BaseModel):
    parent_id: uuid.UUID | None = None
    sort_order: int | None = None
