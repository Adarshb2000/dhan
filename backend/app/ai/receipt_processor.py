"""Receipt pipeline (worker side): file -> text -> LLM structure -> categories -> match.

Heavy dependencies (pillow-heif, PaddleOCR) are only reached through
lazy imports / the injected OCR provider. ``process_receipt`` never commits: a
created transaction or a merge is flushed, and ``queue.complete()`` commits it
atomically with the task row.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date as Date, datetime, time as Time, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import cash
from app.ai import card_statement, deposit_advice, deposits
from app.ai import duplicates as dup
from app.ai import purchase, receipt_evidence
from app.ai import transaction_matcher as matcher
from app.ai.categorizer import DEFAULT_CATEGORY_PATH, categorize_items, load_leaf_paths, store_default_category
from app.ai.llm.base import LLMInvalidJSON, LLMProvider
from app.ai.ocr.base import OCRProvider
from app.ai.parsing import IST, PROMPT_BODY_LIMIT, clean_currency, clean_text, extract_rrn, parse_amount, parse_iso_date
from app.models import AITask, Receipt, Transaction, User
from app.secrets import service as secrets_service
from app.transactions import service as tx_service
from app.transactions.schemas import ComponentCreate, TransactionCreate

logger = logging.getLogger(__name__)

TWO_DP = Decimal("0.01")
MAX_ITEMS = 200
MAX_RENDER_PIXELS = 25_000_000  # one rendered page: width x height
MAX_PDF_PAGES = 10  # text extraction and OCR rasterisation cap
OCR_TEXT_LIMIT = 200_000
LLM_CONFIDENCE_CAP = Decimal("0.95")

_HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}


# ------------------------------------------------------------------ file types


def detect_file_type(head: bytes) -> tuple[str, str] | None:
    """(extension, receipts.file_type) from MAGIC BYTES only, or None if unsupported."""
    if head.startswith(b"%PDF-"):
        return "pdf", "pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg", "image"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image"
    if head[4:8] == b"ftyp" and head[8:12].lower() in _HEIC_BRANDS:
        return "heic", "image"
    return None


# ------------------------------------------------------------------ PDF passwords


def password_candidates(
    name: str | None, dob: Date | None, stored: list[tuple[str, str]] | None = None
) -> list[tuple[str, str]]:
    """Ordered (pattern_name, password) guesses, built only from fields that exist. The user's
    stored secrets (PAN first, then PDF passwords; already decrypted by the caller) come AFTER
    every name/DOB guess. Pattern names never contain a password."""
    candidates: list[tuple[str, str]] = [("empty", "")]
    parts = (name or "").split()
    first = parts[0].lower() if parts else ""
    full = "".join(parts).lower()
    letters = re.sub(r"[^a-z]", "", full)
    if dob:
        dd, mm, yyyy = f"{dob.day:02d}", f"{dob.month:02d}", f"{dob.year:04d}"
        candidates += [
            ("dob_ddmmyyyy", dd + mm + yyyy),
            ("dob_dd_mm_yyyy", f"{dd}-{mm}-{yyyy}"),
            ("dob_yyyymmdd", yyyy + mm + dd),
            ("dob_ddmm", dd + mm),
        ]
    if first:
        candidates.append(("name_first_lower", first))
    if full:
        candidates.append(("name_full_lower", full))
    if first and dob:
        candidates += [("name_first_ddmm", first + dd + mm), ("name_first_yyyy", first + yyyy)]
    if len(letters) >= 4 and dob:
        candidates.append(("name_first4_upper_ddmm", letters[:4].upper() + dd + mm))
    candidates += list(stored or [])
    seen: set[str] = set()
    unique = []
    for pattern, password in candidates:
        if password not in seen:
            seen.add(password)
            unique.append((pattern, password))
    return unique


@dataclass
class PdfExtraction:
    text: str = ""
    is_protected: bool = False
    pattern: str | None = None
    password: str | None = None
    locked: bool = False


def extract_pdf_text(path: str, candidates: list[tuple[str, str]]) -> PdfExtraction:
    """Blocking (run via asyncio.to_thread). pdfplumber text; tries ``candidates`` in
    order when the PDF is encrypted. A corrupt file raises (the task fails)."""
    import pdfplumber
    from pdfminer.pdfdocument import PDFPasswordIncorrect

    protected = False
    for pattern, password in candidates:
        try:
            pdf = pdfplumber.open(path, password=password)
        except PDFPasswordIncorrect:
            protected = True
            continue
        with pdf:
            protected = protected or getattr(pdf.doc, "encryption", None) is not None
            pages = pdf.pages[:MAX_PDF_PAGES]
            text = "\n".join((page.extract_text() or "") for page in pages)
        return PdfExtraction(
            text=text,
            is_protected=protected,
            pattern=pattern if protected else None,
            password=password if protected else None,
        )
    return PdfExtraction(is_protected=True, locked=True)


Rasterizer = Callable[[str, str | None, str], list[str]]


def rasterize_pdf(pdf_path: str, password: str | None, out_dir: str) -> list[str]:
    """Blocking. PDF pages -> PNG files in ``out_dir``, rendered in-process with pypdfium2 (a
    pdfplumber dependency): no subprocess, so a password never reaches a command line, and each
    page is capped at MAX_RENDER_PIXELS."""
    import pypdfium2  # noqa: PLC0415

    paths = []
    doc = pypdfium2.PdfDocument(pdf_path, password=password or None)
    try:
        for i in range(min(len(doc), MAX_PDF_PAGES)):
            p = os.path.join(out_dir, f"page-{i + 1}.png")
            page = doc[i]
            try:
                width, height = page.get_size()  # points
                scale = min(200 / 72, (MAX_RENDER_PIXELS / max(width * height, 1.0)) ** 0.5)
                bitmap = page.render(scale=scale)
                try:
                    bitmap.to_pil().save(p, "PNG")
                finally:
                    bitmap.close()
            finally:
                page.close()
            paths.append(p)
    finally:
        doc.close()
    return paths


def convert_heic_to_jpeg(src: str, dst: str) -> None:
    """Blocking. HEIC -> JPEG (pillow-heif, lazy)."""
    import pillow_heif  # noqa: PLC0415
    from PIL import Image

    pillow_heif.register_heif_opener()
    with Image.open(src) as image:
        image.convert("RGB").save(dst, "JPEG", quality=90)


@dataclass
class ReceiptText:
    text: str = ""
    is_protected: bool = False
    pattern: str | None = None
    locked: bool = False
    used_ocr: bool = False
    secret_id: uuid.UUID | None = None  # the stored secret that opened the file, if any


async def read_pdf(
    path: str,
    name: str | None,
    dob: Date | None,
    ocr: OCRProvider,
    rasterizer: Rasterizer | None = None,
    stored: list[tuple[str, str, uuid.UUID]] | None = None,
) -> ReceiptText:
    """``stored``: decrypted (pattern_name, password, secret_id) from ``secrets.service.stored_candidates``."""
    candidates = password_candidates(name, dob, [(pattern, pw) for pattern, pw, _ in stored or []])
    extraction = await asyncio.to_thread(extract_pdf_text, path, candidates)
    out = ReceiptText(
        text=extraction.text, is_protected=extraction.is_protected, pattern=extraction.pattern, locked=extraction.locked
    )
    if extraction.is_protected and extraction.password:
        out.secret_id = next((sid for _, pw, sid in stored or [] if pw == extraction.password), None)
    if out.locked or out.text.strip():
        return out
    # No text layer (scanned PDF): rasterise and OCR.
    rasterizer = rasterizer or rasterize_pdf
    tmp = await asyncio.to_thread(tempfile.mkdtemp, prefix="paisa-pdf-")
    try:
        pages = await asyncio.to_thread(rasterizer, path, extraction.password, tmp)
        texts = [await ocr.extract_text(p) for p in pages]
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp, True)
    out.text = "\n".join(t for t in texts if t)
    out.used_ocr = True
    return out


# ------------------------------------------------------------------ LLM pass 1


@dataclass
class ReceiptItem:
    name: str
    total: Decimal


@dataclass
class ReceiptData:
    store_name: str | None = None
    date: Date | None = None
    total: Decimal | None = None
    currency: str | None = None
    items: list[ReceiptItem] = field(default_factory=list)
    tax: Decimal | None = None
    discount: Decimal | None = None
    time: Time | None = None  # the printed time of day, 24-hour, minute precision (India)
    payment_method: str | None = None  # card | upi | cash | unknown
    card_last_four: str | None = None

    def confidence(self) -> Decimal:
        present = sum(1 for v in (self.store_name, self.date, self.total, self.items or None) if v is not None)
        return (Decimal(present) / 4 * LLM_CONFIDENCE_CAP).quantize(TWO_DP)


_STRUCTURE_SYSTEM = "You extract structured data from shopping receipts."
_STRUCTURE_PROMPT = (
    "Extract the receipt as JSON with exactly these keys: "
    '"store_name" (string), "date" (YYYY-MM-DD), "total_amount" (number), "currency" (ISO 4217 code), '
    '"items" (list of {"name", "quantity", "unit_price", "total"}), "tax" (number), "discount" (number), '
    '"time" (the time printed on the receipt, as HH:MM in 24-hour form: add 12 hours ONLY when PM is printed, '
    'so 08:47 PM is 20:47, and keep a time that has no AM or PM exactly as printed, so 9:14 is 09:14), '
    '"payment_method" ("card", "upi", "cash" or "unknown"), '
    '"card_last_four" (the last 4 digits of the card if printed). '
    "Use null for anything not present. Do not invent values."
)

# A clock time in receipt text: 8:47 PM, 08:47, 20:47:12. Only a colon counts (a dot is an amount).
_CLOCK = re.compile(r"(?<![\d.])(?<!\d:)(\d{1,2}):(\d{2})(?::(\d{2}))?(?![\d:])[ \t]*(?:([AaPp])\.?[Mm]\b\.?)?")
_METHODS = {
    "card": "card", "credit card": "card", "debit card": "card", "credit": "card", "debit": "card",
    "upi": "upi", "gpay": "upi", "google pay": "upi", "phonepe": "upi", "paytm": "upi", "bhim": "upi",
    "cash": "cash", "unknown": "unknown",
}


def clean_print_time(value) -> Time | None:
    """A real time of day from the model's "HH:MM" (or "H:MM AM"), else None. Seconds are dropped."""
    if not isinstance(value, str):
        return None
    match = _CLOCK.fullmatch(value.strip())
    if match is None:
        return None
    hour, minute, meridian = int(match[1]), int(match[2]), (match[4] or "").lower()
    if meridian:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridian == "p" else 0)
    if hour > 23 or minute > 59:
        return None
    return Time(hour, minute)


