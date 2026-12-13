"""SMS parsing: regex layer for major Indian banks, LLM fallback otherwise.

Amounts are Decimal from capture onward (never float). Regex hits score 0.99.
"""

import re
from datetime import date, datetime

from app.ai.llm.base import LLMProvider
from app.ai.parsing import (
    LLM_FIELDS_PROMPT,
    PROMPT_BODY_LIMIT,
    ParsedTxn,
    extract_rrn,
    extract_with_llm,
    parse_amount,
    time_after,
)

REGEX_CONFIDENCE = 0.99

# --- building blocks ---------------------------------------------------------
_CUR = r"(?P<cur>Rs\.?|INR|₹)"
_CUR_OPT = r"(?:(?:Rs\.?|INR|₹)\s*)?"
_AMT = r"(?P<amount>\d[\d,]*(?:\.\d+)?)"
_ACC = r"(?:\*+|x+)?(?P<last4>\d{4})\b"
_DATE = (
    r"(?P<date>\d{1,2}[-/]\d{1,2}[-/]\d{2,4}"
    r"|\d{1,2}-?[A-Za-z]{3}-?\d{2,4}"
    r"|\d{4}-\d{2}-\d{2})"
)
_TIME = r"(?::|\s)?\d{2}:\d{2}:\d{2}"
# Merchant text ends before one of these (or at end of message).
_MEND = r"(?=\s+on\s+\d|\s+Ref|\s*\(|\.(?:\s|$)|\s+Avl|\s+UPI|\s+Bal|\s*$)"
_MERCH = rf"(?P<merchant>.+?){_MEND}"

_F = re.IGNORECASE


def _p(pattern: str) -> re.Pattern:
    return re.compile(pattern, _F)


# (bank, type, pattern) — first match wins.
PATTERNS: list[tuple[str, str, re.Pattern]] = [
    # HDFC
    ("hdfc", "debit", _p(
        rf"{_CUR}\s*{_AMT}\s+(?:has been\s+)?debited from\s+(?:HDFC Bank\s+)?a/c\s*{_ACC}"
        rf"(?:\s+on\s+{_DATE})?(?:\s+(?:to|at)\s+{_MERCH})?")),
    ("hdfc", "debit", _p(
        rf"Spent\s+{_CUR}\s*{_AMT}\s+on\s+(?:HDFC Bank\s+)?(?:Credit\s+)?Card\s*{_ACC}"
        rf"\s+at\s+(?P<merchant>.+?)\s+on\s+{_DATE}")),
    ("hdfc", "credit", _p(
        rf"{_CUR}\s*{_AMT}\s+(?:is\s+)?(?:credited|deposited)\s+(?:to|in)\s+(?:HDFC Bank\s+)?a/c\s*{_ACC}"
        rf"(?:\s+on\s+{_DATE})?(?:\s+(?:by|for|from)\s+{_MERCH})?")),
    # SBI
    ("sbi", "debit", _p(
        rf"a/c\s*{_ACC}\s+debited\s+by\s+{_CUR_OPT}{_AMT}\s+on\s+(?:date\s+)?{_DATE}"
        rf"(?:\s+trf\s+to\s+(?P<merchant>.+?)(?=\s+Ref|\s*-|\.(?:\s|$)|\s*$))?")),
    ("sbi", "credit", _p(
        rf"a/c\s*{_ACC}\s+credited\s+by\s+{_CUR_OPT}{_AMT}\s+on\s+(?:date\s+)?{_DATE}"
        rf"(?:\s+trf\s+from\s+(?P<merchant>.+?)(?=\s+Ref|\s*-|\.(?:\s|$)|\s*$))?")),
    # ICICI
    ("icici", "debit", _p(
        rf"ICICI Bank\s+(?:Acct|Account|a/c)\s*{_ACC}\s+debited\s+(?:for|with)\s+{_CUR}\s*{_AMT}"
        rf"\s+on\s+{_DATE}(?:;\s*(?P<merchant>[^;.]+?)\s+credited|\.?\s*Info:\s*(?P<merchant2>.+?)(?=\.(?:\s|$)|\s*$))?")),
    ("icici", "credit", _p(
        rf"ICICI Bank\s+(?:Acct|Account|a/c)\s*{_ACC}\s+credited\s+(?:for|with)\s+{_CUR}\s*{_AMT}"
        rf"\s+on\s+{_DATE}(?:[;.]?\s*Info:\s*(?P<merchant>.+?)(?=\.(?:\s|$)|\s*$)|\s+from\s+(?P<merchant2>.+?)(?=\.(?:\s|$)|\s*$))?")),
    # ICICI credit card: "INR 1,250.00 spent using ICICI Bank Card XX3005 on 08-Dec-26 on AMAZON. Avl Limit: ..."
    # and "Rs 25,219.00 spent on ICICI Bank Card XX3005 on 08-Dec-26 at MERCHANT. Avl Lmt: ...". The merchant
    # stops at the sentence end, so "SMS BLOCK 3005" in the footer is never read as a card number.
    ("icici", "debit", _p(
        rf"{_CUR}\s*{_AMT}\s+spent\s+(?:using|on)\s+ICICI Bank\s+(?:Credit\s+)?Card\s*{_ACC}\s+on\s+{_DATE}"
        rf"(?:\s+(?:at|on)\s+(?P<merchant>.+?)(?=\.(?:\s|$)|\s+Avl|\s*$))?")),
    # Axis
    ("axis", "debit", _p(
        rf"{_CUR}\s*{_AMT}\s+debited\s+from\s+a/c\s*(?:no\.?\s*)?{_ACC}\s+on\s+{_DATE}(?:{_TIME})?"
        rf"(?:\s+at\s+(?P<merchant>.+?)(?=\.(?:\s|$)|\s+Avl|\s*-|\s*$))?")),
    ("axis", "credit", _p(
        rf"{_CUR}\s*{_AMT}\s+credited\s+to\s+a/c\s*(?:no\.?\s*)?{_ACC}\s+on\s+{_DATE}(?:{_TIME})?"
        rf"(?:\s+(?:by|from)\s+(?P<merchant>.+?)(?=\.(?:\s|$)|\s+Avl|\s*-|\s*$))?")),
    ("axis", "debit", _p(
        rf"Spent\s+{_CUR}\s*{_AMT}\s+Axis Bank\s+Card\s*(?:no\.?\s*)?{_ACC}\s+{_DATE}(?:{_TIME})?"
        rf"(?:\s+at\s+(?P<merchant>.+?)(?=\.(?:\s|$)|\s+Avl|\s*-|\s*$))?")),
    # Kotak
    ("kotak", "debit", _p(
        rf"Sent\s+{_CUR}\s*{_AMT}\s+from\s+Kotak Bank\s+AC\s*{_ACC}\s+to\s+(?P<merchant>.+?)\s+on\s+{_DATE}")),
    ("kotak", "credit", _p(
        rf"Received\s+{_CUR}\s*{_AMT}\s+in\s+your\s+Kotak Bank\s+AC\s*{_ACC}\s+from\s+(?P<merchant>.+?)\s+on\s+{_DATE}")),
]

