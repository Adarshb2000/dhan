"""Holdings statement / CAS PDF parser. No LLM, no DB, no FastAPI.

Files are untrusted. Everything here is linear: bounded quantifiers and per-line work,
with hard caps on pages and rows. Output rows share the 9.1 file-import shape.

A statement is split into *sections* (one per demat account or mutual-fund folio). Each
section records its identifier, the last four digits of it and, when a known broker name
appears nearby, the broker. Matching a section to an account happens in the service.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.ai.sms_parser import parse_sms_date
from app.investments.parsing import (
    COST_QUANT,
    ISIN_IN,
    MAX_COST,
    MAX_QTY,
    QTY_QUANT,
    ParsedRow,
    _norm,
    _to_decimal,
    classify,
    find_client_id,
    merge_duplicates,
)

logger = logging.getLogger(__name__)

MAX_PAGES = 50
MAX_ROWS = 2000
BROKERS = ("zerodha", "groww", "nextbillion", "upstox", "angel", "icici", "hdfc", "kotak")

ISIN_TEXT = re.compile(r"\b[A-Z]{2}[A-Z0-9]{9}[0-9]\b")
_DP_ID = re.compile(r"\bDP[ \t]{0,3}ID[ \t]{0,3}[:\-]?[ \t]{0,3}([A-Z0-9]{0,15}\d[A-Z0-9]{0,15})", re.IGNORECASE)
_CLIENT_ID = re.compile(r"\b(?:Client|BO)[ \t]{0,3}ID[ \t]{0,3}[:\-]?[ \t]{0,3}([A-Z0-9]{0,15}\d[A-Z0-9]{0,15})", re.IGNORECASE)
_DEMAT_WORDS = re.compile(r"\b(?:DP[ \t]{0,3}ID|Client[ \t]{0,3}ID|BO[ \t]{0,3}ID)\b", re.IGNORECASE)
_BO_16 = re.compile(r"\b\d{16}\b")
_NSDL_16 = re.compile(r"\bIN[0-9A-Z]{14}\b")
_FOLIO = re.compile(r"\bFolio[ \t]{0,3}No\.?[ \t]{0,3}[:\-]?[ \t]{0,3}([A-Za-z0-9/\-]{3,30})", re.IGNORECASE)

_DATE_BODY = (
    r"\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2}[- ][A-Za-z]{3,9}[- ,]{1,3}\d{2,4}"
    r"|\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9} \d{1,2}, \d{4}"
)
_DATE = rf"({_DATE_BODY})"
_AS_ON = re.compile(r"\bas[ \t]{1,3}(?:on|of|at)\b[ \t:,\-]{0,5}" + _DATE, re.IGNORECASE)
# "period from 01-11-2026 to 30-11-2026" / "statement period 01-Nov-2026 - 30-Nov-2026": the END date.
_PERIOD = re.compile(
    r"\b(?:statement[ \t]+(?:date|period)|period)\b[^\n]{0,40}?(?:\bfrom\b[ \t]{1,3})?(?:" + _DATE_BODY + r")"
    r"[ \t]{0,3}(?:\bto\b|-)[ \t]{0,3}" + _DATE,
    re.IGNORECASE,
)

# A broker's funds-and-securities statement (Zerodha's "Weekly Account Statement"): money ledger plus the few shares the
# broker itself holds for the client (unpaid or pledged). It is never the demat holdings, so it is never a snapshot.
# The title markers are strong: only a CAS beats them (it names no weekly statement). The wording markers are weaker:
# a document that also calls itself a holdings statement or a CAS is read as holdings.
_FUNDS_TITLE = re.compile(
    r"\bweekly[ \t]{1,3}account[ \t]{1,3}statement\b|\bretention[ \t]{1,3}statement\b", re.IGNORECASE
)
_FUNDS_WORDS = re.compile(
    r"\bstatement[ \t]{1,3}of[ \t]{1,3}funds\b|\bfunds[ \t]{1,3}(?:and|&)[ \t]{1,3}securities\b", re.IGNORECASE
)
_CAS_MARKER = re.compile(r"\bconsolidated[ \t]{1,3}account[ \t]{1,3}statement\b", re.IGNORECASE)
_HOLDINGS_MARKERS = re.compile(r"\bholdings?[ \t]{1,3}statement\b|\bstatement[ \t]{1,3}of[ \t]{1,3}holdings?\b", re.IGNORECASE)

# Quantity-like header words, highest priority first (matched as substrings of the normalised header).
QTY_PRIORITY = [
    "closingbal", "currentbal", "currbal", "freebal", "quantityavailable", "quantity", "qty", "units", "balance", "holding",
]
COST_TOKENS = [("avg", "price"), ("avg", "cost"), ("average", "price"), ("average", "cost"), ("avg", "buy")]
NAME_TOKENS = ("name", "scheme", "security", "instrument", "description")
_NUMBER = re.compile(r"^\d[\d,]{0,20}(?:\.\d{1,6})?$")
_CURRENCY_MARK = re.compile(r"^(?:rs\.?|inr|₹)", re.IGNORECASE)
_MODIFIERS = {"free", "curr", "curr.", "current", "closing", "opening", "net", "avg", "average", "market"}


@dataclass
class Section:
    identifier: str | None = None
    last4: str | None = None
    broker: str | None = None
    kind: str = "demat"  # demat | folio | statement
    rows: list[ParsedRow] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        if self.kind == "folio":
            return f"Folio {self.identifier}"[:60]
        if self.identifier:
            return f"Demat {'...' + self.last4 if self.last4 else self.identifier}"[:60]
        return "Statement"


@dataclass
class StatementResult:
    sections: list[Section]
    as_of: date | None
    pattern: str | None = None  # name of the password pattern that opened the file (None: not protected)
    password: str | None = None  # the working password; the caller must never log or persist it
    protected: bool = False
    locked: bool = False
    warnings: list[str] = field(default_factory=list)
    client_id: str | None = None  # the broker client ID printed in the statement, if exactly one
    funds_statement: bool = False  # a funds-and-securities statement: set aside, never a holdings snapshot


def _last4(identifier: str | None) -> str | None:
    digits = re.sub(r"\D", "", identifier or "")
    return digits[-4:] if len(digits) >= 4 else None


def _broker_in(text: str) -> str | None:
    low = text.lower()
    return next((b for b in BROKERS if b in low), None)


def _core_marker(line: str) -> tuple[str, str] | None:
    """(kind, identifier) when ``line`` starts a section."""
    folio = _FOLIO.search(line)
    if folio:
        return "folio", folio.group(1)
    if _DEMAT_WORDS.search(line):
        dp = _DP_ID.search(line)
        client = _CLIENT_ID.search(line)
        ident = (dp.group(1) if dp else "") + (client.group(1) if client else "")
        if ident:
            return "demat", ident
    token = _NSDL_16.search(line) or _BO_16.search(line)
    if token:
        return "demat", token.group(0)
    return None


def _broker_near(lines: list[str], index: int) -> str | None:
    """Broker named on the identifier line, else on the (up to 3) lines before it (``DP Name: ...``
    precedes ``BO ID`` in CDSL statements), else on the lines after it. The scan never crosses
    another section's identifier line, so one section's broker is not taken by its neighbour."""
    found = _broker_in(lines[index])
    if found:
        return found
    before = []
    for i in range(index - 1, max(-1, index - 4), -1):
        if _core_marker(lines[i]):
            break
        if ISIN_TEXT.search(lines[i]):
            continue  # a holding row: a stock called "HDFC BANK" is not a broker
        before.append(lines[i])
    found = _broker_in(" ".join(before))
    if found:
        return found
    after = []
    for i in range(index + 1, min(len(lines), index + 4)):
        if _core_marker(lines[i]):
            break
        if ISIN_TEXT.search(lines[i]):
            continue
        after.append(lines[i])
    return _broker_in(" ".join(after))


def _marker(lines: list[str], index: int) -> tuple[str, str, str | None] | None:
    """(kind, identifier, broker) when ``lines[index]`` starts a section."""
    core = _core_marker(lines[index])
    return None if core is None else (core[0], core[1], _broker_near(lines, index))


def _header_columns(header: list[str]) -> dict:
    """Column indexes of a table header row (normalised cells), or {} when it is not a holdings header."""
    isin_col = next((i for i, c in enumerate(header) if "isin" in c), None)
    if isin_col is None:
        return {}
    qty_col = None
    for token in QTY_PRIORITY:
        qty_col = next((i for i, c in enumerate(header) if i != isin_col and token in c), None)
        if qty_col is not None:
            break
    if qty_col is None:
        return {}
    cost_col = next(
        (i for i, c in enumerate(header) if any(a in c and b in c for a, b in COST_TOKENS)), None
    )
    name_col = next((i for i, c in enumerate(header) if i != isin_col and any(t in c for t in NAME_TOKENS)), None)
    return {"isin": isin_col, "qty": qty_col, "cost": cost_col, "name": name_col}


def _make_row(isin: str, name: str, qty_raw, cost_raw, section_name: str, warnings: list[str]) -> ParsedRow | None:
    if ISIN_IN.match(isin):
        pass
    else:
        warnings.append(f"{isin}: non-Indian ISIN accepted")
    qty = _to_decimal(qty_raw)
    if qty is None:
        warnings.append(f"{isin}: unreadable quantity, row skipped")
        return None
    if qty == 0:
        return None
    if qty < 0 or qty >= MAX_QTY:
        warnings.append(f"{isin}: quantity out of range, row skipped")
        return None
    cost = None
    if cost_raw not in (None, ""):
        cost = _to_decimal(cost_raw)
        if cost is None or cost < 0 or cost >= MAX_COST:
            warnings.append(f"{isin}: unreadable average cost, left blank")
            cost = None
    name = (name or "").strip() or isin
    return ParsedRow(
        isin=isin,
        symbol=name[:100],
        name=name[:255],
        asset_class=classify(isin, name, section_name),
        quantity=qty.quantize(QTY_QUANT, rounding=ROUND_HALF_UP),
        avg_cost=None if cost is None else cost.quantize(COST_QUANT, rounding=ROUND_HALF_UP),
    )


def _table_rows(table: list[list], warnings: list[str]) -> list[ParsedRow] | None:
    """Rows of one extracted table, or None when it is not a holdings table."""
    cells = [[("" if c is None else str(c).strip()) for c in row] for row in table[:5000]]
    header_pos, cols = None, {}
    for i, row in enumerate(cells[:10]):
        cols = _header_columns([_norm(c) for c in row])
        if cols:
            header_pos = i
            break
    if header_pos is None:
        return None
    out: list[ParsedRow] = []
    for row in cells[header_pos + 1 :]:
        def cell(col):
            return row[col] if col is not None and col < len(row) else ""

        match = ISIN_TEXT.search(re.sub(r"\s+", "", cell(cols["isin"])).upper())
        if match is None:
            continue
        name = " ".join(cell(cols["name"]).split()) if cols["name"] is not None else ""
        parsed = _make_row(match.group(0), name, cell(cols["qty"]), cell(cols["cost"]), "table", warnings)
        if parsed is not None:
            out.append(parsed)
    return out


_NAME_WORDS = {"security", "scheme", "name", "instrument", "description", "company", "fund", "stock", "symbol", "isin"}


def _qty_column_after_isin(header_line: str) -> tuple[int, int] | None:
    """(ordinal of the quantity column, number of numeric columns) among the labels that follow the
    ISIN and the name/security label in a header text line. Multi-word labels (``Curr. Bal``,
    ``Free Bal``, ``Market Price``) are merged by their modifier words."""
    tokens = header_line.split()
    pos = next((i for i, t in enumerate(tokens) if t.lower().strip(".:") == "isin"), None)
    if pos is None:
        return None
    rest = tokens[pos + 1 :]
    while rest and rest[0].lower().strip(".:") in _NAME_WORDS:  # the text label(s) hold no number
        rest = rest[1:]
    columns: list[str] = []
    pending = ""
    for token in rest:
        if token.lower() in _MODIFIERS:
            pending += token.lower()
            continue
        columns.append(_norm(pending + token))
        pending = ""
    if pending:
        columns.append(_norm(pending))
    for priority in QTY_PRIORITY:
        for i, col in enumerate(columns):
            if priority in col:
                return i, len(columns)
    return None


def _numbers_after(tail: str) -> list[Decimal]:
    """Plain number tokens: not a date, not a currency amount marked with a rupee sign / Rs / INR."""
    out: list[Decimal] = []
    previous_is_currency = False
    for token in tail.split()[:60]:
        is_mark = bool(_CURRENCY_MARK.match(token))
        if is_mark:
            previous_is_currency = not re.search(r"\d", token)  # "Rs." alone marks the NEXT token; "Rs100" is itself an amount
            continue
        if previous_is_currency:
            previous_is_currency = False
            continue
        previous_is_currency = False
        if _NUMBER.match(token):
            value = _to_decimal(token)
            if value is not None:
                out.append(value)
    return out


def _line_row(line: str, header: tuple[int, int] | None, warnings: list[str]) -> ParsedRow | None:
    match = ISIN_TEXT.search(line)
    if match is None:
        return None
    isin = match.group(0)
    name = line[: match.start()].strip()
    tail = line[match.end() :]
    if not name:  # ISIN first (CDSL layout): the name follows it, up to the first number
        words = tail.split()
        n = next((i for i, w in enumerate(words) if _NUMBER.match(w) or _CURRENCY_MARK.match(w)), len(words))
        name = " ".join(words[:n])
        tail = " ".join(words[n:])
    numbers = _numbers_after(tail)
    if not numbers:
        warnings.append(f"{isin}: no quantity found, row skipped")
        return None
    if header is not None and len(numbers) >= 2 and len(numbers) == header[1]:
        qty = numbers[header[0]]
    else:  # no header, or the counts disagree: the first number, flagged
        qty = numbers[0]
        warnings.append("quantity_guessed")
    return _make_row(isin, name, str(qty), None, "text", warnings)


def _is_header_line(line: str) -> bool:
    low = line.lower()
    return "isin" in low and ISIN_TEXT.search(line) is None and _qty_column_after_isin(line) is not None


def is_funds_statement(text: str) -> bool:
    """True when ``text`` (the first pages) names a funds-and-securities statement and not a CAS or a holdings statement."""
    head = text[:20_000]
    if _CAS_MARKER.search(head):
        return False
    if _FUNDS_TITLE.search(head):
        return True
    return _FUNDS_WORDS.search(head) is not None and _HOLDINGS_MARKERS.search(head) is None


def parse_as_of(text: str, today: date | None = None) -> date | None:
    """The statement date from ``as on|as of|as at <date>`` or ``statement date/period ... to <date>``."""
    today = today or date.today()
    for pattern in (_PERIOD, _AS_ON):
        for match in pattern.finditer(text[:200_000]):
            raw = " ".join(match.group(1).replace(",", ", ").split()).replace(" ,", ",")
            for candidate in (raw, raw.replace(",", "")):
                parsed = parse_sms_date(candidate)
                if parsed is not None and date(2000, 1, 1) <= parsed <= today:
                    return parsed
    return None


class _Collector:
    def __init__(self) -> None:
        self.sections: dict[str, Section] = {}
        self.order: list[str] = []
        self.current: Section | None = None
        self.total = 0
        self.capped = False

    def start(self, kind: str, identifier: str | None, broker: str | None) -> None:
        key = f"{kind}:{identifier or ''}"
        section = self.sections.get(key)
        if section is None:
            section = Section(identifier=identifier, last4=_last4(identifier), broker=broker, kind=kind)
            self.sections[key] = section
            self.order.append(key)
        elif broker and not section.broker:
            section.broker = broker
        self.current = section

    def add(self, rows: list[ParsedRow], warnings: list[str]) -> None:
        if self.current is None:
            self.start("statement", None, None)
        assert self.current is not None
        for row in rows:
            if self.total >= MAX_ROWS:
                self.capped = True
                break
            self.current.rows.append(row)
            self.total += 1
        self.current.warnings.extend(warnings)


def parse_statement_pdf(path: str, candidates: list[tuple[str, str]], today: date | None = None) -> StatementResult:
    """Blocking (run via asyncio.to_thread). Opens ``path`` trying ``candidates`` in order when
    it is encrypted. Returns ``locked=True`` when none works. A corrupt file raises."""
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
            result = _parse_open_pdf(pdf, today)
        result.protected = protected
        if protected:
            result.pattern, result.password = pattern, password
        return result
    return StatementResult(sections=[], as_of=None, protected=True, locked=True)


def _parse_open_pdf(pdf, today: date | None) -> StatementResult:
    collector = _Collector()
    all_text: list[str] = []
    notes: list[str] = []
    header: tuple[int, int] | None = None
    pages = pdf.pages
    if len(pages) > MAX_PAGES:
        notes.append("page_cap_reached")
    for page in pages[:MAX_PAGES]:
        if collector.total >= MAX_ROWS:
            break
        line_dicts = page.extract_text_lines() or []
        lines = [d["text"] for d in line_dicts]
        all_text.extend(lines)
        events: list[tuple[float, int, str, object]] = []  # (top, order, kind, payload)
        for i, line_dict in enumerate(line_dicts):
            top = float(line_dict.get("top", 0))
            marker = _marker(lines, i)
            if marker:
                events.append((top, 0, "marker", marker))
        table_hit = False
        for table in page.find_tables():
            warnings: list[str] = []
            rows = _table_rows(table.extract(), warnings)
            if rows is None:
                continue
            table_hit = True
            events.append((float(table.bbox[1]), 1, "table", (rows, warnings)))
        if not table_hit:
            for i, line_dict in enumerate(line_dicts):
                top = float(line_dict.get("top", 0))
                if _is_header_line(lines[i]):
                    events.append((top, 0.5, "header", _qty_column_after_isin(lines[i])))
                elif ISIN_TEXT.search(lines[i]):
                    events.append((float(line_dict.get("top", 0)), 2, "line", lines[i]))
        events.sort(key=lambda e: (e[0], e[1]))
        for _, _, kind, payload in events:
            if kind == "header":
                header = payload  # type: ignore[assignment]
            elif kind == "marker":
                header = None  # a new section brings its own header; never reuse the previous one
                collector.start(*payload)  # type: ignore[misc]
            elif kind == "table":
                collector.add(*payload)  # type: ignore[misc]
            else:
                warnings = []
                row = _line_row(payload, header, warnings)  # type: ignore[arg-type]
                collector.add([row] if row else [], warnings)
    if collector.capped:
        notes.append("row_cap_reached")
    if is_funds_statement("\n".join(all_text[:300])):
        return StatementResult(sections=[], as_of=None, funds_statement=True)
    as_of = parse_as_of("\n".join(all_text), today)

    sections: list[Section] = []
    for key in collector.order:
        section = collector.sections[key]
        section.rows = merge_duplicates(section.rows, section.warnings)
        if section.rows:
            sections.append(section)
    if not sections:
        empty = Section(kind="statement")
        empty.warnings.append("no_holdings_found")
        sections = [empty]
    for section in sections:
        section.warnings = list(dict.fromkeys([*section.warnings, *notes]))[:200]
    return StatementResult(
        sections=sections, as_of=as_of, warnings=notes, client_id=find_client_id([[line] for line in all_text])
    )