# A clock only counts as the print time when the line says so: it follows the receipt's date, or a Time / Bill /
# Date label. A line that talks about a deadline, delivery, opening hours or a reprint is never a print time.
_TIME_LABEL = re.compile(r"\b(?:time|date|dt|bill(?:ed)?|invoice|inv)\b[\s:.\-]*$", re.IGNORECASE)
_AFTER_DATE = re.compile(r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{1,2}[ -]?[A-Za-z]{3,9}[ ,-]?\d{2,4})[\s,:@-]*(?:at\s+)?$")
_NOT_A_PRINT_TIME = re.compile(
    r"valid|till|until|\beta\b|deliver|expect|expir|reprint|printed\s+on|duplicate\s+copy|\bopen|\bclos|timing|between|\bby\b|\bwithin\b",
    re.IGNORECASE,
)


def _anchored_clocks(text: str) -> list[tuple[int, int, str]]:
    """(hour, minute, am/pm) of every clock in ``text`` that sits on a print-time line (see above)."""
    found = []
    for line in text[:OCR_TEXT_LIMIT].split("\n"):
        line = line[:2000]
        if _NOT_A_PRINT_TIME.search(line):
            continue
        for m in _CLOCK.finditer(line):
            before = line[: m.start()]
            if not (_TIME_LABEL.search(before) or _AFTER_DATE.search(before)):
                continue
            hour, minute, meridian = int(m[1]), int(m[2]), (m[4] or "").lower()
            if minute > 59 or hour > 23 or (meridian and not 1 <= hour <= 12):
                continue
            found.append((hour, minute, meridian))
    return found