_BALANCE = re.compile(
    r"(?:Avl\.?\s*Bal(?:ance)?|Available\s+Bal(?:ance)?|Bal(?:ance)?)[:\s]*(?:is\s*)?"
    r"(?:Rs\.?|INR|₹)?\s*(?P<bal>\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE,
)
_MONTHS = ("%d-%m-%y", "%d-%m-%Y", "%d/%m/%y", "%d/%m/%Y", "%Y-%m-%d",
           "%d-%b-%y", "%d-%b-%Y", "%d%b%y", "%d%b%Y",
           "%d %b %y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%b %d %Y", "%B %d, %Y", "%B %d %Y")


def parse_sms_date(text: str | None) -> date | None:
    if not text:
        return None
    for candidate in dict.fromkeys((text, text.replace(",", ""))):  # "02 December, 2026" (a mail) reads like "02 December 2026"
        for fmt in _MONTHS:
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


def _regex_parse(body: str) -> ParsedTxn | None:
    text = " ".join(body.split())
    for _bank, tx_type, pattern in PATTERNS:
        match = pattern.search(text)
        if match is None:
            continue
        groups = match.groupdict()
        amount = parse_amount(groups.get("amount"))
        if amount is None:
            continue
        balance = _BALANCE.search(text)
        merchant = groups.get("merchant") or groups.get("merchant2")
        found = time_after(text, match.end("date")) if groups.get("date") else None
        return ParsedTxn(
            amount=amount,
            type=tx_type,
            last_four=groups["last4"],
            merchant=merchant.strip()[:200] if merchant else None,
            date=parse_sms_date(groups.get("date")),
            currency="INR",
            balance_after=parse_amount(balance.group("bal")) if balance else None,
            confidence=REGEX_CONFIDENCE,
            source="regex",
            time=found[0] if found else None,
            time_precision=found[1] if found else None,
            rrn=extract_rrn(text),
        )
    return None


regex_parse = _regex_parse  # public: the service asks "is this a known bank alert?" before OTP checks

_SYSTEM = "You extract structured transaction data from bank SMS messages."


async def parse_sms(sender: str, body: str, received_at: datetime, llm: LLMProvider) -> ParsedTxn:
    parsed = _regex_parse(body)
    if parsed is not None:
        return parsed
    prompt = (
        f"{LLM_FIELDS_PROMPT}\n\nSender: {sender}\nReceived: {received_at.isoformat()}\n"
        f"Message: {body[:PROMPT_BODY_LIMIT]}"
    )
    return await extract_with_llm(llm, prompt, _SYSTEM, raw_text=body)
