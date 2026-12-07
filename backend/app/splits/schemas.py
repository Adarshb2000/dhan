"""Split request/response schemas (NEXT_TASK.md §B7–§B11).

The amounts here are in the split's parent transaction currency (R3); the
summary endpoint converts to the user's default currency via each
transaction's stored exchange_rate.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SplitCreate(BaseModel):
    person_name: str = Field(min_length=1, max_length=100)
    amount: Decimal = Field(gt=0)
    type: Literal["owed_to_me", "i_owe"]
    component_id: uuid.UUID | None = None
    notes: str | None = Field(default=None, max_length=255)


class SplitOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    transaction_id: uuid.UUID
    component_id: uuid.UUID | None
    person_name: str
    amount: Decimal
    type: str
    is_settled: bool
    settled_date: date | None
    notes: str | None


class SplitListOut(SplitOut):
    """Flat list row — joined with its parent transaction (B10)."""

    transaction_description: str
    transaction_date: datetime
    currency: str


class SettleRequest(BaseModel):
    account_id: uuid.UUID
    settled_date: date | None = None  # defaults to today, UTC


class SettleOut(BaseModel):
    split: SplitOut
    transaction_id: uuid.UUID


class PersonSummaryOut(BaseModel):
    person_name: str
    owed_to_me: Decimal
    i_owe: Decimal
    net: Decimal
    split_count: int


class SplitSummaryOut(BaseModel):
    people: list[PersonSummaryOut]
    total_owed_to_me: Decimal
    total_i_owe: Decimal
    net: Decimal
