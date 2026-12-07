"""Currency endpoint response schemas."""

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class RatesOut(BaseModel):
    base: str
    date: date
    rates: dict[str, Decimal]
    stale: bool


class ConvertOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    amount: Decimal
    from_currency: str = Field(alias="from")
    to: str
    rate: Decimal
    converted: Decimal
