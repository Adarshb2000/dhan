"""Statement import request/response schemas."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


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


class DuplicateIn(BaseModel):
    """The row of an earlier file of the same upload that this row repeats."""

    import_id: uuid.UUID
    line: int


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
    duplicate_in: DuplicateIn | None = None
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
    batch_id: uuid.UUID | None = None
    mapping_source: Literal["detected", "saved", "user"] = "detected"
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
    deposits: int = 0  # rows that funded or paid out a fixed deposit (Phase 22.7)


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


# ------------------------------------------------------------------ batches (Phase 22)


class BatchFile(BaseModel):
    """One file of an upload. ``id`` is None for a file that was not taken (``error`` says why)."""

    id: uuid.UUID | None
    filename: str
    file_type: str | None = None
    status: str | None = None
    row_count: int = 0
    mapping_source: Literal["detected", "saved", "user"] | None = None
    pages: Pages | None = None
    error: str | None = None
    already_added: bool = False
    counts: Counts | None = None
    model_rows: int = 0
    repeated: int = 0  # rows that only repeat an earlier file of the same upload
    preview: list[PreviewRow] = []
    duplicates: list[PreviewRow] = []
    skipped: list[SkippedRow] = []
    date_from: date | None = None
    date_to: date | None = None
    message: str | None = None
    added: int | None = None


class BatchLayout(BaseModel):
    """Pending files that share one header layout: one column editor for all of them."""

    signature: str | None
    columns: list[str]
    mapping: MappingOut
    mapping_source: Literal["detected", "saved", "user"]
    import_ids: list[uuid.UUID]


class BatchBlocked(BaseModel):
    id: uuid.UUID
    filename: str
    reason: Literal["processing", "needs_password"]


class BatchTotals(BaseModel):
    files: int
    pending: int
    applied: int
    new: int
    duplicate: int  # already in paisa
    repeated: int
    skipped: int
    added: int
    deposits: int = 0


class BatchOut(BaseModel):
    batch_id: uuid.UUID
    account_id: uuid.UUID
    account_name: str | None
    files: list[BatchFile]
    layouts: list[BatchLayout]
    totals: BatchTotals
    blocked: list[BatchBlocked]


class BatchMappingIn(BaseModel):
    """The group is named by its layout signature, or by any import of it (a file with no header row has no signature)."""

    model_config = ConfigDict(extra="forbid")

    signature: str | None = None
    import_id: uuid.UUID | None = None
    mapping: MappingIn


class BatchUnlockIn(BaseModel):
    # No length limits: a validation error would echo the input.
    password: str = Field(repr=False)
    remember: bool = False


class BatchUnlockOut(BaseModel):
    opened: list[uuid.UUID]
    locked: list[uuid.UUID]
    remembered: bool
