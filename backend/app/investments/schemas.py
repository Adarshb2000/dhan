"""Investments request/response schemas. Money is Decimal (JSON string)."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel


class ImportRow(BaseModel):
    isin: str
    symbol: str | None
    name: str
    asset_class: str
    quantity: Decimal
    avg_cost: Decimal | None


class DiffChange(BaseModel):
    isin: str
    name: str
    old_quantity: Decimal
    new_quantity: Decimal
    old_avg_cost: Decimal | None
    new_avg_cost: Decimal | None


class DiffRemoved(BaseModel):
    isin: str
    name: str
    quantity: Decimal
    avg_cost: Decimal | None


class ImportDiff(BaseModel):
    added: list[ImportRow]
    changed: list[DiffChange]
    removed: list[DiffRemoved]


class ImportOut(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    source: str
    filename: str
    as_of: date
    status: str
    created_at: datetime
    applied_at: datetime | None
    row_count: int
    warnings: list[str]
    diff: ImportDiff


class HoldingOut(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    isin: str
    symbol: str | None
    name: str
    asset_class: str
    quantity: Decimal
    avg_cost: Decimal | None
    invested: Decimal | None
    price: Decimal | None
    price_date: date | None
    value: Decimal | None
    gain: Decimal | None
    gain_pct: Decimal | None
    stale: bool


class Totals(BaseModel):
    value: Decimal
    invested: Decimal
    gain: Decimal
    gain_pct: Decimal | None
    unpriced: int  # holdings without any price (excluded from value and gain)


class AccountPortfolio(BaseModel):
    account_id: uuid.UUID
    account_name: str
    snapshot_as_of: date | None
    holdings: list[HoldingOut]
    totals: Totals  # holdings currency (INR)


class PortfolioOut(BaseModel):
    holdings_currency: str  # holdings are assumed to be INR
    currency: str  # currency of `totals`: the user's default, or INR if no rate was available
    converted: bool
    totals: Totals
    accounts: list[AccountPortfolio]


class PriceRefreshOut(BaseModel):
    held: int
    updated: int
    amfi: str
    nse: str