def verified_print_time(claimed: Time | None, text: str) -> Time | None:
    """The model's time, only if the receipt text prints it as the print time (see ``_anchored_clocks``). A time
    not there is invented or belongs to something else ("Offer valid till 23:59") and is dropped: the receipt then
    has no printed time, so it can neither veto nor auto-merge, only be a possible match. When the text prints the
    same digits with AM or PM, the text decides the half of the day (the model's 12-hour slips are its commonest
    error). A time printed with no AM/PM that is not the model's reading is dropped (it may be a 12-hour print
    whose AM/PM sits elsewhere): no time is better than a wrong one."""
    if claimed is None:
        return None
    seen = _anchored_clocks(text)
    for hour, minute, meridian in seen:
        as_24h = hour % 12 + (12 if meridian == "p" else 0) if meridian else hour
        if (as_24h, minute) == (claimed.hour, claimed.minute):
            return claimed
    for hour, minute, meridian in seen:
        if meridian and minute == claimed.minute and hour % 12 == claimed.hour % 12:
            return Time(hour % 12 + (12 if meridian == "p" else 0), minute)
    return None


# ------------------------------------------------------------------ the receipt's date

_MONTH_NAMES = (
    "jan(?:uary)?", "feb(?:ruary)?", "mar(?:ch)?", "apr(?:il)?", "may", "june?", "july?", "aug(?:ust)?", "sept?(?:ember)?",
    "oct(?:ober)?", "nov(?:ember)?", "dec(?:ember)?",
)
_MONTH = {name[:3]: i for i, name in enumerate(_MONTH_NAMES, 1)}
_MON = "|".join(_MONTH_NAMES)
_DSEP = r"[ \t]?[-/.\u2013\u2014][ \t]?"
# 18-12-26, 18/12/2026, 18.12.26 | 2026-12-18 | 18-Dec-2026, 18th December 26, 18Dec26 | Dec 18, 2026. A batch code ("OMB-09-26"),
# an expiry ("02/28") and an amount never fit. OCR drops spaces: the date may touch its label ("Date18/12/26") or its clock.
_PRINTED_DATE = re.compile(
    rf"(?:(?<![\w./-])|(?<=date)|(?<=dt))(?:(?P<y>20\d{{2}}){_DSEP}(?P<m>\d{{1,2}}){_DSEP}(?P<d>\d{{1,2}})"
    rf"|(?P<a>\d{{1,2}}){_DSEP}(?P<b>\d{{1,2}}){_DSEP}(?P<ny>20\d{{2}}|\d{{2}})"
    rf"|(?P<nd>\d{{1,2}})(?:st|nd|rd|th)?[ \t.,/'-]{{0,2}}(?P<mon>{_MON})[ \t.,/'-]{{0,3}}(?P<my>20\d{{2}}|\d{{2}})"
    rf"|(?P<mon2>{_MON})[ \t.-]{{1,2}}(?P<nd2>\d{{1,2}})(?:st|nd|rd|th)?[ \t,'-]{{1,3}}(?P<my2>20\d{{2}}))"
    r"(?:(?=[T/-]?\d{1,2}:\d{2})|(?=time)|(?![\w/-]|\.\d))",
    re.IGNORECASE,
)
_DATE_LABEL = re.compile(r"\b(?:date|dated|dt)\b[\s:.\-]*$", re.IGNORECASE)
# Dates that are not the day of the purchase, when one of these words comes right before them.
_OTHER_DATE = re.compile(
    r"\b(?:exp(?:iry|ires)?|mfg|mfd|batch|valid|till|until|upto|due|dob|birth|best\s+before|use\s+by|deliver\w*|return\w*|exchange\w*|lic\w*"
    r"|w\.?e\.?f|next|journey|travel|depart\w*|arriv\w*|appointment|warranty|renew\w*|check[\s-]?(?:in|out))\b",
    re.IGNORECASE,
)


def _day(year: str, month: int | None, day: str) -> Date | None:
    try:
        found = Date(int(year) if len(year) == 4 else 2000 + int(year), month or 0, int(day))
    except ValueError:
        return None
    return parse_iso_date(found.isoformat())  # the same plausibility window as every read date


def _reading(m: re.Match, month_first: bool) -> Date | None:
    """The date as India writes it (day first), or month first for a bill in dollars; the other way when only that is a date."""
    if m["y"]:
        return _day(m["y"], int(m["m"]), m["d"])
    if m["a"]:
        day_first, other = _day(m["ny"], int(m["b"]), m["a"]), _day(m["ny"], int(m["a"]), m["b"])
        return (other or day_first) if month_first else (day_first or other)
    return _day(m["my"] or m["my2"], _MONTH[(m["mon"] or m["mon2"]).lower()[:3]], m["nd"] or m["nd2"])


def _month_first(currency: str | None) -> bool:
    return currency == "USD"


def parse_receipt_date(value, currency: str | None = None) -> Date | None:
    """The model's date. It is asked for YYYY-MM-DD but often copies the print ("18-12-26"): read as India writes it."""
    iso = parse_iso_date(value)
    if iso is not None or not isinstance(value, str):
        return iso
    match = _PRINTED_DATE.search(value.strip()[:40])
    return _reading(match, _month_first(currency)) if match else None


def _prints(day: Date, *, month_first: bool) -> re.Pattern:
    """Finds ``day`` in OCR or PDF text. It knows which date to look for, so it forgives what OCR does to one: spaces or
    dashes lost or changed, a line break inside, the clock or a label glued on, no year beside a month name. Two-digit
    years need the same mark twice, so a row of expiry, batch and quantity numbers is never a date. ``month_first``
    finds the digits in that order only."""
    y4, y2, m, d = f"{day.year:04d}", f"{day.year % 100:02d}", f"0?{day.month}", f"0?{day.day}"
    gap, mark = r"[\W_]{1,3}", r"[ \t]?[-/.:|'\u2019\u2013\u2014][ \t]?"
    start, end = r"(?<!\d)(?<!\d[./-])", r"(?:(?=\d{1,2}:\d{2})|(?!\d|[.]\d))"
    one, two = (m, d) if month_first else (d, m)
    forms = [rf"{one}{gap}{two}{gap}{y4}{end}", rf"{one}(?P<mark>{mark}){two}(?P=mark){y2}{end}"]
    if not month_first:
        name = _MONTH_NAMES[day.month - 1]
        no_year = r"(?![a-z]|[\W_]{0,3}(?:20\d{2}|\d{2}(?![\d:])))"
        nth = rf"{d}(?:st|nd|rd|th)?"
        forms += [
            rf"{y4}{gap}{m}{gap}{d}{end}", rf"{y4}{day.month:02d}{day.day:02d}{end}", rf"{day.day:02d}{day.month:02d}{y4}{end}",
            rf"{nth}[\W_]{{0,3}}(?:of\s)?{name}[\W_]{{0,3}}(?:{y4}|{y2}){end}", rf"{nth}[\W_]{{0,3}}{name}{no_year}",
        ]
        by_name = rf"|(?<![a-z]){name}[\W_]{{0,3}}{nth}(?:[\W_]{{1,3}}(?:{y4}|{y2}){end}|(?!\d){no_year})"
    else:
        by_name = ""
    return re.compile(rf"{start}(?:{'|'.join(forms)}){by_name}", re.IGNORECASE)


