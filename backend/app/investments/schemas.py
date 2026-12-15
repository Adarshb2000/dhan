"""Investments request/response schemas. Money is Decimal (JSON string)."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, Field


class ImportRow(BaseModel):
    isin: str
    symbol: str | None
    name: str
    asset_class: str
    quantity: Decimal
    avg_cost: Decimal | None


class DiffChange(BaseModel):
    isin: str
    symbol: str | None = None
    name: str
    old_quantity: Decimal
    new_quantity: Decimal
    old_avg_cost: Decimal | None
    new_avg_cost: Decimal | None
    avg_cost_kept: bool = False  # the import had no cost; the stored one stays


class DiffRemoved(BaseModel):
    isin: str
    symbol: str | None = None
    name: str
    quantity: Decimal
    avg_cost: Decimal | None


class ImportDiff(BaseModel):
    added: list[ImportRow]
    changed: list[DiffChange]
    removed: list[DiffRemoved]


class ImportSummary(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID | None  # null: a statement section that matched no account
    source: str
    filename: str
    as_of: date
    status: str
    created_at: datetime
    applied_at: datetime | None
    row_count: int
    warnings: list[str]
    email_subject: str | None = None
    section_label: str | None = None


class ImportOut(ImportSummary):
    diff: ImportDiff
    remembered: bool | None = None  # unlock only: whether the password was stored


class ApplyIn(BaseModel):
    account_id: uuid.UUID | None = None


class TradeAccountIn(BaseModel):
    account_id: uuid.UUID


class TradeActionOut(BaseModel):
    undone: int | None = None
    applied: int | None = None
    held: int | None = None
    superseded: int | None = None


class UnlockIn(BaseModel):
    password: str = Field(repr=False)  # no length constraint: a validation error would echo the input
    remember: bool = False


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


class TradeOut(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID | None
    trade_date: date
    symbol: str
    name: str
    side: str
    quantity: Decimal
    price: Decimal
    contract_note_no: str
    status: str
    reason: str | None
    reason_text: str | None = None


class LastSnapshot(BaseModel):
    source: str
    as_of: date


class AccountPortfolio(BaseModel):
    account_id: uuid.UUID
    account_name: str
    snapshot_as_of: date | None
    holdings: list[HoldingOut]
    totals: Totals  # holdings currency (INR)
    last_snapshot: LastSnapshot | None = None
    trades: list[TradeOut] = []  # applied contract-note trades dated after the last snapshot
    held_trades: list[TradeOut] = []


class PortfolioOut(BaseModel):
    holdings_currency: str  # holdings are assumed to be INR
    currency: str  # currency of `totals`: the user's default, or INR if no rate was available
    converted: bool
    totals: Totals
    accounts: list[AccountPortfolio]
    unassigned_trades: list[TradeOut] = []  # held for want of an account


class PriceRefreshOut(BaseModel):
    held: int
    updated: int
    amfi: str
    nse: str
