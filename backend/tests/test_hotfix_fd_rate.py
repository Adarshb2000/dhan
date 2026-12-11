"""A deposit whose advice printed a 0% rate (or a zero amount) must never break the Review list."""

from decimal import Decimal

from app.ai.deposit_advice import parse_rate
from app.deposits.service import _fields
from app.models import FixedDeposit


def test_a_zero_rate_is_no_rate():
    assert parse_rate("0.00%") is None
    assert parse_rate("0") is None
    assert parse_rate("6.45 % p.a.") == Decimal("6.45")


def test_review_fields_show_a_zero_value_as_missing():
    fd = FixedDeposit(principal=Decimal("0"), maturity_amount=Decimal("100"), rate=Decimal("0.000"), interest_payout=False)
    fields = _fields(fd)
    assert fields.rate is None and fields.principal is None and fields.maturity_amount == Decimal("100")
