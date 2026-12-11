"""Phase 19.2: recognising a fixed deposit (FD) advice by fixed text rules, reading it, and checking it.

An FD advice is money moved into savings, never spending. A receipt of one must never become an expense, so the
decision is made here, before the receipt prompt, by text rules only (never a model):

* ``detect``: three or more distinct FD labels are present ("Deposit Amount", "Maturity Date", "Maturity Amount",
  "Rate of Interest", "Period of Deposit", "Fixed Deposit"/"Term Deposit", an FD number near "Deposit"). A
  recurring deposit (RD) is never an FD advice.
* ``read``: the values are placed by regex. The labels may stand in one row with the values in the row below
  (GLM-OCR prints them on one line each, with no delimiter), in a markdown or HTML table, two lines high
  (a PDF's text layer), or as "Label: value" lines and sentences (a mail body). Only when the regex cannot place
  the values may the caller ask the text model (``llm_fields``); that answer is untrusted and goes through the
  same checks.
* ``validate``: every check must hold for an automatic action: the principal appears verbatim in the text, equals
  the amount in words when words are printed (``words_to_amount``, Indian lakh and crore), the maturity amount is
  verbatim too and larger, the start precedes the maturity, the rate is between 0 and 15, the period agrees with
  the dates and the interest is plausible for the rate. Anything else is a problem the user is shown in Review.

No FastAPI, no database. Pure functions on text.
"""

import re
from dataclasses import dataclass, field
from datetime import date as Date, timedelta
from decimal import Decimal, InvalidOperation

MIN_LABELS = 3
MAX_RATE = Decimal("15")
MONEY = Decimal("0.01")
MAX_AMOUNT = Decimal("9999999999999.99")

# --------------------------------------------------------------------------- labels

# (field, pattern). Order is the match priority where two patterns start at the same place (longest match wins first).
_LABEL_SOURCES: list[tuple[str, str]] = [
    ("words", r"(?:deposit\s*)?amount\s*[\(\[]\s*in\s*words\s*[\)\]]?|amount\s*in\s*words"),
    (
        "maturity_amount",
        r"maturity\s*(?:\+\s*)?(?:amount|value|proceeds)(?:\s*[\(\[]\s*(?:in\s*)?(?:rs\.?|inr|₹)\s*[\)\]])?"
        r"|amount\s*(?:payable\s*)?(?:at|on)\s*maturity|maturity\s*\+\s*interest",
    ),
    ("maturity_date", r"maturity\s*date|date\s*of\s*maturity"),
    ("start_date", r"deposit\s*start\s*date|start\s*date|(?:deposit|booking|opening)\s*date|date\s*of\s*deposit|value\s*date"),
    (
        "principal",
        r"deposit\s*amount|principal(?:\s*amount)?(?:\s*[\(\[]\s*(?:rs\.?|inr|\u20b9)\s*[\)\]])?|amount\s*of\s*deposit|(?:fd|td)\s*amount"
        r"|(?<!\S)amount(?=\s*:)",  # "Amount: INR 3,60,000" (reading only: detection counts the spec labels)
    ),
    ("period", r"period\s*of\s*deposit|deposit\s*period|tenure|term\s*of\s*deposit|(?<!\S)period(?=\s*:)"),
    ("rate", r"rate\s*of\s*interest(?:\s*[\(\[]\s*%\s*p\.?\s*a\.?\s*[\)\]])?|interest\s*rate|\broi\b"),
    (
        # Only a DEPOSIT's own number. A plain "Account No" or "Debit Account" is the savings account (or a customer
        # id), shared by every deposit made from it: reading it would make two different deposits look like one.
        "number",
        r"(?:fd|td|deposit|receipt)\s*(?:no\.?|number|#)|(?:fd|td|deposit)\s*a/?c(?:count)?\s*(?:no\.?|number)?",
    ),
    ("instruction", r"maturity\s*instructions?"),
    ("payout", r"interest\s*payment\s*frequency|interest\s*payout|payout\s*frequency"),
    (
        "other",
        r"mode\s*of\s*operations?|nominee|customer\s*(?:id|name)|branch|joint\s*holders?|account\s*type|scheme|"
        r"status|currency|debit\s*account(?:\s*(?:no\.?|number))?|account\s*(?:no\.?|number)|type\s*of\s*deposit",
    ),
]
_LABELS = [(name, re.compile(src, re.IGNORECASE)) for name, src in _LABEL_SOURCES]
_ANY_LABEL = re.compile("|".join(f"(?P<{n}>{s})" for n, s in _LABEL_SOURCES), re.IGNORECASE)