def _is_other_date(before: str) -> bool:
    """``before`` is the text up to a date: do the words right before it (after the last number) name another kind of date?"""
    return _OTHER_DATE.search(re.split(r"\d", before[-24:])[-1]) is not None


def _labelled_dates(text: str, currency: str | None = None) -> dict[Date, str]:
    """Every date that carries a Date label or a clock time, each with its print ("18-12-26 08:56 PM")."""
    found: dict[Date, str] = {}
    previous = ""
    for line in text.split("\n"):
        line = line[:2000]
        for m in _PRINTED_DATE.finditer(line):
            read = _reading(m, _month_first(currency))
            before = line[max(0, m.start() - 24) : m.start()]
            before = before if line[: m.start()].strip() else previous[-24:]  # the label may be the line above
            if read is None or _is_other_date(before):
                continue
            after = line[m.end() : m.end() + 24].lstrip(" \t,:@/T-")
            clock = _CLOCK.match(after)
            if clock or _DATE_LABEL.search(before):
                if clock:  # read it again in full: a wide gap can push its AM or PM out of those 24 characters
                    start = min(m.end() + 24, len(line)) - len(after)
                    clock = _CLOCK.match(line[start : start + 24])
                timed = clock is not None and not _NOT_A_PRINT_TIME.search(line)
                found.setdefault(read, f"{m[0]} {clock[0].strip()}" if timed else m[0])
        previous = line
    return found


def verified_date(claimed: Date | None, text: str, *, currency: str | None = None) -> Date | None:
    """The receipt's date, only if its text prints it. When the OCR missed the line with the date, the model does not
    answer null: it makes one up out of batch and expiry numbers, at full confidence. So, like the time above, the
    text decides:

    - the claimed date is printed: it stands, unless it is only printed as another kind of date (due, expiry, delivery)
      and the next rule finds the receipt's own. Digits the model read month first ("05/12/2026" as 12 May) are read
      day first, except on a foreign bill;
    - exactly one date carries a Date label or a clock time: that one;
    - otherwise None: the caller falls back to the day the receipt was added, and says so."""
    text = text[:OCR_TEXT_LIMIT].replace("\u00a0", " ")
    fallback: Date | None = None
    if claimed is not None:
        for m in _prints(claimed, month_first=False).finditer(text):
            if not _is_other_date(text[max(0, m.start() - 24) : m.start()].rsplit("\n", 1)[-1]):
                return claimed
            fallback = claimed
        if fallback is None and _prints(claimed, month_first=True).search(text):
            swapped = None if claimed.day > 12 or currency not in (None, "INR") else _day(str(claimed.year), claimed.day, str(claimed.month))
            return swapped or claimed
    labelled = _labelled_dates(text, currency)
    return next(iter(labelled)) if len(labelled) == 1 else fallback


# ------------------------------------------------------------------ photos: as stored, then upright

_MONEY = re.compile(
    r"(?:(?<![\w.,/-])|(?<=rs)|(?<=rs\.)|(?<=inr))(\d[\d,]{0,14}\.\d{2})(?![\d%]|[.,/-]\d)"
    r"|(?:\brs\.?|\binr|\u20b9)[ \t]{0,3}(\d[\d,]{0,14})(?![\d%]|[.,/-]\d)",
    re.IGNORECASE,
)
_TOTAL = re.compile(
    r"\b(?:total|payable|amount|paid)[ \t]{0,20}[:|=.*-]{0,5}[ \t]{0,20}(?:rs\.?|inr|\u20b9)?[ \t]{0,3}"
    r"(\d[\d,]{0,14}(?:\.\d{1,2})?)(?![\d%:]|[.,/-]\d|[ \t]{0,3}(?:items?|qty|nos?)\b)",
    re.IGNORECASE,
)


def _headline_amount(text: str) -> tuple[Decimal | None, set[Decimal]]:
    """(the amount a reading is about, every amount it prints). The first is the largest one beside a total label, or
    the largest of all when none has such a label."""
    totals = {a for m in _TOTAL.finditer(text) if (a := parse_amount(m[1]))}
    amounts = totals | {a for m in _MONEY.finditer(text) if (a := parse_amount(m[1] or m[2]))}
    return max(totals or amounts, default=None), amounts


def _wants_second_reading(text: str) -> bool:
    """No date here that the text model could read and ``verified_date`` would keep. Decided without the text model, in
    the OCR stage: asking it first would cost two model swaps for every such photo. A date with no label counts as one
    (the model may claim it). A deposit advice has its own rules for dates and is never read twice."""
    text = text[:OCR_TEXT_LIMIT].replace("\u00a0", " ")
    if verified_date(None, text) is not None or deposit_advice.detect(text):
        return False
    for line in text.split("\n"):
        for m in _PRINTED_DATE.finditer(line[:2000]):
            if _reading(m, False) is not None and not _is_other_date(line[max(0, m.start() - 24) : m.start()]):
                return False
    return True


# The one line a second reading can add, at the very end of the stored text. Only ``combine_readings`` writes it: the same
# words printed on a bill are changed before anything is stored (``_as_read``), and the text of a PDF is never split.
_SECOND_DATE = re.compile(r"\n\[second reading\] Date: ([^\n]{1,60})\Z")


def _as_read(text: str) -> str:
    """What the OCR model returned, unable to pass for the line above."""
    return text.replace("\x00", "").replace("[second reading]", "(second reading)")


