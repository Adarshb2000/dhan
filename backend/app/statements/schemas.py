"""Statement import request/response schemas."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


class MappingIn(BaseModel):
    """Column indexes are 0-based; header_row is 1-based. A field left out or null is unmapped."""

    model_config = ConfigDict(extra="forbid")

    header_row: int | None = None
    date: int | None = None
    description: int | None = None
    reference: int | None = None
    debit: int | None = None
    credit: int | None = None
    amount: int | None = None
    type: int | None = None
    balance: int | None = None
    unsigned_as: Literal["debit", "credit"] | None = None  # what an amount with no sign or Dr/Cr means


class MappingOut(BaseModel):
    header_row: int | None
    date: int | None
    description: int | None
    reference: int | None
    debit: int | None
    credit: int | None
    amount: int | None
    type: int | None
    balance: int | None
    unsigned_as: Literal["debit", "credit"] | None = None


class PreviewRow(BaseModel):
    line: int
    date: date
    description: str
    reference: str | None
    amount: Decimal
    direction: str  # "debit" | "credit"
    balance: Decimal | None
    state: str  # "new" | "duplicate" | "added"
    duplicate_of: uuid.UUID | None
    low_confidence: bool = False  # read by the model, not from a table: check it


class SkippedRow(BaseModel):
    line: int
    text: str
    reason: str


class Counts(BaseModel):
    new: int
    duplicate: int
    skipped: int


class Pages(BaseModel):
    total: int  # pages the model reads for this import
    done: int
    failed: int


class ImportOut(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    account_name: str | None
    filename: str
    file_type: str
    status: str
    created_at: datetime
    applied_at: datetime | None
    mapping: MappingOut
    columns: list[str]
    counts: Counts
    pages: Pages | None = None
    model_rows: int = 0  # new rows the model read (low confidence)
    preview: list[PreviewRow]  # the first rows that are new
    duplicates: list[PreviewRow]  # rows already in paisa (capped), each linking to its transaction
    skipped: list[SkippedRow]
    date_from: date | None
    date_to: date | None
    message: str | None
    added: int | None  # set once applied


class ImportSummary(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    account_name: str | None
    filename: str
    status: str
    created_at: datetime
    rows: int
    added: int | None


class ApproveAllOut(BaseModel):
    approved: int