# What detection counts: the spec's labels and nothing wider (reading is wider: a bank's own words for the same thing).
# "Fixed Deposit" / "Term Deposit" are phrases, not columns.
_DETECT = {
    "deposit_amount": re.compile(r"\bdeposit\s*amount\b", re.IGNORECASE),
    "maturity_date": re.compile(r"\bmaturity\s*date\b|\bdate\s*of\s*maturity\b", re.IGNORECASE),
    "maturity_amount": re.compile(r"\bmaturity\s*(?:\+\s*)?(?:amount|value)\b", re.IGNORECASE),
    "rate": re.compile(r"\brate\s*of\s*interest\b", re.IGNORECASE),
    "period": re.compile(r"\bperiod\s*of\s*deposit\b", re.IGNORECASE),
    "fixed_deposit": re.compile(r"\b(?:fixed|term)\s*deposit\b|\bfd\s*(?:advice|receipt|confirmation)\b|\bdeposit\s*advice\b", re.IGNORECASE),
    "number": re.compile(r"\b(?:fd|td|deposit)\s*(?:a/?c(?:count)?\s*)?(?:no\.?|number)\b", re.IGNORECASE),
}
_ANCHORS = ("deposit_amount", "fixed_deposit")
_MATURITY = ("maturity_date", "maturity_amount")
# Documents that share words with an FD advice but are not one: a recurring deposit (instalments), a security deposit,
# loans and EMIs, card statements, interest and TDS certificates, PPF, NSC and insurance.
_RECURRING = re.compile(r"\brecurring\s*deposit\b|\brd\s*(?:a/?c|account|instal|inst\b|no\b)|\brd\s*instal", re.IGNORECASE)
_SECURITY = re.compile(r"\bsecurity\s*deposit\b|\brefundable\s*deposit\b|\bcaution\s*deposit\b", re.IGNORECASE)
_NOT_AN_ADVICE = re.compile(
    r"\bloan\s*(?:account|amount|agreement|sanction|number)\b|\bemi\b|\bsanction(?:ed)?\s*letter\b|\bhome\s*loan\b|\bcar\s*loan\b"
    r"|credit\s*card\s*statement|\bminimum\s*amount\s*due\b|\btotal\s*amount\s*due\b|\bstatement\s*of\s*account\b"
    r"|interest\s*certificate|\bform\s*16\s*a\b|\btds\s*(?:deducted|certificate)\b|\btax\s*deducted\s*at\s*source\b"
    r"|\bpublic\s*provident\b|\bppf\b|\bnational\s*savings\b|\bpolicy\s*(?:no|number)\b|\bsum\s*assured\b",
    re.IGNORECASE,
)
# A bank's transaction ALERT (money credited or debited, a deposit that "has matured"), not an advice: it is booked as
# the transaction it is and the deposit's own funding/payout rules take it from there.
_NOTICE = re.compile(
    r"\bhas\s*matured\b|\bmatured\s*on\b|\bmaturity\s*proceeds\b|\binterest\b[^\n]{0,60}\bcredited\b|\bcredited\b[^\n]{0,60}\binterest\b"
    r"|\bmaturity\s*(?:amount|value)\b[^\n]{0,60}\bcredited\b",
    re.IGNORECASE,
)
_OPENING = re.compile(r"\b(?:opened|booked|booking|created|placed|start\s*date|opening)\b", re.IGNORECASE)
_RENEWAL = re.compile(
    r"\b(?:fixed\s*)?deposit\s*renewal\b|\brenewal\s*(?:advice|receipt|confirmation)\b|\bhas\s*been\s*renewed\b|\bfd\s*renewal\b",
    re.IGNORECASE,
)
# A maturity instruction ("Auto renewal of principal and interest", "will be renewed on maturity") is not a renewal advice.
_INSTRUCTION_LINE = re.compile(r"instruction|on\s*maturity|at\s*maturity|will\s*be|auto(?:matic)?[\s-]*renew|renewal\s*of\s*principal|if\s*any|note", re.IGNORECASE)
# "Booking/Renewal Advice" is one template for both: it says nothing either way (neither a renewal cue nor a marker).
_AMBIGUOUS_HEADING = re.compile(r"booking\s*(?:/|or|and|&)\s*renewal|renewal\s*(?:/|or|and|&)\s*booking", re.IGNORECASE)
HEADING_LINES = 6


def renewal_in_heading(text: str) -> bool:
    """The document says it is a renewal: a document-type phrase in its heading or opening lines, never in a maturity
    instruction or a footer."""
    lines = [ln for ln in normalise(text).replace("|", " ").splitlines() if ln.strip()][:HEADING_LINES]
    return any(_RENEWAL.search(ln) and not _INSTRUCTION_LINE.search(ln) and not _AMBIGUOUS_HEADING.search(ln) for ln in lines)


# The document itself says it opens a deposit: a WHOLE cell or line whose value is exactly "New Deposit", "Initial
# Deposit", "Fresh Deposit" (or FD / Fixed / Term variants), optionally behind a "Deposit Type" label. Never a word inside
# a longer cell: "New Deposit No. ...", "Booking Date", "Booking of new deposit is subject to T&C" are labels and terms
# that renewal advices carry too.
_NEW_MARKER = re.compile(
    r"^(?:(?:deposit\s*type|type\s*of\s*deposit|type)\s*:?\s*)?(?:new|fresh|initial)\s+(?:(?:fixed|term)\s+)?(?:deposit|fd)$",
    re.IGNORECASE,
)


def new_deposit_marker(text: str | None) -> bool:
    """The document says, as a whole value, that this is a new deposit. It beats a renewal heading."""
    for line in normalise(text or "").splitlines():
        for cell in re.split(r"\||\s{3,}", line):
            cell = cell.strip().rstrip(".:")
            if cell and _NEW_MARKER.match(cell):
                return True
    return False


_DATE_LIKE = re.compile(r"\b\d{1,2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{2,4}\b")


def full_number_of(value: str | None) -> str | None:
    """The whole printed deposit number when it is plain unmasked digits (8 to 20 of them), else None: a masked or partly
    masked number, a date and a number that does not end in the last four read are never hashed."""
    if not value:
        return None
    text = str(value)
    if re.search(r"[Xx*\u2022]", text) or _DATE_LIKE.search(text):
        return None
    m = re.search(NUM_TOKEN, text)
    digits = re.sub(r"\D", "", m.group(0)) if m else ""
    last4 = last_four_of(text)
    return digits if 8 <= len(digits) <= 20 and last4 is not None and digits.endswith(last4) else None
