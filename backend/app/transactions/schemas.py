"""Transaction request/response schemas.

Split fields are Phase 4 — absent here on purpose. No balance is ever
written or returned from this module (Invariant 1).
"""

import uuid
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.accounts import cash
from app.splits.schemas import SplitOut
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
    exchange_rate: Decimal | None = Field(
        default=None,
        gt=0,
        description="Explicit rate to the user's default currency (§16). "
        "Defaults to 1.0 for the default currency, else resolved from the rate table.",
    )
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
    exchange_rate: Decimal | None = Field(default=None, gt=0)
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
    net_amount: Decimal
    description: str | None
    category_name: str | None
    category_path: str | None
    category_icon: str | None = None


class TransactionOut(BaseModel):
    id: uuid.UUID
    date: datetime
    description: str
    total_amount: Decimal
    currency: str
    exchange_rate: Decimal
    amount_in_default: Decimal
    type: str
    status: str
    source_account_id: uuid.UUID | None
    destination_account_id: uuid.UUID | None
    notes: str | None
    category_name: str | None
    category_icon: str | None = None
    source_account_name: str | None
    destination_account_name: str | None
    time_precision: str = "day"  # 'second' | 'minute' | 'day': how exact the time in ``date`` is
    time_source: str | None = None
    category_source: str | None = None  # who chose the categories: history | rule | llm | llm_abstain | fallback | receipt | manual
    system_note: str | None = None  # set on a line paisa keeps up to date itself (Cash spent, not itemised)
    title: str = ""  # what to show as the heading: see ``display_title``


class TransactionDetailOut(TransactionOut):
    components: list[ComponentOut]
    tags: list[TagOut]
    gross_amount: Decimal
    net_amount: Decimal
    splits: list[SplitOut]


class TransactionPage(BaseModel):
    items: list[TransactionOut]
    page: int
    per_page: int
    total: int
    total_pages: int


def display_title(tx, source_name: str | None, destination_name: str | None, viewing_account_id=None) -> str:
    """The heading to show for a transaction.

    A transfer paisa made from a message (a card bill payment, a wallet top-up, cash from an ATM) carries the
    bank's own words as its description ("CRED Club"), which statement matching still reads, so the description
    is left alone and the heading names the account the money went to instead. On an account's own page the
    heading names the other side. A transfer the user made by hand (or a split settlement) keeps its description.
    """
    if tx.type != "transfer" or tx.ai_source == "manual":
        return tx.description
    if viewing_account_id is not None and tx.destination_account_id == viewing_account_id:
        return source_name or tx.description
    return destination_name or tx.description


def tx_out(
    tx,
    *,
    category_name: str | None,
    source_account_name: str | None,
    destination_account_name: str | None,
    category_icon: str | None = None,
) -> TransactionOut:
    """Assemble the flat list-view of a transaction.

    amount_in_default is response-layer conversion (§16): the stored
    exchange_rate applies to the total, converted in the response schema —
    never written, never rounded mid-flight.
    """
    return TransactionOut(
        id=tx.id,
        date=tx.date,
        description=tx.description,
        total_amount=tx.total_amount,
        currency=tx.currency,
        exchange_rate=tx.exchange_rate,
        amount_in_default=(tx.total_amount * tx.exchange_rate).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        ),
        type=tx.type,
        status=tx.status,
        source_account_id=tx.source_account_id,
        destination_account_id=tx.destination_account_id,
        notes=tx.notes,
        category_name=category_name,
        category_icon=category_icon,
        source_account_name=source_account_name,
        destination_account_name=destination_account_name,
        time_precision=tx.time_precision,
        time_source=tx.time_source,
        category_source=tx.category_source,
        system_note=cash.SYSTEM_NOTE if cash.is_rollup(tx) else None,
        title=display_title(tx, source_account_name, destination_account_name),
    )
