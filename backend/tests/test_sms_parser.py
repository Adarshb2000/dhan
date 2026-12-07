"""SMS parser: regex layer per bank, LLM fallback, garbage-LLM tolerance."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.ai.llm.mock_provider import MockProvider
from app.ai.sms_parser import parse_sms

NOW = datetime(2025, 12, 5, 12, 0, tzinfo=timezone.utc)

# (sender, body, amount, type, last4, merchant, date)
REGEX_CASES = [
    ("HDFCBK", "Rs.1,234.56 debited from a/c **1234 on 05-12-25 to VPA swiggy@icici (UPI Ref No 123456789)",
     "1234.56", "debit", "1234", "VPA swiggy@icici", "2025-12-05"),
    ("HDFCBK", "Spent Rs.500.00 On HDFC Bank Card 4321 At AMAZON On 2025-12-05:10:30:00",
     "500.00", "debit", "4321", "AMAZON", "2025-12-05"),
    ("HDFCBK", "Update! INR 1,00,000.00 deposited in HDFC Bank A/c XX1234 on 05-DEC-25 for NEFT Cr-ACME LTD",
     "100000.00", "credit", "1234", "NEFT Cr-ACME LTD", "2025-12-05"),
    ("SBIINB", "Dear UPI user A/C X1234 debited by 250.00 on date 05Dec25 trf to SWIGGY Refno 123456789",
     "250.00", "debit", "1234", "SWIGGY", "2025-12-05"),
    ("SBIINB", "Dear UPI user A/C X1234 credited by Rs 1,500.00 on date 05Dec25 trf from RAHUL Refno 987654321",
     "1500.00", "credit", "1234", "RAHUL", "2025-12-05"),
    ("ICICIB", "ICICI Bank Acct XX1234 debited for Rs 12,34,567.89 on 05-Dec-25; AMAZON PAY credited. UPI:123456789",
     "1234567.89", "debit", "1234", "AMAZON PAY", "2025-12-05"),
    ("ICICIB", "ICICI Bank Account XX1234 credited with INR 5,000.00 on 05-Dec-25. Info: NEFT-ACME LTD.",
     "5000.00", "credit", "1234", "NEFT-ACME LTD", "2025-12-05"),
    ("AXISBK", "INR 1,234.00 debited from A/c no. XX1234 on 05-12-25 12:30:45 at AMAZON. Avl Bal INR 10,000.50 - Axis Bank",
     "1234.00", "debit", "1234", "AMAZON", "2025-12-05"),
    ("AXISBK", "INR 5,000.00 credited to A/c no. XX1234 on 05-12-25 12:30:45 by RAHUL. Avl Bal INR 15,000.50 - Axis Bank",
     "5000.00", "credit", "1234", "RAHUL", "2025-12-05"),
    ("KOTAKB", "Sent Rs.1,234.00 from Kotak Bank AC X1234 to merchant@upi on 05-12-25.UPI Ref 123456",
     "1234.00", "debit", "1234", "merchant@upi", "2025-12-05"),
    ("KOTAKB", "Received Rs.5,000.00 in your Kotak Bank AC X1234 from rahul@upi on 05-12-25.UPI Ref 123456",
     "5000.00", "credit", "1234", "rahul@upi", "2025-12-05"),
    ("AXISBK", "Spent INR 500 Axis Bank Card no. XX1234 05-12-25 12:30:45 at SWIGGY. Avl Lmt INR 90,000",
     "500", "debit", "1234", "SWIGGY", "2025-12-05"),
]


@pytest.mark.parametrize("sender,body,amount,tx_type,last4,merchant,date", REGEX_CASES)
async def test_regex_hit(sender, body, amount, tx_type, last4, merchant, date):
    llm = MockProvider()
    parsed = await parse_sms(sender, body, NOW, llm)
    assert parsed.source == "regex"
    assert parsed.confidence == 0.99
    assert parsed.amount == Decimal(amount)
    assert isinstance(parsed.amount, Decimal)
    assert parsed.type == tx_type
    assert parsed.last_four == last4
    assert parsed.merchant == merchant
    assert parsed.date.isoformat() == date
    assert parsed.currency == "INR"
    assert llm.calls == []  # the LLM is never consulted on a regex hit


async def test_balance_captured():
    body = "INR 1,234.00 debited from A/c no. XX1234 on 05-12-25 12:30:45 at AMAZON. Avl Bal INR 10,000.50 - Axis Bank"
    parsed = await parse_sms("AXISBK", body, NOW, MockProvider())
    assert parsed.balance_after == Decimal("10000.50")


@pytest.mark.parametrize("prefix", ["Rs.", "Rs ", "INR ", "₹", "Rs"])
async def test_currency_prefixes(prefix):
    body = f"{prefix}1,23,456.78 debited from a/c **1234 on 05-12-25 to VPA shop@upi"
    parsed = await parse_sms("HDFCBK", body, NOW, MockProvider())
    assert parsed.source == "regex"
    assert parsed.amount == Decimal("123456.78")


async def test_unknown_format_falls_back_to_llm():
    llm = MockProvider()
    parsed = await parse_sms("XYZBNK", "Your card was used for a purchase of 250 at some shop", NOW, llm)
    assert parsed.source == "llm"
    assert len(llm.calls) == 1
    assert parsed.confidence <= 0.95
    assert parsed.confidence == 0.95  # all four required fields present
    assert parsed.amount == Decimal("250.00")
    assert parsed.type == "debit"
    assert parsed.last_four == "1234"


async def test_llm_partial_response_scales_confidence():
    llm = MockProvider({"": {"amount": 100, "type": "debit"}})
    parsed = await parse_sms("X", "unparseable message", NOW, llm)
    assert parsed.confidence == 0.48  # 2/4 * 0.95, rounded
    assert parsed.last_four is None and parsed.date is None


@pytest.mark.parametrize(
    "garbage",
    [
        {"amount": "abc", "type": "maybe", "last_four_digits": "xx", "date": "not-a-date", "currency": "rupees"},
        {"amount": float("nan"), "type": 5, "last_four_digits": {"a": 1}, "date": 20251205},
        {"amount": -5, "type": "debit"},
        {"amount": "1e999999", "type": "credit"},
        {"amount": True},
        ["not", "a", "dict"],
        "plain string",
        {},
    ],
)
async def test_garbage_llm_output_yields_missing_fields_not_exceptions(garbage):
    llm = MockProvider({"": garbage})
    parsed = await parse_sms("X", "unparseable message", NOW, llm)
    assert parsed.source == "llm"
    assert parsed.amount is None
    assert parsed.confidence <= 0.95


async def test_llm_amount_float_goes_through_str():
    llm = MockProvider({"": {"amount": 0.1, "type": "debit", "last_four_digits": "1234", "date": "2025-12-05"}})
    parsed = await parse_sms("X", "unparseable", NOW, llm)
    assert parsed.amount == Decimal("0.1")


async def test_email_parser_strips_html_and_flags_attachments():
    from app.ai.email_parser import parse_email, strip_html

    html = "<html><head><style>p{}</style></head><body><p>Paid <b>INR 250</b></p><script>x()</script></body></html>"
    assert strip_html(html) == "Paid INR 250"
    llm = MockProvider()
    parsed = await parse_email("S", html, [{"filename": "bill.PDF"}], llm)
    assert "Paid INR 250" in llm.calls[0]["prompt"] and "<b>" not in llm.calls[0]["prompt"]
    assert parsed.has_receipt_attachment is True and parsed.confidence <= 0.95
    assert (await parse_email("S", "plain", [{"filename": "a.txt"}], llm)).has_receipt_attachment is False