_PAYOUT_WORDS = re.compile(r"monthly|quarterly|half[\s-]*yearly|semi[\s-]*annual|yearly|annual|payout|pay\s*out|non[\s-]*cumulative", re.IGNORECASE)
_NOT_PAYOUT = re.compile(r"on\s*maturity|at\s*maturity|cumulative(?!\s*\w*non)|reinvest|compound", re.IGNORECASE)
_NUMBER_NEAR_DEPOSIT = _DETECT["number"]
_BANKS = [
    ("HDFC Bank", r"\bhdfc\b"), ("ICICI Bank", r"\bicici\b"), ("State Bank of India", r"\bstate\s*bank\s*of\s*india\b|\bsbi\b"),
    ("Axis Bank", r"\baxis\s*bank\b"), ("Kotak Mahindra Bank", r"\bkotak\b"), ("IDFC FIRST Bank", r"\bidfc\b"),
    ("Yes Bank", r"\byes\s*bank\b"), ("Punjab National Bank", r"\bpunjab\s*national\b|\bpnb\b"),
    ("Bank of Baroda", r"\bbank\s*of\s*baroda\b"), ("Canara Bank", r"\bcanara\b"), ("Union Bank of India", r"\bunion\s*bank\b"),
    ("IndusInd Bank", r"\bindusind\b"), ("Federal Bank", r"\bfederal\s*bank\b"), ("RBL Bank", r"\brbl\b"),
    ("AU Small Finance Bank", r"\bau\s*small\s*finance\b"), ("Bandhan Bank", r"\bbandhan\b"),
]


def _squash(text: str) -> str:
    return " ".join(text.split())