def split_second_reading(text: str) -> tuple[str, str]:
    """(the first reading alone, what the second one added or ""). The text model is only shown the first: one more
    line in its prompt can change its answers for the items, the categories or the payment method."""
    match = _SECOND_DATE.search(text)
    return (text, "") if match is None else (text[: match.start()], match[0])


def second_print_time(added: str, day: Date, currency: str | None) -> Time | None:
    """The clock the second reading printed beside its date, when that is the date the receipt got."""
    clock = _CLOCK.search(added)
    if clock is None or verified_date(None, added, currency=currency) != day:
        return None
    return clean_print_time(clock[0].strip())


def combine_readings(first: str, second: str) -> str:
    """The text of a photo read twice: the first reading, plus at most one date line from the second.

    Shop, items and total always come from the first reading. The second gives its date (with the clock beside it)
    only when it prints exactly one labelled or timed date and both are about the same bill: the total of each is
    printed in the other. Otherwise the first reading stands unchanged. Only a first reading without a single digit,
    which has no total to lose, is replaced."""
    if not re.search(r"\d", first):
        return second if re.search(r"\d", second) or not first.strip() else first
    dates = _labelled_dates(second[:OCR_TEXT_LIMIT].replace("\u00a0", " "))
    if len(dates) != 1:
        return first
    (total, amounts), (other_total, other_amounts) = _headline_amount(first), _headline_amount(second)
    if total is None or total not in other_amounts or other_total not in amounts:
        return first
    return f"{first}\n[second reading] Date: {next(iter(dates.values()))}"


def upright_copy(path: str, out_dir: str) -> str | None:
    """Blocking. A copy of the photo turned the way its EXIF tag says, or None when there is nothing to turn (no tag, an
    unreadable tag or picture)."""
    from PIL import Image, ImageOps  # noqa: PLC0415

    try:
        with Image.open(path) as image:
            if image.getexif().get(0x0112, 1) not in range(2, 9):
                return None
            png = image.format == "PNG"
            out = os.path.join(out_dir, "upright.png" if png else "upright.jpg")
            turned = ImageOps.exif_transpose(image)
            if png:
                turned.save(out, "PNG")
            else:
                turned = turned if turned.mode == "RGB" else turned.convert("RGB")  # convert() always copies the pixels
                turned.save(out, "JPEG", quality=95, subsampling=0)
            return out
    except Exception as exc:  # noqa: BLE001 - the first reading stands
        logger.warning("photo not turned upright: %s", exc.__class__.__name__)
        return None


def remove_leftover_copies() -> int:
    """Blocking. Delete the picture copies a killed worker left in the temporary folder: they would outlive the receipt
    or the mail they came from. Only for the one worker of this machine, before it starts a task."""
    left = [p for prefix in ("paisa-photo-", "paisa-pdf-", "paisa-stmt-") for p in Path(tempfile.gettempdir()).glob(prefix + "*")]
    for path in left:
        shutil.rmtree(path, ignore_errors=True)
    return len(left)


async def read_photo(path: str, ocr: OCRProvider) -> str:
    """A receipt photo's text. Phones store the picture sideways with an EXIF tag, and the OCR model sees only the
    pixels. It reads most bills well that way, so the stored file comes first; when that shows no date, the picture is
    turned upright and read once more. Both reads belong to one OCR stage."""
    text = _as_read(await ocr.extract_text(path))
    if not _wants_second_reading(text):
        return text
    tmp = None
    try:
        tmp = await asyncio.to_thread(tempfile.mkdtemp, prefix="paisa-photo-")
        turned = await asyncio.to_thread(upright_copy, path, tmp)
        return combine_readings(text, _as_read(await ocr.extract_text(turned))) if turned else text
    except Exception as exc:  # noqa: BLE001 - the first reading stands
        logger.warning("second reading of a photo failed: %s", exc.__class__.__name__)
        return text
    finally:
        if tmp is not None:
            await asyncio.to_thread(shutil.rmtree, tmp, True)


def clean_method(value) -> str | None:
    if not isinstance(value, str):
        return None
    return _METHODS.get(" ".join(value.casefold().split()))


def clean_card_digits(value) -> str | None:
    """Exactly four digits (a mask like XXXX1234 is fine), else None."""
    if value is None or isinstance(value, bool):
        return None
    match = re.fullmatch(r"[xX*•\s.-]*(\d{4})", str(value).strip())
    return match[1] if match else None


def _item_total(raw: dict) -> Decimal | None:
    total = parse_amount(raw.get("total"))
    if total is not None:
        return total
    qty, unit = parse_amount(raw.get("quantity")), parse_amount(raw.get("unit_price"))
    if qty is not None and unit is not None:
        return (qty * unit).quantize(TWO_DP, ROUND_HALF_UP) or None
    return None


def validate_structure(raw) -> ReceiptData:
    """LLM output is untrusted: bad values become missing, never an exception."""
    if not isinstance(raw, dict):
        raw = {}
    items: list[ReceiptItem] = []
    raw_items = raw.get("items")
    for entry in (raw_items if isinstance(raw_items, list) else [])[:MAX_ITEMS]:
        if not isinstance(entry, dict):
            continue
        total = _item_total(entry)
        if total is not None:
            items.append(ReceiptItem(name=clean_text(entry.get("name"), 255) or "Item", total=total))
    total = parse_amount(raw.get("total_amount"))
    if total is None and items:
        total = sum((i.total for i in items), Decimal("0"))
    currency = clean_currency(raw.get("currency"))
    return ReceiptData(
        store_name=clean_text(raw.get("store_name")),
        date=parse_receipt_date(raw.get("date"), currency),
        total=total.quantize(TWO_DP, ROUND_HALF_UP) if total is not None else None,
        currency=currency,
        items=items,
        tax=parse_amount(raw.get("tax")),
        discount=parse_amount(raw.get("discount")),
        time=clean_print_time(raw.get("time")),
        payment_method=clean_method(raw.get("payment_method")),
        card_last_four=clean_card_digits(raw.get("card_last_four")),
    )


async def extract_structure(llm: LLMProvider, text: str) -> ReceiptData:
    try:
        raw = await llm.generate_json(f"{_STRUCTURE_PROMPT}\n\nReceipt text:\n{text[:PROMPT_BODY_LIMIT]}", system=_STRUCTURE_SYSTEM)
    except LLMInvalidJSON:
        raw = None
    return validate_structure(raw)


