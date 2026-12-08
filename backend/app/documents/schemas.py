"""Locked-document schemas. Never a path, never a password in a response."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class LockedItem(BaseModel):
    kind: Literal["receipt", "statement"]
    id: uuid.UUID  # the receipt's task id, or the statement import id
    title: str
    source: Literal["upload", "mail"]
    sender_domain: str | None = None
    received_at: datetime


class UnlockIn(BaseModel):
    # No length limits: a validation error would echo the input.
    password: str = Field(repr=False)
    remember: bool = False


class UnlockOut(BaseModel):
    kind: Literal["receipt", "statement"]
    id: uuid.UUID
    status: str  # "queued" (receipt, now processing) or "pending_review" (statement)
    remembered: bool
    also_unlocked: int


class DiscardOut(BaseModel):
    kind: Literal["receipt", "statement"]
    id: uuid.UUID