def normalise(text: str) -> str:
    """The text with tables as plain rows (``|`` between cells), line breaks inside table cells and header lines
    that are two lines high folded back into one row. Reading order is kept."""
    text = text.replace("\x00", "")
    text = re.sub(r"<\s*br\s*/?\s*>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"</\s*t[dh]\s*>\s*", " | ", text, flags=re.IGNORECASE)
    text = re.sub(r"</\s*tr\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>\n]{1,40}>", " ", text)
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if re.fullmatch(r"\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?", line):  # markdown separator row
            continue
        if line.count("|") >= 1:
            cells = [_squash(c) for c in line.strip("|").split("|")]
            line = " | ".join(c for c in cells if c)
        else:
            line = re.sub(r"[ \t]{2,}|\t", " | ", line) if re.search(r"\S[ \t]{2,}\S|\t", line) else _squash(line)
        if line:
            lines.append(line)
    return "\n".join(_unstack(lines))


# --------------------------------------------------------------------------- two-line headers

_VALUE_ROW_SHAPES = re.compile(r"\d")


def _label_split(words_top: list[str], words_bottom: list[str]) -> list[str] | None:
    """Split two header lines (a table whose header cells are two lines high, read row by row) into columns:
    each column is some words from the top line followed by some from the bottom line and must be one known label."""

    def column_ok(top: list[str], bottom: list[str]) -> bool:
        phrase = " ".join(top + bottom)
        if not phrase:
            return False
        m = _ANY_LABEL.fullmatch(phrase)
        return m is not None

    def go(i: int, j: int, memo: dict) -> list[str] | None:
        if i == len(words_top) and j == len(words_bottom):
            return []
        if (i, j) in memo:
            return memo[(i, j)]
        out = None
        for a in range(0, min(4, len(words_top) - i) + 1):
            for b in range(0, min(4, len(words_bottom) - j) + 1):
                if a + b == 0:
                    continue
                if column_ok(words_top[i : i + a], words_bottom[j : j + b]):
                    rest = go(i + a, j + b, memo)
                    if rest is not None:
                        out = [" ".join(words_top[i : i + a] + words_bottom[j : j + b])] + rest
                        break
            if out is not None:
                break
        memo[(i, j)] = out
        return out

    if len(words_top) > 24 or len(words_bottom) > 24:
        return None
    return go(0, 0, {})


def _unstack(lines: list[str]) -> list[str]:
    """Fold a header that is two lines high (pdf text layer: 'Deposit Deposit Period ...' over 'Amount Start Date ...')
    into one row of whole labels, when the line below those two is a row of values."""
    out: list[str] = []
    i = 0
    while i < len(lines):
        if (
            i + 2 < len(lines)
            and not _VALUE_ROW_SHAPES.search(lines[i])
            and not _VALUE_ROW_SHAPES.search(lines[i + 1].replace("%p.a", "").replace("(Rs.)", ""))
            and _VALUE_ROW_SHAPES.search(lines[i + 2])
            and "|" not in lines[i]
            and "|" not in lines[i + 1]
        ):
            columns = _label_split(lines[i].split(), lines[i + 1].replace("%p.a", "%p.a").split())
            if columns is not None and len(columns) >= 3:
                out.append(" ".join(columns))
                i += 2
                continue
        out.append(lines[i])
        i += 1
    return out


# --------------------------------------------------------------------------- shapes

_AMOUNT = re.compile(r"(?:(?:rs|inr)\.?\s*|₹\s*)?(\d[\d,]*(?:\.\d{1,2})?)(?!\d)", re.IGNORECASE)
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_DATE_NAMED = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?[\s\-/.,]*([A-Za-z]{3,9})[\s\-/.,]*(\d{4}|\d{2})\b")
_DATE_NUM = re.compile(r"\b(\d{1,2})[\-/.](\d{1,2})[\-/.](\d{4}|\d{2})\b")
_DATE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_PERIOD = re.compile(r"(\d{1,4})\s*(months?|mths?|mos?|days?|years?|yrs?|yr)\b(?:\s*\(\s*s\s*\))?", re.IGNORECASE)
_PERIOD_COMPOUND = re.compile(
    r"(\d{1,2})\s*(?:years?|yrs?)(?:\s*\(\s*s\s*\))?(?:[\s,]*(?:and\s*)?(\d{1,2})\s*(?:months?|mths?)(?:\s*\(\s*s\s*\))?)?"
    r"(?:[\s,]*(?:and\s*)?(\d{1,3})\s*days?(?:\s*\(\s*s\s*\))?)?",
    re.IGNORECASE,
)
_RATE = re.compile(r"(\d{1,2}(?:\.\d{1,4})?)\s*%?")


def parse_amount(value: str | None) -> Decimal | None:
    if value is None:
        return None
    m = _AMOUNT.search(str(value))
    if m is None:
        return None
    try:
        amount = Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        return None
    return amount.quantize(MONEY) if Decimal("0") < amount <= MAX_AMOUNT else None


def _year(token: str) -> int:
    y = int(token)
    return y + 2000 if y < 100 else y


def parse_date(value: str | None) -> Date | None:
    """A printed date: '04 Oct 2026', '04-Oct-2026', '4th October 2026', '04/10/2026' (day first), '2026-10-04'."""
    if not value:
        return None
    text = str(value)
    try:
        if (m := _DATE_ISO.search(text)):
            return Date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if (m := _DATE_NAMED.search(text)):
            month = _MONTHS.get(m.group(2)[:3].lower())
            if month is not None:
                return Date(_year(m.group(3)), month, int(m.group(1)))
        if (m := _DATE_NUM.search(text)):
            return Date(_year(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None
    return None


def parse_period(value: str | None) -> tuple[int, str] | None:
    """(count, unit) with unit in months | days; years become months. None when not a period."""
    if not value:
        return None
    text = str(value)
    if (m := _PERIOD_COMPOUND.search(text)) and re.search(r"year|yr", text, re.IGNORECASE):
        months = int(m.group(1)) * 12 + int(m.group(2) or 0)
        extra = int(m.group(3) or 0)  # "1 Year(s) 6 Month(s) 0 Day(s)" is 18 months
        return (months, "months") if not extra else (round(months * 30.4375) + extra, "days")
    m = _PERIOD.search(text)
    if m is None:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    if unit.startswith("y"):
        return n * 12, "months"
    if unit.startswith("d"):
        return n, "days"
    return n, "months"


def parse_rate(value: str | None) -> Decimal | None:
    if not value:
        return None
    m = _RATE.search(str(value))
    if m is None:
        return None
    try:
        rate = Decimal(m.group(1)).quantize(Decimal("0.001")).normalize()
    except InvalidOperation:
        return None
    return rate if rate > 0 else None  # "0.00%" in a table is no rate: Review asks for it


# A printed number: either printed in groups from its first group ("5030 0012 1234", "5030-1428-7051-17": groups of four,
# then at most one shorter group, then a boundary), or one unbroken run ("50301428705117", "XXXXXXXX1234"). An unbroken
# run never takes the next token ("503000121234 2026", a customer ID, a date) into the number.
NUM_TOKEN = r"[\dXx*\u2022]{4}(?:[ -][\dXx*\u2022]{4})+(?:[ -][\dXx*\u2022]{1,3})?(?![\dXx*\u2022])|[\dXx*\u2022]{4,}"


def last_four_of(value: str | None) -> str | None:
    """The last four digits of a printed deposit number ('XXXX1234', '5030 0012 1234', '50300123451234'), None when fewer than
    four are visible."""
    if not value:
        return None
    m = re.search(NUM_TOKEN, str(value))
    if m is None:
        return None
    tail = re.sub(r"[ -]", "", m.group(0))[-4:]
    return tail if tail.isdigit() else None


# --------------------------------------------------------------------------- amount in words

_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_SCALES = {
    "thousand": 1000, "lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000,
    "crore": 10_000_000, "crores": 10_000_000, "million": 1_000_000, "billion": 1_000_000_000,
}
_FILLER = {"and", "rupees", "rupee", "rs", "inr", "only", "of", "indian", "the", "a", "total", "sum"}


def _group(tokens: list[str]) -> int | None:
    """An integer written in words (Indian grouping: crore, lakh, thousand, hundred), None when the words are not
    a well-formed number (an unknown word, a scale out of order, 'three three')."""
    total, current, last_scale = 0, 0, None
    seen = False
    for tok in tokens:
        if tok in _UNITS:
            u = _UNITS[tok]
            low = current % 100
            if u >= 10 and low != 0:
                return None
            if 0 < u < 10 and low not in (0, 20, 30, 40, 50, 60, 70, 80, 90):
                return None
            if u == 0 and (current != 0 or seen):
                return None
            current += u
        elif tok in _TENS:
            if current % 100 != 0:
                return None
            current += _TENS[tok]
        elif tok == "hundred":
            if not 1 <= current <= 9:
                return None
            current *= 100
        elif tok in _SCALES:
            if current == 0:
                return None
            scale = _SCALES[tok]
            if last_scale is not None and scale >= last_scale:
                return None
            total += current * scale
            current, last_scale = 0, scale
        else:
            return None
        seen = True
    return total + current if seen else None


def words_to_amount(text: str | None) -> Decimal | None:
    """"THREE LAKH SIXTY THOUSAND ONLY" -> 360000. "Rupees One Crore Two Lakh and Fifty Paise Only" -> 10200000.50.
    None when the words are not a well-formed amount."""
    if not text:
        return None
    tokens = [t for t in re.split(r"[^a-z]+", text.lower()) if t]
    if not tokens:
        return None
    paise = 0
    for marker in ("paise", "paisa"):
        if marker in tokens:
            at = tokens.index(marker)
            head = tokens[:at]
            cut = max(
                (i for i, t in enumerate(head) if t in ("rupees", "rupee", "rs", "and")), default=-1
            )
            if cut == -1:
                return None
            p = _group([t for t in head[cut + 1 :] if t not in _FILLER])
            if p is None or p >= 100 or tokens[at + 1 :] not in ([], ["only"]):
                return None
            paise = p
            tokens = head[:cut]
            break
    whole = _group([t for t in tokens if t not in _FILLER])
    if whole is None:
        return None
    return (Decimal(whole) + Decimal(paise) / 100).quantize(MONEY)


_WORDS_PHRASE = re.compile(
    r"(?:(?:rupees|rs\.?|inr)\s+)?((?:[A-Za-z\-]+,?\s+){0,14}[A-Za-z\-]+?)\s+only\b", re.IGNORECASE
)


def find_words(text: str) -> str | None:
    """An amount in words printed anywhere ("... THREE LAKH SIXTY THOUSAND ONLY"): the phrase ending in 'only' whose
    words are mostly number words. None when there is none."""
    best = None
    for m in _WORDS_PHRASE.finditer(text):
        phrase = m.group(1)
        toks = [t for t in re.split(r"[^a-z]+", phrase.lower()) if t]
        number_words = [t for t in toks if t in _UNITS or t in _TENS or t in _SCALES or t == "hundred"]
        if number_words and len(number_words) * 2 >= len(toks):
            # Keep only the trailing run of number words, so "Deposit Amount (in words)" before the words is dropped.
            run: list[str] = []
            for t in reversed(toks):
                if t in _UNITS or t in _TENS or t in _SCALES or t == "hundred" or t in _FILLER or t in ("paise", "paisa"):
                    run.append(t)
                else:
                    break
            best = " ".join(reversed(run))
    return best


# --------------------------------------------------------------------------- the advice

@dataclass
class Advice:
    """What was read from the text. Every value is as printed; nothing here is trusted until ``validate`` passes."""

    principal: Decimal | None = None
    start_date: Date | None = None
    maturity_date: Date | None = None
    maturity_amount: Decimal | None = None
    rate: Decimal | None = None
    period_text: str | None = None
    period: tuple[int, str] | None = None
    number_last4: str | None = None
    bank_name: str | None = None
    payout: str | None = None
    instruction: str | None = None
    words_text: str | None = None  # the amount in words, as printed
    words_labelled: bool = False  # the words label was present: its value must have been read
    via: str = "text"  # text | model
    labels: list[str] = field(default_factory=list)
    is_renewal: bool = False  # the document says it renews a deposit: it moves no money and is never a new deposit
    number_full: str | None = None  # the whole number when printed unmasked: only ever hashed, never stored or shown
    new_marker: bool = False  # the text says "New Deposit"/"Initial Deposit"/"Booking": never a renewal by heading
    renewal_cue: bool = False  # a renewal heading was seen (whether or not a new-deposit marker overrode it)
    force_new: bool = False  # the user said "it is a new deposit": no renewal rule applies
    number_printed: bool = False  # the number was read from a deposit-specific label of the text (never a model's word)

    @property
    def interest_paid_out(self) -> bool:
        """Interest is paid out during the term (monthly, quarterly, ...): the maturity amount is the principal."""
        text = f"{self.payout or ''} {self.instruction or ''}"
        return bool(self.payout and _PAYOUT_WORDS.search(self.payout) and not _NOT_PAYOUT.search(self.payout)) or bool(
            re.search(r"non[\s-]*cumulative|interest\s*payout", text, re.IGNORECASE)
        )

    @property
    def renew(self) -> bool:
        return bool(self.instruction and re.search(r"\brenew", self.instruction, re.IGNORECASE))

    def complete(self) -> bool:
        return None not in (self.principal, self.start_date, self.maturity_date, self.maturity_amount, self.rate)


def labels_in(text: str) -> list[str]:
    """The distinct FD labels the text carries (fixed rules, the spec's labels only)."""
    flat = _squash(normalise(text).replace("|", " "))
    return [name for name, pat in _DETECT.items() if pat.search(flat)]


def is_payout_notice(text: str | None) -> bool:
    """A bank's maturity or interest notice ("has matured", "maturity proceeds credited", "interest ... credited") that
    carries no facts of an opening: it is booked as the credit it is (the deposit's payout rules take it from there).
    A mail that opens a deposit ("opened", "booked", a start date) is an advice even when it says money was debited."""
    return bool(text and _NOTICE.search(text) and not _OPENING.search(text))


def strong_signal(found: list[str]) -> bool:
    """A deposit anchor ("Deposit Amount" or "Fixed/Term Deposit") with BOTH a maturity date and a maturity amount."""
    return any(a in found for a in _ANCHORS) and "maturity_date" in found and "maturity_amount" in found


def detect(text: str | None) -> bool:
    """True when the text is an FD advice.

    The strong signal (a deposit anchor, a maturity date AND a maturity amount) is always an advice: no footer, promo or
    exclusion word can veto it, because the alternative, the receipt path, books the maturity amount as an expense.
    A text with only a weaker signal (three or more spec labels with an anchor and a maturity label) is an advice
    unless it is a loan, card statement, certificate, PPF, NSC, insurance, recurring deposit or security deposit."""
    if not text or len(text) > 60_000:
        return False
    found = labels_in(text)
    if strong_signal(found):
        return True
    flat = _squash(text)
    if _RECURRING.search(flat) or _NOT_AN_ADVICE.search(flat):
        return False
    if _SECURITY.search(flat) and "maturity" not in flat.lower():
        return False
    return len(found) >= MIN_LABELS and any(a in found for a in _ANCHORS) and any(m in found for m in _MATURITY)


# --------------------------------------------------------------------------- placing the values

_VALUE_TYPE = {
    "principal": "amount", "maturity_amount": "amount", "start_date": "date", "maturity_date": "date",
    "rate": "rate", "period": "period", "words": "words", "number": "number", "instruction": "text", "payout": "text",
}


def _labels_in_row(row: str) -> list[tuple[str, int, int]]:
    """Whole labels in a row, left to right, longest first at each place: [(field, start, end)]."""
    out, pos = [], 0
    while pos < len(row):
        m = _ANY_LABEL.search(row, pos)
        if m is None:
            break
        out.append((m.lastgroup, m.start(), m.end()))
        pos = m.end()
    return out


def _take(kind: str, text: str):
    """The first value of ``kind`` at the start of ``text`` (after separators), and the rest. (None, text) when absent."""
    t = text.lstrip(" :|-–—=\t")
    if kind == "amount":
        m = _AMOUNT.match(t)
        if m and (amount := parse_amount(m.group(0))) is not None:
            return amount, t[m.end() :]
    elif kind == "date":
        for rx in (_DATE_ISO, _DATE_NAMED, _DATE_NUM):
            m = rx.match(t)
            if m and (d := parse_date(m.group(0))) is not None:
                return d, t[m.end() :]
    elif kind == "period":
        m = _PERIOD_COMPOUND.match(t) if re.match(r"\d+\s*(?:years?|yrs?)", t, re.IGNORECASE) else None
        if m is not None and (p := parse_period(m.group(0))) is not None:
            return (m.group(0).strip(), p), t[m.end() :]
        m = m or _PERIOD.match(t)
        if m and (p := parse_period(m.group(0))) is not None:
            return (m.group(0).strip(), p), t[m.end() :]
    elif kind == "rate":
        m = re.match(r"(\d{1,2}(?:\.\d{1,4})?)\s*%?(?:\s*p\.?\s*a\.?)?", t, re.IGNORECASE)
        if m and (r := parse_rate(m.group(1))) is not None:
            return r, t[m.end() :]
    elif kind == "number":
        m = re.match(f"({NUM_TOKEN})", t)
        if m:
            return m.group(1), t[m.end() :]
    elif kind in ("words", "text"):
        stop = re.search(r"\bonly\b", t, re.IGNORECASE) if kind == "words" else None
        if stop:
            return t[: stop.end()].strip(), t[stop.end() :]
        piece = t.strip(" |")[:120].strip()
        if piece:
            return piece, t[len(piece) :]
    return None, text


def _assign(advice: Advice, field_name: str, value) -> bool:
    """Set a field once (the first reading wins). True when it set one."""
    if value is None:
        return False
    if field_name == "principal" and advice.principal is None:
        advice.principal = value
    elif field_name == "maturity_amount" and advice.maturity_amount is None:
        advice.maturity_amount = value
    elif field_name == "start_date" and advice.start_date is None:
        advice.start_date = value
    elif field_name == "maturity_date" and advice.maturity_date is None:
        advice.maturity_date = value
    elif field_name == "rate" and advice.rate is None:
        advice.rate = value
    elif field_name == "period" and advice.period is None:
        advice.period_text, advice.period = value
    elif field_name == "words" and advice.words_text is None:
        advice.words_text = value
    elif field_name == "number" and advice.number_last4 is None:
        advice.number_last4 = last_four_of(value)
        advice.number_full = full_number_of(value)
    elif field_name == "instruction" and advice.instruction is None:
        advice.instruction = value
    elif field_name == "payout" and advice.payout is None:
        advice.payout = value
    else:
        return False
    return True


def _read_rows(advice: Advice, rows: list[str]) -> None:
    for r, row in enumerate(rows):
        labels = _labels_in_row(row)
        if not labels:
            continue
        # Cells of a table row: a label cell followed by its value cell.
        # Header layout: labels one after another with nothing between them, values in the next row in the same order.
        gaps = [row[labels[k][2] : labels[k + 1][1]].strip(" |") for k in range(len(labels) - 1)]
        header = len(labels) >= 2 and all(not g for g in gaps) and not row[labels[-1][2] :].strip(" |")
        if header and r + 1 < len(rows):
            values = rows[r + 1]
            for fname, _, _ in labels:
                kind = _VALUE_TYPE.get(fname)
                if kind is None:
                    values = values.lstrip(" |")
                    continue
                got, values = _take(kind, values)
                if got is None:
                    # a value of another shape here: the layout is not what we thought; stop reading this header
                    break
                _assign(advice, fname, got)
            continue
        # Label with its value after it on the same row (a table cell pair, "Label: value", "Label   value").
        for k, (fname, _, end) in enumerate(labels):
            kind = _VALUE_TYPE.get(fname)
            if kind is None:
                continue
            until = labels[k + 1][1] if k + 1 < len(labels) and kind != "text" else len(row)
            got, _ = _take(kind, row[end:until])
            if got is None and k + 1 == len(labels) and not row[end:until].strip(" :|-"):
                # the value is the whole next row ("Deposit Amount" / "3,60,000.00")
                if r + 1 < len(rows) and not _labels_in_row(rows[r + 1]):
                    got, _ = _take(kind, rows[r + 1])
            _assign(advice, fname, got)


_PRINCIPAL_SENTENCE = re.compile(
    r"(?:fixed|term)\s*deposit[^\n]{0,100}?\b(?:for|of|amount(?:ing)?\s*(?:to)?|worth)\s*(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE
)
_NUMBER_SENTENCE = re.compile(
    r"(?:fixed|term)\s*deposit\s*(?:no\.?|number|a/?c(?:count)?|#)?\s*(?:no\.?|number)?\s*:?\s*(" + NUM_TOKEN + ")", re.IGNORECASE
)
_RATE_SENTENCE = re.compile(r"(\d{1,2}(?:\.\d{1,4})?)\s*%\s*(?:p\.?\s*a\.?|per\s*annum)?", re.IGNORECASE)
_OPENED_ON = re.compile(r"(?:opened|booked|created|placed|started|start\s*date|date\s*of\s*deposit|value\s*date)\s*(?:on|:)?\s*([^\n,;]{4,30})", re.IGNORECASE)


def _read_sentences(advice: Advice, flat: str) -> None:
    """Free text (a mail): the same facts in sentences."""
    if advice.principal is None and (m := _PRINCIPAL_SENTENCE.search(flat)):
        advice.principal = parse_amount(m.group(1))
    if advice.number_last4 is None and (m := _NUMBER_SENTENCE.search(flat)):
        advice.number_last4 = last_four_of(m.group(1))
        advice.number_full = full_number_of(m.group(1))
    if advice.maturity_date is None and (m := re.search(r"maturity\s*date[^\d]{0,12}([^\n;]{5,30})", flat, re.IGNORECASE)):
        advice.maturity_date = parse_date(m.group(1))
    if advice.maturity_amount is None and (
        m := re.search(r"maturity\s*(?:amount|value|proceeds)\D{0,15}?(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)", flat, re.IGNORECASE)
    ):
        advice.maturity_amount = parse_amount(m.group(1))
    if advice.rate is None and (m := _RATE_SENTENCE.search(flat)):
        advice.rate = parse_rate(m.group(1))
    if advice.period is None and (m := re.search(r"(?:for|period|tenure|term)\D{0,10}(\d{1,3}\s*(?:months?|days?|years?)\b)", flat, re.IGNORECASE)):
        p = parse_period(m.group(1))
        if p is not None:
            advice.period_text, advice.period = m.group(1).strip(), p
    if advice.start_date is None:
        for m in _OPENED_ON.finditer(flat):  # the first one that is followed by a date ("opened" in a subject is not)
            advice.start_date = parse_date(m.group(1))
            if advice.start_date is not None:
                break


def _bank_of(text: str) -> str | None:
    found = [name for name, pat in _BANKS if re.search(pat, text, re.IGNORECASE)]
    return found[0] if len(found) == 1 else None  # two banks named (a sender and a nominee bank): none


def read(text: str | None) -> Advice | None:
    """The advice in ``text``, or None when it is not one. Placed values only, by regex. Check ``complete()``."""
    if not detect(text):
        return None
    norm = normalise(text)
    advice = Advice(labels=labels_in(text))
    rows = norm.splitlines()
    _read_rows(advice, rows)
    flat = _squash(norm.replace("|", " "))
    _read_sentences(advice, flat)
    advice.words_labelled = bool(re.search(r"in\s*words", flat, re.IGNORECASE))
    if advice.words_text is None:
        advice.words_text = find_words(flat)
        if advice.words_text is not None:
            advice.words_labelled = True
    advice.bank_name = _bank_of(flat)
    advice.new_marker = new_deposit_marker(text)
    advice.renewal_cue = renewal_in_heading(text)
    advice.is_renewal = advice.renewal_cue and not advice.new_marker
    advice.number_printed = advice.number_last4 is not None
    return advice


# --------------------------------------------------------------------------- the model's reading (untrusted)

FD_PROMPT = (
    "Extract the fixed deposit advice as JSON with exactly these keys: deposit_amount (the amount deposited, "
    "digits only), start_date (YYYY-MM-DD), maturity_date (YYYY-MM-DD), maturity_amount (digits only), "
    "rate_percent (number), period (as printed), deposit_number (as printed, or null), bank (or null), "
    "maturity_instruction (as printed, or null). The deposit amount is what was put in; the maturity amount is "
    "the larger amount paid at the end. Use null for anything not printed."
)


def llm_fields(raw, text: str) -> Advice | None:
    """The model's JSON as an Advice. Every value goes through the same parsers as a regex reading; a value that
    does not parse is simply missing."""
    if not isinstance(raw, dict):
        return None
    advice = Advice(via="model", labels=labels_in(text))
    advice.principal = parse_amount(str(raw.get("deposit_amount") or ""))
    advice.maturity_amount = parse_amount(str(raw.get("maturity_amount") or ""))
    advice.start_date = parse_date(str(raw.get("start_date") or ""))
    advice.maturity_date = parse_date(str(raw.get("maturity_date") or ""))
    advice.rate = parse_rate(str(raw.get("rate_percent") or ""))
    if raw.get("period"):
        p = parse_period(str(raw["period"]))
        if p is not None:
            advice.period_text, advice.period = str(raw["period"])[:60], p
    advice.number_last4 = last_four_of(str(raw.get("deposit_number") or ""))
    advice.number_printed = False  # a model's word is never the key that says two advices are one deposit
    advice.new_marker = new_deposit_marker(text)
    advice.renewal_cue = renewal_in_heading(text)
    advice.is_renewal = advice.renewal_cue and not advice.new_marker
    if raw.get("interest_payout"):
        advice.payout = str(raw["interest_payout"])[:60]
    if raw.get("maturity_instruction"):
        advice.instruction = str(raw["maturity_instruction"])[:120]
    flat = _squash(normalise(text).replace("|", " "))
    advice.words_text = find_words(flat)
    advice.words_labelled = advice.words_text is not None or bool(re.search(r"in\s*words", flat, re.IGNORECASE))
    advice.bank_name = _bank_of(flat)
    return advice


def merge_model(advice: Advice, model: Advice) -> Advice:
    """Fill what the regex could not place from the model's reading (regex values are never replaced)."""
    for name in ("principal", "maturity_amount", "start_date", "maturity_date", "rate", "number_last4", "instruction", "payout"):
        if getattr(advice, name) is None:
            setattr(advice, name, getattr(model, name))
    advice.number_printed = advice.number_printed and advice.number_last4 is not None
    if advice.period is None:
        advice.period_text, advice.period = model.period_text, model.period
    advice.via = "model"
    return advice


# --------------------------------------------------------------------------- validation


def amounts_in(text: str) -> set[Decimal]:
    out = set()
    for m in re.finditer(r"\d[\d,]*(?:\.\d{1,2})?", text):
        try:
            out.add(Decimal(m.group(0).replace(",", "")).quantize(MONEY))
        except InvalidOperation:
            continue
    return out


def _months_between(a: Date, b: Date) -> int:
    return (b.year - a.year) * 12 + (b.month - a.month)


def validate(advice: Advice, text: str) -> list[str]:
    """Why this advice may not be acted on automatically. An empty list means every check held."""
    problems: list[str] = []
    for name, label in (
        ("principal", "the deposit amount"), ("start_date", "the start date"), ("maturity_date", "the maturity date"),
        ("maturity_amount", "the maturity amount"), ("rate", "the rate"),
    ):
        if getattr(advice, name) is None:
            problems.append(f"Could not read {label}.")
    if problems:
        return problems
    printed = amounts_in(text)
    if advice.principal not in printed:
        problems.append("The deposit amount does not appear in the text as read.")
    if advice.maturity_amount not in printed:
        problems.append("The maturity amount does not appear in the text as read.")
    if advice.words_labelled:
        words = words_to_amount(advice.words_text)
        if advice.words_text is None:
            problems.append("The amount in words could not be read, so the amount cannot be cross-checked.")
        elif words is None:
            problems.append(f"The amount in words ({advice.words_text[:60]}) could not be understood.")
        elif words != advice.principal:
            problems.append(f"The deposit amount {advice.principal:,} does not match the amount in words, which says {words:,}.")
    payout = advice.interest_paid_out  # interest paid during the term: the maturity amount is the principal
    if advice.maturity_amount < advice.principal or (advice.maturity_amount == advice.principal and not payout):
        problems.append("The maturity amount is not larger than the deposit amount.")
    if advice.start_date >= advice.maturity_date:
        problems.append("The start date is not before the maturity date.")
    if not Decimal("0") < advice.rate <= MAX_RATE:
        problems.append("The interest rate is not between 0 and 15 percent.")
    if advice.period is not None and advice.start_date < advice.maturity_date:
        count, unit = advice.period
        if unit == "months":
            span = _months_between(advice.start_date, advice.maturity_date)
            if abs(span - count) > 1 or (span != count and abs((advice.maturity_date - advice.start_date).days - round(count * 30.44)) > 6):
                problems.append("The period does not agree with the start and maturity dates.")
        elif abs((advice.maturity_date - advice.start_date).days - count) > 2:
            problems.append("The period does not agree with the start and maturity dates.")
    if not problems and not payout and advice.maturity_amount > advice.principal:
        years = Decimal((advice.maturity_date - advice.start_date).days) / Decimal("365.25")
        simple = advice.principal * advice.rate / 100 * years
        interest = advice.maturity_amount - advice.principal
        if simple > 0 and not (simple * Decimal("0.5") <= interest <= simple * Decimal("1.6")):
            problems.append("The interest does not fit the rate and the period.")
    return problems


def fields_dict(advice: Advice) -> dict:
    """JSON-safe form of the reading (what Review shows and the user may correct)."""
    return {
        "principal": None if advice.principal is None else str(advice.principal),
        "start_date": None if advice.start_date is None else advice.start_date.isoformat(),
        "maturity_date": None if advice.maturity_date is None else advice.maturity_date.isoformat(),
        "maturity_amount": None if advice.maturity_amount is None else str(advice.maturity_amount),
        "rate": None if advice.rate is None else str(advice.rate),
        "period_text": advice.period_text,
        "number_last4": advice.number_last4,
        "bank_name": advice.bank_name,
        "maturity_instruction": advice.instruction,
        "payout": advice.payout,
        "interest_payout": advice.interest_paid_out,
        "renewal": advice.is_renewal,
        "words": advice.words_text,
        "via": advice.via,
    }
