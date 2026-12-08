"""Secrets request/response schemas. No response ever carries a value."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class SecretCreate(BaseModel):
    kind: Literal["pan", "pdf_password"]
    label: str = Field(min_length=1, max_length=60)
    # No length constraints here: a pydantic error response echoes the offending input.
    # The service validates the value and its messages never contain it.
    value: str = Field(repr=False)


class SecretOut(BaseModel):
    id: uuid.UUID
    kind: str
    label: str
    hint: str
    created_at: datetime
    last_used_at: datetime | None


class SecretCreated(SecretOut):
    unlocked_documents: int = 0  # waiting locked documents this password opened


class SecretList(BaseModel):
    secrets_enabled: bool
    items: list[SecretOut]
