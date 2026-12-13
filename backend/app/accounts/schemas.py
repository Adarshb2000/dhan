"""Account request/response schemas.

Balance is always COMPUTED on read (Invariant 1) — it appears only in
response schemas, never in a column.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.deposits.schemas import DepositOut
from app.icons import Icon

# Types a user may create. "splits" is system-only (created by the
# registration seeder) and rejected at the schema boundary (422).
USER_ACCOUNT_TYPES = frozenset({"bank", "credit_card", "wallet", "cash", "brokerage", "deposit"})


def _check_other_last_fours(value: list[str] | None) -> list[str] | None:
    if value is None:
        return value
    if len(value) > 8:
        raise ValueError("at most 8 other card numbers")
    for number in value:
        if len(number) != 4 or not (number.isascii() and number.isdigit()):
            raise ValueError("each other card number is exactly 4 digits")
    if len(set(value)) != len(value):
        raise ValueError("other card numbers must not repeat")
    return value


def _check_client_id(value: str | None) -> str | None:
    """Alphanumeric, 4 to 16 characters, stored upper case; blank clears it."""
    if value is None:
        return None
    value = value.strip().upper()
    if not value:
        return None
    if not (4 <= len(value) <= 16 and value.isascii() and value.isalnum() and any(ch.isdigit() for ch in value)):
        raise ValueError("client ID is 4 to 16 letters or digits, with at least one digit")
    return value


def _reject_system_type(value: str | None) -> str | None:
    if value is not None and value not in USER_ACCOUNT_TYPES:
        raise ValueError("type must be one of: bank, credit_card, wallet, cash, brokerage, deposit")
    return value


class AccountCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    type: str
    currency: str = Field(default="INR", min_length=3, max_length=3)
    last_four_digits: str | None = Field(default=None, min_length=4, max_length=4)
    other_last_fours: list[str] = Field(default_factory=list)
    client_id: str | None = None
    bank_name: str | None = Field(default=None, max_length=100)
    opening_balance: Decimal = Field(default=Decimal("0.00"))
    cash_kept: Decimal = Field(default=Decimal("0.00"), ge=0, max_digits=15, decimal_places=2)
    icon: Icon = None  # one emoji, or empty

    _type_not_system = field_validator("type")(_reject_system_type)
    _others_ok = field_validator("other_last_fours")(_check_other_last_fours)
    _client_ok = field_validator("client_id")(_check_client_id)


class AccountUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    type: str | None = None
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    last_four_digits: str | None = Field(default=None, min_length=4, max_length=4)
    other_last_fours: list[str] | None = None
    client_id: str | None = None
    bank_name: str | None = Field(default=None, max_length=100)
    opening_balance: Decimal | None = None
    cash_kept: Decimal | None = Field(default=None, ge=0, max_digits=15, decimal_places=2)
    icon: Icon = None  # one emoji, or empty

    _type_not_system = field_validator("type")(_reject_system_type)
    _others_ok = field_validator("other_last_fours")(_check_other_last_fours)
    _client_ok = field_validator("client_id")(_check_client_id)


class AccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    type: str
    currency: str
    last_four_digits: str | None
    other_last_fours: list[str] = []
    client_id: str | None = None
    bank_name: str | None
    opening_balance: Decimal
    cash_kept: Decimal = Decimal("0.00")
    icon: str | None
    is_active: bool
    balance: Decimal
    balance_in_default: Decimal | None  # None when no FX rate is available
    holdings_value: Decimal | None = None  # brokerage accounts only; balance stays the cash
    deposit: DepositOut | None = None  # deposit accounts made from an FD advice: terms, maturity, "matures in N days"


class TransactionSummary(BaseModel):
    """Lightweight transaction view for account detail — no components/tags."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    date: datetime
    description: str
    total_amount: Decimal
    currency: str
    type: str
    source_account_id: uuid.UUID | None
    destination_account_id: uuid.UUID | None
    status: str
    notes: str | None
    title: str = ""  # the heading to show: transactions.schemas.display_title, from this account's side


class AccountDetailOut(AccountOut):
    recent_transactions: list[TransactionSummary]
