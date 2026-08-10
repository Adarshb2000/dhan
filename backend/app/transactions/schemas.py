"""Transaction request/response schemas.

Split fields are Phase 4 — absent here on purpose. No balance is ever
written or returned from this module (Invariant 1).
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.tags.schemas import TagOut


class ComponentCreate(BaseModel):
    category_id: uuid.UUID
    amount: Decimal
    description: str | None = Field(default=None, max_length=255)


class TransactionCreate(BaseModel):
    date: datetime
    description: str = Field(min_length=1, max_length=500)
    total_amount: Decimal = Field(gt=0)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    type: Literal["expense", "income", "transfer"]
    source_account_id: uuid.UUID | None = None
    destination_account_id: uuid.UUID | None = None
    notes: str | None = None
    components: list[ComponentCreate] = Field(default_factory=list)
    tag_ids: list[uuid.UUID] = Field(default_factory=list)


class TransactionUpdate(BaseModel):
    date: datetime | None = None
    description: str | None = Field(default=None, min_length=1, max_length=500)
    total_amount: Decimal | None = Field(default=None, gt=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    type: Literal["expense", "income", "transfer"] | None = None
    source_account_id: uuid.UUID | None = None
    destination_account_id: uuid.UUID | None = None
    notes: str | None = None
    components: list[ComponentCreate] | None = None
    tag_ids: list[uuid.UUID] | None = None


class TransactionTagIds(BaseModel):
    tag_ids: list[uuid.UUID] = Field(default_factory=list)


class ComponentOut(BaseModel):
    id: uuid.UUID
    category_id: uuid.UUID | None
    amount: Decimal
    description: str | None
    category_name: str | None
    category_path: str | None


class TransactionOut(BaseModel):
    id: uuid.UUID
    date: datetime
    description: str
    total_amount: Decimal
    currency: str
    type: str
    status: str
    source_account_id: uuid.UUID | None
    destination_account_id: uuid.UUID | None
    notes: str | None
    category_name: str | None
    source_account_name: str | None
    destination_account_name: str | None


class TransactionDetailOut(TransactionOut):
    components: list[ComponentOut]
    tags: list[TagOut]


class TransactionPage(BaseModel):
    items: list[TransactionOut]
    page: int
    per_page: int
    total: int
    total_pages: int


def tx_out(
    tx,
    *,
    category_name: str | None,
    source_account_name: str | None,
    destination_account_name: str | None,
) -> TransactionOut:
    """Assemble the flat list-view of a transaction."""
    return TransactionOut(
        id=tx.id,
        date=tx.date,
        description=tx.description,
        total_amount=tx.total_amount,
        currency=tx.currency,
        type=tx.type,
        status=tx.status,
        source_account_id=tx.source_account_id,
        destination_account_id=tx.destination_account_id,
        notes=tx.notes,
        category_name=category_name,
        source_account_name=source_account_name,
        destination_account_name=destination_account_name,
    )
