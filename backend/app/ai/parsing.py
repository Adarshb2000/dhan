"""Shared parse result type and LLM-output validation.

LLM output is untrusted: every field is validated and anything bad is treated
as missing — validation never raises.
"""

import re
from dataclasses import dataclass, field
from datetime import date as Date, datetime, time as Time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from app.ai.llm.base import LLMProvider
from app.timeutil import IST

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
    time: Time | None = None  # the time of day the message text carries next to its date (IST), if any
    time_precision: str | None = None  # "second" | "minute" when ``time`` is set
    rrn: str | None = None  # 12-digit UPI reference read from the bank text by regex, never from a model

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
            "read_by": "model" if self.source == "llm" else None,  # a model's reading is capped; a rule's is not
            "is_transaction": self.is_transaction,
            "has_receipt_attachment": self.has_receipt_attachment,
            "attachments": self.attachments,
            "time": None if self.time is None else self.time.isoformat(),
            "time_precision": self.time_precision,
            "rrn": self.rrn,
        }



# A clock time right after a date: "2025-12-05:10:30:00", "05-12-25 12:30:45", "05Dec25 14:02", "08-12-2026, 2:15 PM".
# Only this adjacency counts: no other wording is guessed to be a time.
_TIME_AFTER_DATE = re.compile(
    r"(?:[:\s,]|\s+at\s+)?(?P<h>\d{1,2}):(?P<m>\d{2})(?::(?P<s>\d{2}))?(?!\d)(?:\s*(?P<ap>[ap]m)\b)?", re.IGNORECASE
)


def time_after(text: str, pos: int) -> tuple[Time, str] | None:
    """(time, precision) of a clock time starting right at ``pos`` in ``text``, else None."""
    match = _TIME_AFTER_DATE.match(text, pos)
    if match is None:
        return None
    hour, minute = int(match["h"]), int(match["m"])
    second = int(match["s"]) if match["s"] is not None else None
    ap = (match["ap"] or "").lower()
    if ap and hour > 12:
        pass  # "17:02:16 PM": a 24-hour clock with a stray marker (Amazon Pay); the hour already says which half of the day
    elif ap:
        if hour < 1:
            return None
        hour = hour % 12 + (12 if ap == "pm" else 0)
    if hour > 23 or minute > 59 or (second is not None and second > 59):
        return None
    return Time(hour, minute, second or 0), ("second" if second is not None else "minute")


# The 12 digits must end the token: "919876543210@paytm" is a VPA, not a reference.
_RRN_LABELLED = re.compile(
    r"(?P<label>UPI[\s/:-]*(?:Ref(?:erence)?\.?[\s]*(?:No\.?|Number|ID)?|RRN)|\bRRN|\bRef(?:erence)?\.?\s*(?:No\.?|Number)?|Refno\.?"
    r"|\bUPI\s*:|UPI/(?:P2[MAP]|MOB|[A-Z0-9]{3,6})/)\s*[:#.-]?\s*(?P<rrn>\d{12})(?![\d@A-Za-z])",
    re.IGNORECASE,
)
# An Indian mobile number with the country code (a VPA or a person-to-account payee slot), not a reference.
_MOBILE = re.compile(r"91[6-9]\d{9}")


def is_mobile_slot(label: str, number: str, following: str) -> bool:
    """A mobile-shaped number counts as a phone, never a reference, only in the P2A (person to account) payee slot
    (a number followed by an @ never matches the pattern at all). Real references may start with 91, so the prefix alone decides nothing."""
    return bool(_MOBILE.fullmatch(number)) and "P2A" in label.upper()


def extract_rrn(text: str | None) -> str | None:
    """The 12-digit UPI reference after a label bank texts use ("UPI Ref No", "Refno", "UPI:", "RRN",
    "UPI/P2M/<rrn>/"). By regex only; None when the text has none."""
    if not text:
        return None
    flat = " ".join(text.split())
    for match in _RRN_LABELLED.finditer(flat):
        if not is_mobile_slot(match["label"], match["rrn"], flat[match.end():]):
            return match["rrn"]
    return None


def body_time(text: str | None, day: Date | None) -> tuple[Time, str] | None:
    """The time written right after the transaction's own date in ``text`` (the first date token that equals ``day``)."""
    if not text or day is None:
        return None
    from app.ai.sms_parser import parse_sms_date  # noqa: PLC0415 - sms_parser imports this module

    flat = " ".join(text.split())
    for match in _DATE_TOKEN.finditer(flat):
        if parse_sms_date(match.group(0)) != day:
            continue
        found = time_after(flat, match.end())
        if found is not None:
            return found
    return None