ITEM_SUM_LOW = Decimal("0.5")
ITEM_SUM_HIGH = Decimal("1.5")


def items_plausible(items: list[ReceiptItem], total: Decimal) -> bool:
    """Item totals must add up to within [0.5, 1.5] x the receipt total (inclusive)."""
    items_sum = sum((i.total for i in items), Decimal("0"))
    return total * ITEM_SUM_LOW <= items_sum <= total * ITEM_SUM_HIGH


# ------------------------------------------------------------------ account hint

# A mask (XXXX5678, XXXX XXXX XXXX 5678, **5678, xx5678) or a card/account keyword
# followed by an ending/number marker (Card ending 5678, Card No: 4111 1111 1111 1234,
# A/c no. 1234). A bare 4-digit run (bill no., amount, year, part of a phone or GSTIN)
# never matches. Separators are horizontal only (never a newline), and the digits must
# not continue as an amount, a date or a longer number.
#
# No nested quantifier may be ambiguous (receipts carry long ****** rules): mask runs and
# digit groups are separated by NON-EMPTY separators made of characters that are not part
# of a run, so every input has exactly one way to match, and a mask run can only start
# where the previous character is not a mask character.
_NOT_CONTINUED = r"(?![\d/-]|[.,]\d)"
_MASKCH = "[xX*\u2022]"
_SEP = r"[ \t-]"
_CARD_RE = re.compile(
    rf"(?<![A-Za-z0-9xX*\u2022])((?:{_MASKCH}{{2,}}{_SEP}+){{0,4}}{_MASKCH}{{2,}})({_SEP}*)(\d{{4}}){_NOT_CONTINUED}"
    r"|\b(?:card|a/c|acct|account)[ \t]*"
    r"(?:no\.?|number|#|ending(?:[ \t]+(?:in|with))?|last[ \t]*(?:4|four)(?:[ \t]*digits)?)"
    rf"(?:[ \t]*[:\-])?[ \t]*((?:\d{{4}}{_SEP}+){{0,4}}\d{{4}}){_NOT_CONTINUED}",
    re.IGNORECASE,
)
_PHONE_CONTEXT = re.compile(r"(?:mob(?:ile)?|ph(?:one)?|tel|contact)\W*$", re.IGNORECASE)
_CARD_KEYWORD = re.compile(r"\b(?:card|a/c|acct|account)\b", re.IGNORECASE)
_MASK_RUN = re.compile(_MASKCH + "{2,}")


MAX_LINE = 2000  # a card line is short; anything longer is a rule or noise


def find_last_four(text: str) -> str | None:
    # Per line (the patterns never cross a newline) and bounded, so work stays linear.
    for line in text[:OCR_TEXT_LIMIT].split("\n"):
        line = line[:MAX_LINE]
        for match in _CARD_RE.finditer(line):
            if _PHONE_CONTEXT.search(line[: match.start()]):
                continue  # a phone number, not a card
            if match.group(4) is None:  # mask branch
                last_run = _MASK_RUN.findall(match.group(1))[-1]
                # "XX 2024" is a year; whitespace after the mask needs a 4+ char mask or a card keyword
                if match.group(2) and len(last_run) < 4 and not _CARD_KEYWORD.search(line):
                    continue
                return match.group(3)
            return re.sub(r"\D", "", match.group(4))[-4:]
    return None


# ------------------------------------------------------------------ orchestration


async def _prepare_image(session: AsyncSession, receipt: Receipt) -> str:
    """HEIC -> JPEG in the worker; the JPEG replaces ``file_path`` (committed
    before the original is removed, so a crash never loses the only copy)."""
    path = receipt.file_path
    if Path(path).suffix.lower() != ".heic":
        return path
    dst = str(Path(path).with_suffix(".jpg"))
    await asyncio.to_thread(convert_heic_to_jpeg, path, dst)
    try:
        receipt.file_path = dst
        await session.commit()  # nothing but this row is pending yet
    except BaseException:
        await asyncio.to_thread(Path(dst).unlink, True)
        raise
    await asyncio.to_thread(Path(path).unlink, True)
    return dst


@dataclass
class StageDone:
    """The OCR stage finished: the task goes back to the queue for ``model`` with ``values`` set on its row."""

    model: str
    values: dict


