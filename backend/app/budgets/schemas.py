"""Budget schemas (NEXT_TASK.md §C)."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

PeriodType = Literal[
    "daily", "weekly", "biweekly", "monthly", "quarterly", "half_yearly", "yearly"
]


class BudgetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    amount: Decimal = Field(gt=0)
    period_type: PeriodType
    start_date: date | None = None
    category_ids: list[uuid.UUID] = Field(min_length=1)


class BudgetUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    amount: Decimal | None = Field(default=None, gt=0)
    period_type: PeriodType | None = None
    start_date: date | None = None
    category_ids: list[uuid.UUID] | None = Field(default=None, min_length=1)
    is_active: bool | None = None


class BudgetOut(BaseModel):
    id: uuid.UUID
    name: str
    amount: Decimal
    period_type: str
    start_date: date | None
    is_active: bool
    created_at: datetime
    category_ids: list[uuid.UUID]


class BudgetProgressOut(BudgetOut):
    period_start: date
    period_end: date
    period_label: str
    spent: Decimal
    remaining: Decimal
    percent_used: float
    status: str


class BudgetCategoryBreakdown(BaseModel):
    category_id: uuid.UUID
    name: str
    path: str
    spent: Decimal


class BudgetDetailOut(BudgetProgressOut):
    categories: list[BudgetCategoryBreakdown]


class BudgetSuggestion(BaseModel):
    group_path: str
    group_name: str
    category_ids: list[uuid.UUID]
    monthly_average: Decimal
    suggested: Decimal
    has_budget: bool


class BudgetSuggestions(BaseModel):
    months: list[str]
    ready: bool
    suggestions: list[BudgetSuggestion]


class SuggestionPick(BaseModel):
    group_path: str
    amount: Decimal | None = Field(default=None, gt=0, le=Decimal("10000000000"))


class SuggestionsApply(BaseModel):
    picks: list[SuggestionPick] = Field(min_length=1, max_length=50)
