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
    # True when the user has no mail key yet (never logged in since the upgrade): the address works
    # but mail is refused until they log in again.
    key_missing: bool = False


class OutcomeOut(BaseModel):
    task_status: str
    unlinked_reason: str | None
    linked_transaction_id: uuid.UUID | None
    matched_transaction_id: uuid.UUID | None
    holding_import_ids: list[str]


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


class CursorOut(BaseModel):
    before: datetime
    before_id: uuid.UUID


class MessagePage(BaseModel):
    items: list[MessageOut]
    next_cursor: CursorOut | None


class RawOut(BaseModel):
    raw_sealed: str  # base64


class DeleteAllRequest(BaseModel):
    confirm: Literal["delete all"]
