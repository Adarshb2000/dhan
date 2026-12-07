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
    source: str = "llm"  # "regex" | "llm" | "rule" (deterministic pre-check)
    is_transaction: bool | None = None  # LLM verdict; None = unknown (treated as a transaction)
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
            "is_transaction": self.is_transaction,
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


def _in_window(parsed: Date) -> bool:
    today = Date.today()
    try:
        max_date = today.replace(year=today.year + 1)
    except ValueError:  # Feb 29
        max_date = today.replace(year=today.year + 1, day=28)
    return MIN_DATE <= parsed <= max_date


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
    return parsed if _in_window(parsed) else None


# Date-looking tokens in free text (dd-mm-yy, dd/mm/yyyy, dd-Mon-yy, Mon dd, yyyy, yyyy-mm-dd ...).
_DATE_TOKEN = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}"
    r"|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}"
    r"|\d{1,2}-?[A-Za-z]{3}-?\d{2,4}"
    r"|\d{1,2} [A-Za-z]{3,9},? \d{2,4}"
    r"|[A-Za-z]{3,9}\.? \d{1,2},? \d{4})\b"
)


_NOT_TXN_DATE = re.compile(r"\b(?:due|till|valid|expir|statement|period|before)", re.IGNORECASE)


def parse_llm_date(value: Any, raw_text: str | None = None) -> Date | None:
    """The LLM's date, tolerant of Indian formats. Order: ISO, then the SMS date
    formats on the LLM string, then the first plausible date found in the raw message.
    The same plausibility window applies at every step."""
    from app.ai.sms_parser import parse_sms_date  # noqa: PLC0415 — sms_parser imports this module

    parsed = parse_iso_date(value)
    if parsed is not None:
        return parsed
    if isinstance(value, str):
        candidate = parse_sms_date(" ".join(value.split()))
        if candidate is not None and _in_window(candidate):
            return candidate
    text = raw_text or ""
    for match in _DATE_TOKEN.finditer(text):
        # A due / validity / statement date is not the transaction date.
        if _NOT_TXN_DATE.search(text[max(0, match.start() - 15) : match.start()]):
            continue
        candidate = parse_sms_date(match.group(0))
        if candidate is not None and _in_window(candidate):
            return candidate
    return None  # the caller falls back to the message's received_at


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
    '"merchant" (the counterparty: the shop, payee or payer; never the bank or card issuer '
    'sending the alert), "date" (YYYY-MM-DD), "currency" (ISO 4217 code, e.g. "INR"), '
    '"balance_after" (number), "is_transaction" (boolean: true only if this message reports money '
    "that already moved; promotions, offers, OTPs, statements-ready notices and loan offers are false). "
    "Use null for anything not present. Do not invent values."
)


_BANK_NAME = re.compile(
    r"\b(?:hdfc|icici|sbi|state bank|axis|kotak|yes bank|idfc|indusind|bank of baroda|pnb|canara|"
    r"union bank|au small finance|rbl|federal bank)\b",
    re.IGNORECASE,
)
# Linear on purpose: no nested quantifiers, bounded captures, horizontal whitespace only.
_MERCHANT_PATTERNS = (
    re.compile(r"\bto[ \t]+VPA[ \t]+(\S+)(?:[ \t]+([A-Z][A-Z0-9 ]{1,30}))?"),
    re.compile(r"Info:[ \t]*([^.\n]+)"),
    re.compile(r"\bat[ \t]+([A-Z0-9][A-Za-z0-9 &'.-]{2,40}?)(?:[ \t]+on\b|\.|$)", re.MULTILINE),
    re.compile(r"\bto[ \t]+([A-Z][A-Za-z .]{2,40}?)(?:\.|[ \t]+on\b|[ \t]+Avl)"),
)


def extract_merchant(text: str | None) -> str | None:
    """Deterministic counterparty from a bank message, or None."""
    text = text or ""
    for index, pattern in enumerate(_MERCHANT_PATTERNS):
        match = pattern.search(text)
        if match is None:
            continue
        value = (match.group(2) if index == 0 and match.group(2) else match.group(1)) or ""
        cleaned = clean_text(value.strip(" .,;:()"))
        if cleaned:
            return cleaned
    return None


def resolve_merchant(llm_merchant: str | None, raw_text: str | None, subject: str | None) -> str | None:
    """The LLM's merchant unless it is missing, a bank / issuer name, or just the email
    subject; then the deterministic extraction (possibly None)."""
    bad = (
        llm_merchant is None
        or _BANK_NAME.search(llm_merchant) is not None
        or (subject is not None and llm_merchant.strip().casefold() == subject.strip().casefold())
    )
    return extract_merchant(raw_text) if bad else llm_merchant


async def extract_with_llm(
    llm: LLMProvider, prompt: str, system: str, raw_text: str | None = None, subject: str | None = None
) -> ParsedTxn:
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
        merchant=resolve_merchant(clean_text(raw.get("merchant")), raw_text, subject),
        date=parse_llm_date(raw.get("date"), raw_text),
        currency=clean_currency(raw.get("currency")),
        balance_after=parse_amount(raw.get("balance_after")),
        source="llm",
        is_transaction=raw["is_transaction"] if isinstance(raw.get("is_transaction"), bool) else None,
    )
    parsed.confidence = llm_confidence(parsed)
    return parsed
