"""Locked-document schemas. Never a path, never a password in a response."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class LockedItem(BaseModel):
    kind: Literal["receipt", "statement", "statement_import"]
    id: uuid.UUID  # the receipt's task id, or the statement import id
    title: str
    source: Literal["upload", "mail"]
    inbox_message_id: uuid.UUID | None = None  # the mail it came with; None for uploads, or a deleted/old-key mail
    sender_domain: str | None = None
    received_at: datetime


class UnlockIn(BaseModel):
    # No length limits: a validation error would echo the input.
    password: str = Field(repr=False)
    remember: bool = False


class UnlockOut(BaseModel):
    kind: Literal["receipt", "statement", "statement_import"]
    id: uuid.UUID
    status: str  # "queued" (receipt, now processing), "pending_review" (statement) or the import's status
    remembered: bool
    also_unlocked: int


class DiscardOut(BaseModel):
    kind: Literal["receipt", "statement", "statement_import"]
    id: uuid.UUID
