"""Shared parse result type and LLM-output validation.

LLM output is untrusted: every field is validated and anything bad is treated
as missing — validation never raises.
"""

import re
from dataclasses import dataclass, field
from datetime import date as Date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.ai.llm.base import LLMProvider

MAX_AMOUNT = Decimal("9999999999999.99")  # Numeric(15, 2)
REQUIRED_FIELDS = ("amount", "type", "last_four", "date")
LLM_MAX_CONFIDENCE = Decimal("0.95")  # a complete LLM parse is never auto-confirmed
PROMPT_BODY_LIMIT = 4000  # chars; keeps the prompt inside n_ctx=4096 tokens


@dataclass
class ParsedTxn:
    amount: Decimal | None = None
    type: str | None = None  # "debit" | "credit"
    last_four: str | None = None
    merchant: str | None = None
    date: Date | None = None
    currency: str | None = None
    balance_after: Decimal | None = None
    confidence: float = 0.0
    source: str = "llm"  # "regex" | "llm"
    has_receipt_attachment: bool = False
    attachments: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "amount": None if self.amount is None else str(self.amount),
            "type": self.type,
            "last_four": self.last_four,
            "merchant": self.merchant,
            "date": None if self.date is None else self.date.isoformat(),
            "currency": self.currency,
            "balance_after": None if self.balance_after is None else str(self.balance_after),
            "confidence": self.confidence,
            "source": self.source,
            "has_receipt_attachment": self.has_receipt_attachment,
            "attachments": self.attachments,
        }


def parse_amount(value: Any) -> Decimal | None:
    """Positive, finite, bounded Decimal or None. Floats go through str()."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.replace(",", "").strip()
        value = re.sub(r"^(?:rs\.?|inr|₹)\s*", "", value, flags=re.IGNORECASE)
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount <= 0 or amount > MAX_AMOUNT:
        return None
    return amount


MIN_DATE = Date(2000, 1, 1)


def parse_iso_date(value: Any) -> Date | None:
    """Date within 2000-01-01..today+1y, else None (implausible LLM dates are missing)."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    parsed: Date | None = None
    try:
        parsed = Date.fromisoformat(value[:10])
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value).date()
        except ValueError:
            return None
    today = Date.today()
    try:
        max_date = today.replace(year=today.year + 1)
    except ValueError:  # Feb 29
        max_date = today.replace(year=today.year + 1, day=28)
    if parsed < MIN_DATE or parsed > max_date:
        return None
    return parsed


def clean_last_four(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    digits = re.sub(r"\D", "", str(value))
    return digits[-4:] if len(digits) >= 4 else None


def clean_type(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    if v in ("debit", "debited", "expense", "dr"):
        return "debit"
    if v in ("credit", "credited", "income", "cr"):
        return "credit"
    return None


def clean_currency(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z]{3}", value.strip()):
        return value.strip().upper()
    return None


def clean_text(value: Any, limit: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.replace("\x00", "").split())
    return text[:limit] or None


def llm_confidence(parsed: ParsedTxn) -> float:
    """Fraction of required fields present, scaled so a full parse is 0.95."""
    present = sum(1 for name in REQUIRED_FIELDS if getattr(parsed, name) is not None)
    score = Decimal(present) / Decimal(len(REQUIRED_FIELDS)) * LLM_MAX_CONFIDENCE
    return float(score.quantize(Decimal("0.01")))


LLM_FIELDS_PROMPT = (
    "Extract the transaction as JSON with exactly these keys: "
    '"amount" (number, no currency symbol), "type" ("debit" or "credit"), '
    '"last_four_digits" (last 4 digits of the account/card, string), '
    '"merchant" (string), "date" (YYYY-MM-DD), "currency" (ISO 4217 code, e.g. "INR"), '
    '"balance_after" (number). Use null for anything not present. Do not invent values.'
)


async def extract_with_llm(llm: LLMProvider, prompt: str, system: str) -> ParsedTxn:
    """Call the provider and validate its answer into a ParsedTxn (source='llm').

    Provider failures (LLMError etc.) propagate — the task is marked failed.
    A reply that parses as JSON but holds bad values just yields missing fields.
    """
    raw = await llm.generate_json(prompt, system=system)
    if not isinstance(raw, dict):
        raw = {}
    parsed = ParsedTxn(
        amount=parse_amount(raw.get("amount")),
        type=clean_type(raw.get("type")),
        last_four=clean_last_four(raw.get("last_four_digits", raw.get("last_four"))),
        merchant=clean_text(raw.get("merchant")),
        date=parse_iso_date(raw.get("date")),
        currency=clean_currency(raw.get("currency")),
        balance_after=parse_amount(raw.get("balance_after")),
        source="llm",
    )
    parsed.confidence = llm_confidence(parsed)
    return parsed