def day_stamp(day: Date) -> datetime:
    """A day-only date as a moment: noon in India, as an aware UTC datetime. Noon (06:30 UTC) falls on the same
    calendar day in IST and in UTC, so code that groups by either one agrees."""
    return datetime(day.year, day.month, day.day, 12, tzinfo=IST).astimezone(timezone.utc)


def ist_moment(day: Date, at: Time) -> datetime:
    """A wall-clock date and time written in a bank text (India) as an aware UTC datetime."""
    return datetime.combine(day, at, tzinfo=IST).astimezone(timezone.utc)


def resolve_when(
    day: Date | None, body: tuple[Time, str] | None, received_at: datetime, received_source: str, body_source: str
) -> tuple[datetime, str, str]:
    """(moment, precision, source) of a bank message. The body's date and time win. With a date but no time, the
    arrival time is used when it falls on that Indian day (minute precision); otherwise the date alone, at noon.
    With no date at all the arrival time stands."""
    received = received_at.astimezone(timezone.utc).replace(second=0, microsecond=0)
    if day is None:
        return received, "minute", received_source
    if body is not None:
        return ist_moment(day, body[0]), body[1], body_source
    if received.astimezone(IST).date() == day:
        return received, "minute", received_source
    return day_stamp(day), "day", body_source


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


# Words a card or account number stands beside, and words that make a number after them something else ("card payment, order
# no 1234"). Glued forms count too ("A/cXX1234", "AC1234").
_NUMBER_WORD = re.compile(
    r"(?<![A-Za-z0-9])(?:last\s(?:4|four)\sdigits|(?:credit|debit)\s*cards?|[a-z]{0,10}cards?|visa|rupay|amex|maestro|diners|a\s?/\s?c|acct?|ac|accounts?|ending|ends)"
    r"(?:(?=ending|no\b)|(?![A-WYZa-wyz]))",
    re.IGNORECASE,
)
# "HDFC Bank 1234", "FASTag Wallet - 1234": the number right beside the word, nothing between.
_BANK_BEFORE = re.compile(r"\b(?:bank|wallet)[ \t]{0,2}[:#-]?[ \t]{0,2}$", re.IGNORECASE)
# Words of a bank's own alert. Beside them a number on its own is kept whatever stands next to it: a real alert must never
# lose its card and wait quietly with the order mails.
_BANK_ALERT = re.compile(
    r"\b(?:debited|withdrawn|(?:card|account|a/c)\s(?:has\sbeen|was|is)\s(?:used|charged)|(?:avl|avail|available)\.?\s(?:bal|lmt|limit|credit|balance))\b",
    re.IGNORECASE,
)
_NOT_ALONE = re.compile(
    r"(?:[A-Za-z0-9@#/+.-]|\brs\.?\s?|\binr\s?|[\u20b9$]\s?|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]{0,6}\.?,?\s?(?:\d{1,2},?\s?)?)$", re.IGNORECASE
)
_OTHER_NUMBER = re.compile(
    r"\b(?:order|invoice|bill|trip|ride|booking|receipt|ref|reference|refno|txn|transaction|id|phone|mobile|mob|tel|call|helpline|otp|pin"
    r"|gst|gstin|pan|aadhaar|rs|inr|amount|total|paid|on|for|at|to|by|via|vpa|upi|utr|rrn|dated?|expir\w*|valid)\b|[\u20b9$]",
    re.IGNORECASE,
)
_MASK_BEFORE = re.compile(r"(?:[xX*\u2022\u25cf\u2026]|#{2,}|\.{2,})\d{0,4}$|(?:[xX*\u2022\u25cf\u2026#]|\.){2,}[ \t-]+$")
_NUMBER_RUN = re.compile(r"(?:[\d*\u2022\u25cf\u2026# \t\u00a0-]|\.{2,}|(?<![A-WYZa-wyz])[xX])*$")
_NOT_A_CARD_MASK = re.compile(r"\b(?:phone|mobile|mob|tel|contact|whatsapp|aadhaar|pan|otp|order|invoice|trip|booking)\b[^\n]{0,15}$", re.IGNORECASE)
_NUMBER_OF = re.compile(r"[ \t]{1,2}(?:(?:credit|debit)[ \t]{1,2})?(?:card|a/c|account)\b", re.IGNORECASE)
NUMBER_TEXT = 20_000


