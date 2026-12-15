"""Mail API schemas."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class AddressOut(BaseModel):
    enabled: bool
    address: str | None = None
    local_part: str | None = None
    domain: str | None = None


class OutcomeOut(BaseModel):
    task_status: str
    unlinked_reason: str | None
    linked_transaction_id: uuid.UUID | None
    matched_transaction_id: uuid.UUID | None
    holding_import_ids: list[str]
    needs_password: bool = False


class MessageOut(BaseModel):
    id: uuid.UUID
    received_at: datetime
    size_bytes: int
    kind: str
    status: str
    locked: bool
    meta_sealed: str | None  # base64; None when locked
    outcome: OutcomeOut | None
    summary: str
    transport_tls: str | None = None
    source: str | None = None
    task_id: uuid.UUID | None = None  # the email task, for POST /ai/tasks/{task_id}/find-payment
    can_find_payment: bool = False


class CursorOut(BaseModel):
    before: datetime
    before_id: uuid.UUID


class MessagePage(BaseModel):
    items: list[MessageOut]
    next_cursor: CursorOut | None


class RawOut(BaseModel):
    raw_sealed: str  # base64
    transport_tls: str | None = None


class DeleteAllRequest(BaseModel):
    confirm: Literal["delete all"]


class ImportFile(BaseModel):
    size: int


class ImportStart(BaseModel):
    kind: Literal["mbox", "eml", "zip"]
    files: list[ImportFile]
    total_bytes: int


class ImportLimitsOut(BaseModel):
    max_bytes: int
    max_messages: int
    max_mbox_files: int
    max_eml_files: int


class ChunkOut(BaseModel):
    size: int  # bytes of the file stored so far


class ImportOut(BaseModel):
    id: uuid.UUID
    status: str  # uploading, queued, running, done, failed, cancelled
    kind: str = "mbox"
    file_sizes: list[int] = []
    uploaded_bytes: list[int] | None = None  # while uploading: bytes stored per file
    total: int
    stored: int
    duplicate: int
    skipped: int
    skipped_reasons: dict[str, int]
    error: str | None
    created_at: datetime
    finished_at: datetime | None

    model_config = {"from_attributes": True}
