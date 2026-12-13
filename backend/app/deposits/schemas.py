"""Fixed deposit request/response schemas (Phase 19.2)."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class DepositOut(BaseModel):
    """A fixed deposit as the Accounts page shows it."""

    id: uuid.UUID
    account_id: uuid.UUID | None
    status: Literal["review", "awaiting_source", "open", "matured", "closed"]
    bank_name: str | None
    number_last4: str | None
    principal: Decimal | None
    start_date: date | None
    maturity_date: date | None
    maturity_amount: Decimal | None
    rate: Decimal | None
    period_text: str | None
    maturity_instruction: str | None
    renew: bool
    matures_in_days: int | None  # Indian days from today to the maturity date; None unless open
    source_account_id: uuid.UUID | None
    source_account_name: str | None
    funding_tx_id: uuid.UUID | None
    closure_pending: bool  # a credit that may be this deposit paying out waits in Review
    interest_payout: bool = False
    can_undo_renew: bool = False
    can_reopen: bool = False  # closed by hand and not paid out: it can be opened again
    funding_pending: bool = False  # linked to its bank debit, which still waits for approval (the balance is 0 until then)
    funding_review_key: str | None = None  # "<kind>:<id>" of the Review card holding that debit
    closure_review_key: str | None = None  # "fixed_deposit:<id>": the card asking whether a credit is this deposit paying out


class DepositFields(BaseModel):
    """What the advice said, editable in Review. Every value is checked again on confirm."""

    principal: Decimal | None = Field(default=None, gt=0)
    start_date: date | None = None
    maturity_date: date | None = None
    maturity_amount: Decimal | None = Field(default=None, gt=0)
    rate: Decimal | None = Field(default=None, gt=0)
    period_text: str | None = Field(default=None, max_length=60)
    number_last4: str | None = Field(default=None, min_length=4, max_length=4, pattern=r"^\d{4}$")
    bank_name: str | None = Field(default=None, max_length=100)
    maturity_instruction: str | None = Field(default=None, max_length=120)
    interest_payout: bool = False  # interest is paid out during the term: the maturity amount may equal the principal


class ConfirmIn(DepositFields):
    principal: Decimal = Field(gt=0)
    start_date: date
    maturity_date: date
    maturity_amount: Decimal = Field(gt=0)
    rate: Decimal = Field(gt=0)


class DepositCandidate(BaseModel):
    transaction_id: uuid.UUID
    description: str
    amount: Decimal
    currency: str
    date: datetime
    account_name: str | None
    status: str


class DepositSource(BaseModel):
    id: uuid.UUID
    name: str
    type: str


class DepositChoice(BaseModel):
    id: uuid.UUID
    name: str
    maturity_date: date | None
    maturity_amount: Decimal | None


class ReviewDeposit(BaseModel):
    """The Review card of a fixed deposit: check the amounts, say what paid for it, or say whether a credit closed it."""

    id: uuid.UUID
    state: Literal["check", "funding", "closure", "renewal"]
    reason: str | None
    fields: DepositFields
    account_name: str | None
    candidates: list[DepositCandidate]  # funding: existing debits that could be it
    sources: list[DepositSource]  # funding: accounts that could have paid it
    closure: DepositCandidate | None  # closure: the credit
    suggested_source_id: uuid.UUID | None = None  # funding: the account the mail named as the payer
    renewal_target: "DepositChoice | None" = None  # renewal: the open deposit this advice renews, when found
    renewal_choices: "list[DepositChoice]" = []  # renewal: the open deposits to choose from when none was found


class FundIn(BaseModel):
    transaction_id: uuid.UUID | None = None
    account_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one(self):
        if (self.transaction_id is None) == (self.account_id is None):
            raise ValueError("Give either the debit that paid for the deposit or the account it was paid from")
        return self


class FindDebitOut(BaseModel):
    funded: bool
    reason: str | None = None  # why no debit was taken, when funded is false
    deposit: DepositOut


class ApplyRenewalIn(BaseModel):
    target_id: uuid.UUID | None = None  # needed only when the advice did not name its deposit


class ClosureIn(BaseModel):
    accept: bool


class RenewIn(BaseModel):
    maturity_date: date
    maturity_amount: Decimal = Field(gt=0)
    rate: Decimal | None = Field(default=None, gt=0)


class RestoreOut(BaseModel):
    transaction_id: uuid.UUID
    status: str


ReviewDeposit.model_rebuild()