def number_printed(text: str | None, last_four: str) -> bool:
    """Does the text print these digits as a card or account number: behind a mask ("XX1234", "**** 1234") or beside words such
    as card, a/c, account or ending? A model asked for the last four digits of a card returns four digits of an order or
    invoice number when the mail names no card. In doubt the number stays: the read then waits for an account, as before."""
    text = (text or "")[:NUMBER_TEXT]
    alert = _BANK_ALERT.search(text) is not None
    for match in re.finditer(rf"{re.escape(last_four)}(?![\d@])", text):
        before = text[max(0, match.start() - 60) : match.start()]
        lead = before[: _NUMBER_RUN.search(before).start()]
        if re.match(r"[.,/-]\d", text[match.end() : match.end() + 2]):  # an amount or a date, unless it is masked ("XX1234,2 Dec")
            if re.search(r"[xX*\u2022\u25cf]{2}$", before) and not _NOT_A_CARD_MASK.search(lead):
                return True
            continue
        if _MASK_BEFORE.search(before) and not _NOT_A_CARD_MASK.search(lead) and not re.search(r"[A-WYZa-wyz][xX]$", before):
            return True
        if _NUMBER_OF.match(text, match.end()) and not re.search(r"(?:\d|\brs\.?\s?|\binr\s?|[\u20b9$]\s?)$", before, re.IGNORECASE) and not _NOT_A_CARD_MASK.search(lead):
            return True  # "spent on your 1234 card"
        if _BANK_BEFORE.search(before):
            return True
        if alert and not _NOT_ALONE.search(before) and not text[match.end() : match.end() + 1].isalpha() and not _NOT_A_CARD_MASK.search(lead):
            return True
        for word in _NUMBER_WORD.finditer(lead):
            gap = lead[word.end() :]
            if len(gap) > 30 or re.search(r"\d", gap) or _OTHER_NUMBER.search(gap):
                continue
            # A table row split over lines: the word alone on its line, the four digits alone on theirs ("Card\n1234").
            label = re.sub(r"\b(?:your|credit|debit)\b", "", lead[: word.start()].rsplit("\n", 1)[-1], flags=re.IGNORECASE)
            if not (label + gap + before[len(lead) :]).strip(" \t\r\n:-") and not text[match.end() :].split("\n", 1)[0].strip():
                return True
            # Else across a line break only when the words say a number follows ("Card number:\n1234"), never "Paid by card\n1234".
            if "\n" in lead[word.end() :] + before[len(lead) :] and not re.search(r"\b(?:no|num|number|ending|last)\b|:", word[0] + gap, re.IGNORECASE):
                continue
            return True
    return False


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
    '"amount" (number, no currency symbol), "type" ("debit" when the user paid or spent money, including an order or purchase; '
    '"credit" only when the user received money), '
    '"last_four_digits" (last 4 digits of the account/card, string), '
    '"merchant" (the counterparty: the shop, payee or payer; never the bank or card issuer '
    'sending the alert), "date" (YYYY-MM-DD), "currency" (ISO 4217 code, e.g. "INR"), '
    '"balance_after" (number), "is_transaction" (boolean: true only if this message reports money '
    "that already moved; an order confirmation, invoice or receipt that shows a total paid is true; promotions, offers, OTPs, statements-ready notices and loan offers are false). "
    "Use null for anything not present. Do not invent values."
)


_BANK_NAME = re.compile(
    r"\b(?:hdfc|icici|sbi|state bank|axis|kotak|yes bank|idfc|indusind|bank of baroda|pnb|canara|"
    r"union bank|au small finance|rbl|federal bank)\b",
    re.IGNORECASE,
)
# Linear on purpose: no nested quantifiers, bounded captures, horizontal whitespace only.
_MERCHANT_PATTERNS = (
    # "to VPA x@bank NAME" and HDFC's "towards VPA x@bank (NAME)": the payee's name wins over the VPA.
    re.compile(r"\b(?:to|towards)[ \t]+VPA[ \t]+([^\s()]+)(?:[ \t]+(?:\(([A-Z][A-Z0-9 ]{1,30})\)|([A-Z][A-Z0-9 ]{1,30})))?"),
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
        value = (match.group(2) or match.group(3) or match.group(1)) if index == 0 else match.group(1)
        value = value or ""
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
    # The time and the reference are read from the text by pattern, never taken from the model.
    found = body_time(raw_text, parsed.date)
    if found is not None:
        parsed.time, parsed.time_precision = found
    parsed.rrn = extract_rrn(raw_text)
    return parsed
