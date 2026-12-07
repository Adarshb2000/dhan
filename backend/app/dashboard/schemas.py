"""Dashboard response schemas. Every money figure is in the user's default
currency (R2); Decimal serialises as a JSON string like everywhere else."""

import uuid
from datetime import date
from decimal import Decimal

from pydantic import BaseModel

from app.accounts.schemas import AccountOut


class PeriodFigures(BaseModel):
    date_from: date
    date_to: date
    spent: Decimal
    income: Decimal
    net: Decimal


class PeriodChange(BaseModel):
    """Percent change vs the previous period; null when previous is 0."""

    spent: Decimal | None
    income: Decimal | None
    net: Decimal | None


class SummaryOut(BaseModel):
    period: str
    currency: str
    current: PeriodFigures
    previous: PeriodFigures
    change: PeriodChange


class CategorySpend(BaseModel):
    category_id: uuid.UUID | None
    name: str
    path: str
    spent: Decimal
    percent: Decimal


class SpendingByCategoryOut(BaseModel):
    date_from: date
    date_to: date
    depth: int
    currency: str
    total: Decimal
    items: list[CategorySpend]


class TrendPoint(BaseModel):
    month: str  # YYYY-MM
    month_start: date
    spent: Decimal


class TopMerchant(BaseModel):
    merchant: str
    name: str
    count: int
    total: Decimal


class AccountBalancesOut(BaseModel):
    currency: str
    total_in_default: Decimal
    accounts: list[AccountOut]

