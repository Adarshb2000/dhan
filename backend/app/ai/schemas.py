"""AI ingestion request/response schemas."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.config import settings

# Longest legal base64 (plus MIME line-break allowance) for the attachment limit,
# so an absurd string is rejected at validation, before any decoding.
_MAX_B64 = 4 * -(-settings.max_attachment_bytes // 3) + 4 + settings.max_attachment_bytes // 28


class SmsIn(BaseModel):
    sender: str = Field(min_length=1, max_length=100)
    body: str = Field(min_length=1, max_length=5000)
    received_at: datetime


class AttachmentIn(BaseModel):
    filename: str = Field(max_length=500)
    content_base64: str = Field(max_length=_MAX_B64)


class EmailIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from", min_length=1, max_length=500)
    subject: str = Field(default="", max_length=1000)
    body: str = Field(default="", max_length=500_000)
    attachments: list[AttachmentIn] = Field(default_factory=list, max_length=20)


class AITaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    type: Literal["sms", "email", "receipt", "statement_page"]
    status: Literal["queued", "processing", "completed", "failed"]
    parsed_result: dict | None
    confidence: Decimal | None
    linked_transaction_id: uuid.UUID | None
    matched_transaction_id: uuid.UUID | None
    error_message: str | None
    created_at: datetime
    processed_at: datetime | None


class AITaskItem(AITaskOut):
    """AITaskOut plus what the Processing page shows."""

    summary: str
    outcome: Literal["transaction", "duplicate", "review", "merged", "receipts", "needs_password", "dismissed", "failed", "statement", "deposit", "info", "none"] | None
    transaction_id: uuid.UUID | None
    stage: Literal["ocr", "text"] | None = None  # a queued receipt: waiting to be read / read, waiting for the text model
    reason: str | None = None  # plain-words cause of a failure or of where a finished message ended up
    details: dict | None = None  # parsed fields only; never a body, sealed mail content or OCR text
    actions: list[Literal["to_review", "reprocess", "add_account", "undo_duplicate", "undo_transfer", "restore_expense", "not_statement"]] = Field(default_factory=list)
    add_account_last_four: str | None = None


class AIStatusOut(BaseModel):
    queued: int
    processing: int
    oldest_queued_age_seconds: int | None
    models: dict[str, Literal["ready", "idle", "down"]]
    models_healthy: bool