async def process_receipt(
    session: AsyncSession,
    task: AITask,
    llm: LLMProvider,
    ocr: OCRProvider | None,
    rasterizer: Rasterizer | None = None,
) -> tuple[dict, float, uuid.UUID | None] | StageDone:
    """Two stages, one per model. A task that needs the OCR model reads the receipt (the PDF's text layer
    needs no model) and, when it found text, returns StageDone for the text model with the text stored on the
    task. A task that needs the text model structures the stored text, matches and creates. Early exits
    (locked PDF, no text) complete the task in the OCR stage, as before."""
    # Imported here: service imports this module lazily too (no import cycle).
    from app.ai.service import _default_category_id, _match_account

    if ocr is None and task.model == "ocr":
        raise RuntimeError("No OCR provider configured for the worker")
    receipt = (await session.execute(select(Receipt).where(Receipt.ai_task_id == task.id))).scalar_one_or_none()
    if receipt is None:
        raise ValueError(f"Receipt row missing for task {task.id}")
    user = (await session.execute(select(User).where(User.id == task.user_id))).scalar_one()

    result: dict = {"filename": receipt.original_filename}

    def done(reason: str | None, confidence: float = 0.0, linked: uuid.UUID | None = None):
        if reason:
            result["unlinked_reason"] = reason
        return result, confidence, linked

    stored_text = (await session.execute(select(AITask.ocr_text).where(AITask.id == task.id))).scalar_one()
    if task.model == "text" and stored_text is not None:
        text = stored_text
        if receipt.file_type == "pdf":
            result["is_password_protected"] = receipt.is_password_protected
            result["password_pattern"] = receipt.password_used
    else:  # ---- OCR stage (also a text-model task whose text is missing: read it again)
        if ocr is None:
            raise RuntimeError("No OCR provider configured for the worker")
        if receipt.file_type == "pdf":
            stored = await secrets_service.stored_candidates(session, task.user_id)
            read = await read_pdf(receipt.file_path, user.name, user.date_of_birth, ocr, rasterizer, stored)
            if read.secret_id is not None:
                await secrets_service.touch_used(session, task.user_id, read.secret_id)
            # An unlocked copy (typed password) reads as unprotected now; keep what the unlock recorded.
            receipt.is_password_protected = read.is_protected or receipt.is_password_protected
            receipt.password_used = read.pattern or receipt.password_used
            result["is_password_protected"] = receipt.is_password_protected
            result["password_pattern"] = receipt.password_used
            if read.locked:
                receipt.needs_password = True
                return done("pdf_locked")
            text = read.text
        else:
            image_path = await _prepare_image(session, receipt)
            text = await read_photo(image_path, ocr)
        text = text.replace("\x00", "")
        receipt.ocr_text = text[:OCR_TEXT_LIMIT]
        if not text.strip():
            return done("no_text")
        return StageDone("text", {"ocr_text": text})

    flags: dict = {}
    if task.raw_input:  # "Not a fixed deposit" / "Not a renewal" in Review put it back here with that rule off for it
        try:
            flags = json.loads(task.raw_input)
            flags = flags if isinstance(flags, dict) else {}
        except ValueError:
            flags = {}

    # ---- only the date and the time below look at what a second reading of the photo added
    with_second, added = text, ""
    if receipt.file_type != "pdf":
        text, added = split_second_reading(text)

    # ---- a card or bank statement is not a purchase: no transaction, no Review item (Phase 22.7)
    if not flags.get(card_statement.FLAG) and card_statement.is_card_statement(text):
        result["not_receipt"] = card_statement.NOT_RECEIPT
        return done(None)

    # ---- a fixed deposit advice is savings, never a receipt: decided by text rules before the receipt prompt
    booked = None if flags.get("skip_deposit") else await deposits.process_text(
        session, task, text, llm, source_hash=await _file_sha256(receipt), extra={"filename": receipt.original_filename},
        not_renewal=bool(flags.get("not_renewal")),
    )
    if booked is not None:
        return booked.result, booked.confidence, booked.linked

    # ---- LLM pass 1 + 2
    data = await extract_structure(llm, text)
    checked = verified_date(data.date, with_second, currency=data.currency)
    if checked is not None or matcher.seen_day(task) is not None:
        data.date = checked
    elif data.date is not None:  # imported mail: the day it was added says nothing, so the model's date is the better guess
        result["date_unverified"] = True
    confidence = float(data.confidence())
    result.update(
        store_name=data.store_name,
        date=None if data.date is None else data.date.isoformat(),
        total_amount=None if data.total is None else str(data.total),
        currency=data.currency,
        tax=None if data.tax is None else str(data.tax),
        discount=None if data.discount is None else str(data.discount),
        confidence=confidence,
    )
    if data.total is None:
        return done("missing_amount", confidence)

    leaf_paths = await load_leaf_paths(session, task.user_id, "expense")  # receipts are expenses (K3)
    fallback_id = leaf_paths.get(DEFAULT_CATEGORY_PATH)
    if fallback_id is None:
        fallback_id = await _default_category_id(session, task.user_id)  # raises: user lost the fallback leaf
    whole = ReceiptItem(name=data.store_name or "Receipt purchase", total=data.total)
    items = data.items or [whole]
    context = " | ".join(
        part for part in (f"Store: {data.store_name}" if data.store_name else "", " ".join(text.split())[:150]) if part
    )
    # The store's own history, then keyword rules, is a hint for the model and the answer
    # for any item the model could not place (it mapped to the fallback).
    store_default = await store_default_category(session, task.user_id, leaf_paths, data.store_name)
    paths = await categorize_items(
        llm, [i.name for i in items], leaf_paths, context=context or None, default_path=store_default
    )
    if store_default:
        paths = [store_default if p == DEFAULT_CATEGORY_PATH else p for p in paths]
    if data.items and not items_plausible(data.items, data.total):
        # Misread prices (the small model's usual failure): one component for the full
        # total, in the most common item category. The original items stay for review.
        result["items_discarded"] = True
        result["items_original"] = [{"description": i.name, "amount": str(i.total)} for i in data.items]
        items, paths = [whole], [Counter(paths).most_common(1)[0][0]]
    result["items"] = [
        {
            "description": i.name,
            "category_path": p,
            "category_id": str(leaf_paths.get(p, fallback_id)),
            "amount": str(i.total),
        }
        for i, p in zip(items, paths)
    ]
    task.parsed_result = result

    # ---- the printed time, the payment line and the slip reference. The model's time must be in the text; the
    # reference and the card digits come from the text by pattern, never from the model.
    printed = None
    if data.date is not None:
        printed = verified_print_time(data.time, text) or second_print_time(added, data.date, data.currency)
    rrn = extract_rrn(text)
    last_four = find_last_four(text)
    if last_four is None and data.card_last_four and re.search(rf"(?<!\d){data.card_last_four}(?!\d)", text):
        last_four = data.card_last_four
    method = data.payment_method
    if last_four and method in (None, "unknown"):
        method = "card"  # a card number is printed on it
    sha = await _file_sha256(receipt)
    for key, value in (
        ("printed_time", None if printed is None else printed.strftime("%H:%M")),
        ("payment_method", method),
        ("card_last_four", last_four),
        ("rrn", rrn),
        ("file_sha256", sha),
        (purchase.REFS, purchase.references(text) or None),
    ):
        if value is not None:
            result[key] = value

    # ---- account (only from a card number printed on the receipt)
    account, _ = await _match_account(session, task.user_id, find_last_four(text))
    if account is None and flags.get("paid_in_cash"):  # "Paid in cash" on the upload: the Cash account (Phase 22.9)
        account = await cash.account_for_cash_payment(session, task.user_id, data.currency)
        if account is not None:
            result["payment_method"] = "cash"
    if account is not None:
        result["account_id"] = str(account.id)

    receipt_date = data.date or (
        task.created_at.astimezone(IST).date() if task.created_at else datetime.now(timezone.utc).astimezone(IST).date()
    )
    if data.date is None:
        result["date_assumed"] = receipt_date.isoformat()
    moment, precision, time_source = receipt_evidence.receipt_moment(receipt_date, printed)
    currency = data.currency or (account.currency if account else None)

    # Everything below reads and writes duplicate evidence: take the user's duplicate lock FIRST (held until the
    # task's DB transaction ends), so two receipts or a receipt and a bank message booked at once go one by one.
    await dup.lock_task(session, task)  # also checks the task still exists: a reset may have removed it
    cand = receipt_evidence.candidate_from_result(
        task, result, account_id=account.id if account else None, currency=currency or "INR"
    )
    placed = await purchase.place(session, task, result)  # the mail that carried it, an order mail about it (Phase 22.27)
    twin = await receipt_evidence.find_twin(session, cand, not_these=placed.mails) if cand is not None else None
    if twin is not None:
        # Possibly the same receipt as one already added: it is never matched to a bank transaction on its own, and
        # never dropped. Its own transaction waits in Review next to the other, for the user to answer.
        result["possible_duplicate_reason"] = twin.reason
        if twin.evidence.transaction_id is not None:
            result["possible_duplicate_of"] = str(twin.evidence.transaction_id)
        else:  # the other receipt is still waiting without a transaction: this one waits next to it
            result["possible_duplicate_task"] = str(twin.evidence.task_id)

    # ---- match
    decision = matcher.MatchDecision("none")
    if twin is None:
        candidates = await matcher.find_candidates(
            session, task.user_id, data.total, receipt_date, currency=data.currency, account_id=account.id if account else None,
            seen_on=matcher.seen_day(task),
        )
        facts = matcher.facts_from_result(result, data.total, receipt_date, matcher.seen_day(task))
        decision = matcher.decide(facts, candidates)
        free = any(abs(c.total_amount - data.total) < matcher.ROUNDING for c in candidates)
        if await purchase.join_settled(session, task, result, placed, free_payment=free):
            return task.parsed_result, confidence, None
        decision = matcher.for_group(decision, task, placed.mates, candidates)

    if decision.action == "auto_merge":
        target = (await session.execute(select(Transaction).where(Transaction.id == decision.candidate.transaction_id))).scalar_one()
        try:
            await matcher.merge_receipt_into(
                session, task, target, auto=True, score=decision.score, fallback_category_id=fallback_id
            )
            _note_why(task.parsed_result, decision)
            return task.parsed_result, float(decision.score), None
        except matcher.MergeConflict:
            # Lost a race (target merged/discarded meanwhile): fall back to review.
            decision = matcher.MatchDecision(
                "potential", decision.candidate, decision.score, code="race", why="the transaction changed",
                diff=decision.diff, day_gap=decision.day_gap,
            )
    if decision.action == "potential":
        task.matched_transaction_id = decision.candidate.transaction_id
        result["merge"] = {
            "merged": False,
            "score": str(decision.score),
            "tie": bool(decision.tied_ids),
            "candidate_ids": [str(i) for i in decision.tied_ids],
            "has_splits": decision.candidate.has_splits,
        }
        _note_why(result, decision)
        return result, float(decision.score), None

    if twin is None and account is not None and cand is not None and placed.mails:
        # It is about to be booked after all (another card, or nobody can tell which purchase): a mail of this total that already
        # has its transaction is a possible copy again, so the owner is asked before it counts twice.
        twin = await receipt_evidence.find_twin(session, cand, not_these=frozenset(m.id for m in placed.mates))
        if twin is not None and twin.evidence.transaction_id is None:
            twin = None
        if twin is not None:
            result["possible_duplicate_reason"], result["possible_duplicate_of"] = twin.reason, str(twin.evidence.transaction_id)

    # ---- new pending transaction. A possible duplicate needs no account to be recognised: it waits in Review as one
    # (the reason it names wins over "no account"), and is never matched or booked on the quiet.
    if twin is not None and (account is None or twin.evidence.transaction_id is None):
        return done("possible_duplicate", confidence)
    if account is None and placed.ask is not None and not placed.mates and twin is None:
        result["merge"] = matcher.same_purchase_record(data.total, receipt_date, placed.ask)
        task.matched_transaction_id = placed.ask.id
        return result, confidence, None
    if account is None:
        return done("no_account", confidence)
    currency = currency or account.currency
    if currency != account.currency:
        return done("possible_duplicate" if twin is not None else "currency_mismatch", confidence)
    components = matcher.build_components(
        [(uuid.UUID(i["category_id"]), Decimal(i["amount"]), i["description"]) for i in result["items"]],
        data.total,
        fallback_id,
    )
    tx = await tx_service.create_transaction(
        session,
        task.user_id,
        TransactionCreate(
            date=moment,
            description=(data.store_name or receipt.original_filename or "Receipt")[:500],
            total_amount=data.total,
            currency=currency,
            type="expense",
            source_account_id=account.id,
            components=[ComponentCreate(category_id=c, amount=a, description=d[:255] if d else None) for c, a, d in components],
        ),
        user.default_currency,
        status="pending_review",
        ai_source="receipt",
        ai_confidence=Decimal(str(confidence)),
        ai_task_id=task.id,
        time_precision=precision,
        time_source=time_source,
        category_source="receipt",
        commit=False,
    )
    tx_id = tx.id
    cand = receipt_evidence.candidate_from_result(task, result, account_id=account.id, currency=currency)
    if cand is not None:
        await dup.record_primary(session, tx_id, cand, twin if twin is not None and twin.evidence.transaction_id else None)
    task.parsed_result = result
    if twin is None and not any(m.matched_transaction_id for m in placed.mates):  # one that waits beside a payment is answered first
        await purchase.adopt(session, task, tx, since="create")  # the mails about it are not a second purchase
    return result, confidence, tx_id


def _note_why(result: dict | None, decision: matcher.MatchDecision) -> None:
    """Say, in the merge record, why the match was automatic or only possible (Processing shows it)."""
    merge = (result or {}).get("merge")
    if isinstance(merge, dict) and decision.code:
        merge["why_code"], merge["why"] = decision.code, decision.why
    if isinstance(merge, dict) and decision.candidate is not None:
        merge["diff"], merge["day_gap"] = str(decision.diff), decision.day_gap  # the Review card shows how far off it is
        if decision.date_disagrees:
            merge["date_disagrees"] = True  # a payment near the receipt's own date may still replace it


async def _file_sha256(receipt: Receipt) -> str | None:
    """SHA-256 of the stored file (None when it is gone). Blocking read, in a thread."""
    if not receipt.file_path:
        return None

    def read() -> str | None:
        digest = hashlib.sha256()
        try:
            with open(receipt.file_path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(chunk)
        except OSError:
            return None
        return digest.hexdigest()

    return await asyncio.to_thread(read)
