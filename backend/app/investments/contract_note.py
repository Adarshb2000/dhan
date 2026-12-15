"""E-contract note (broker PDF) parser. No LLM, no DB, no FastAPI.

A contract note lists one trading day's trades. This reads the note's trade date, contract note number, client code
(UCC) and the equity delivery trades: security (ISIN or symbol), buy or sell, quantity and net rate. Buys and sells of
one security on the day net out (intraday): only the net delivery quantity is kept. Futures, options, currency and
commodity trades are ignored.

The file is untrusted. Everything is linear: bounded quantifiers, per-line work, hard caps on pages, lines and rows.
No real Zerodha sample exists, so the reader is built to tolerate the typical layout rather than one exact one:

- the trade table header may be one line or wrap over up to three lines; its labels are placed by their x position, so
  the column order does not matter (quantity before or after the buy/sell column, net rate anywhere);
- a row is any line with a standalone buy/sell token (B, S, Buy, Sell) followed by numbers; a security is an ISIN, or a
  symbol (with or without a "-EQ" style suffix and "SYMBOL / ISIN" form) before that token;
- a row that cannot be tied to the header still reads (first number after the side is the quantity, the first rate after
  it the price) and is flagged ``columns_guessed``.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.ai.sms_parser import parse_sms_date
from app.investments.parsing import COST_QUANT, MAX_COST, MAX_QTY, QTY_QUANT, KITE_SUFFIX

logger = logging.getLogger(__name__)

MAX_PAGES = 30
MAX_LINES_PER_PAGE = 400
MAX_RAW_TRADES = 1000
MAX_SECURITIES = 300
MAX_TOKENS = 60
HEADER_LINES = 3

ISIN_TEXT = re.compile(r"\b[A-Z]{2}[A-Z0-9]{9}[0-9]\b")
_DATE_BODY = (
    r"\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2}[- ][A-Za-z]{3,9}[- ,]{1,3}\d{2,4}"
    r"|\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9} \d{1,2}, \d{4}"
)
_TRADE_DATE = re.compile(r"\bTrade[ \t]{1,3}Date\b[ \t]{0,3}[:\-]?[ \t]{0,3}(" + _DATE_BODY + ")", re.IGNORECASE)
_NOTE_LABEL = r"Contract[ \t]{1,3}Note[ \t]{1,3}(?:No\.?|Number|Num)[ \t]{0,3}[:\-]?[ \t]{0,3}"
_NOTE_NO = re.compile(r"\b" + _NOTE_LABEL + r"([A-Za-z0-9][A-Za-z0-9/\-_]{2,50})", re.IGNORECASE)
_NOTE_NO_ALONE = re.compile(r"\b" + _NOTE_LABEL + "$", re.IGNORECASE)
_CLIENT = re.compile(
    r"\b(?:UCC|Client[ \t]{1,3}(?:Code|ID)|Trading[ \t]{1,3}Code)\b(?:[ \t]{0,3}[/(][ \t]{0,3}(?:UCC|Client[ \t]{1,3}(?:Code|ID))\)?)?"
    r"[ \t]{0,3}[:\-]?[ \t]{0,3}([A-Za-z0-9]{3,20})\b",
    re.IGNORECASE,
)
_CLIENT_ALONE = re.compile(r"\b(?:UCC|Client[ \t]{1,3}(?:Code|ID)|Trading[ \t]{1,3}Code)\b[^\n]{0,30}[:\-]?[ \t]{0,3}$", re.IGNORECASE)

_SIDE = re.compile(r"^(?:B|S|BUY|SELL|BUY\(B\)|SELL\(S\)|\(B\)|\(S\))$", re.IGNORECASE)
_NUMBER = re.compile(r"^-?\d[\d,]{0,18}(?:\.\d{1,6})?$")
_TIME = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")
_SYMBOL = re.compile(r"^[A-Za-z0-9&\-_.]{1,30}$")
_SYMBOL_FUTURE = re.compile(r"^[A-Z&\-]{1,20}\d{2}[A-Z0-9]{2,3}\d{0,6}(?:FUT|CE|PE)$")
_DERIVATIVE_WORDS = {"FUT", "CE", "PE", "OPTIDX", "FUTIDX", "OPTSTK", "FUTSTK", "OPTCUR", "FUTCUR", "FUTCOM", "OPTFUT"}
_EQUITY_SUFFIX = re.compile(r"-(?:EQ|BE|BZ|SM|ST|IL|GB|GS|E1|N\d|W\d)$", re.IGNORECASE)

_HEADER_HINT = re.compile(r"quantity|qty", re.IGNORECASE)
_LABELS = re.compile(
    r"(?P<side>buy[ \t]{0,3}\(?b?\)?[ \t]{0,3}/[ \t]{0,3}sell|b[ \t]{0,2}/[ \t]{0,2}s\b|buy[ \t]{0,3}/[ \t]{0,3}sell|\bbuy\b|\bsell\b)"
    r"|(?P<qty>quantity|\bqty\b)"
    r"|(?P<close>closing(?:[ \t]{1,3}(?:rate|price))?)"
    r"|(?P<net>net[ \t]{1,3}(?:rate|price)|\bnet\b(?![ \t]{1,3}total))"
    r"|(?P<brk>brokerage)"
    r"|(?P<total>net[ \t]{1,3}total)"
    r"|(?P<gross>gross|trade[ \t]{1,3}price|\brate\b|\bprice\b)",
    re.IGNORECASE,
)
_GENERAL_HEADING_OTHER = re.compile(
    r"\b(?:futures?|options?|derivatives?|f[ \t]{0,2}&[ \t]{0,2}o|currency|commodit(?:y|ies)|mcx|fno)\b", re.IGNORECASE
)
_GENERAL_HEADING_EQUITY = re.compile(r"\b(?:equity|cash[ \t]{1,3}market|capital[ \t]{1,3}market|delivery)\b", re.IGNORECASE)

NUMERIC_KINDS = ("qty", "gross", "brk", "net", "close", "total")


@dataclass
class NoteTrade:
    symbol: str
    isin: str | None
    name: str
    side: str  # buy | sell
    quantity: Decimal
    price: Decimal  # per unit, net rate as the note shows it


@dataclass
class ContractNote:
    trade_date: date | None = None
    note_no: str | None = None
    client_code: str | None = None
    broker: str | None = None
    trades: list[NoteTrade] = field(default_factory=list)  # netted
    raw_rows: int = 0
    ignored_rows: int = 0  # futures, options, currency, commodity
    warnings: list[str] = field(default_factory=list)
    pattern: str | None = None
    password: str | None = None  # the working password; the caller must never log or persist it
    protected: bool = False
    locked: bool = False

    @property
    def readable(self) -> bool:
        """A contract note we can book: a date and at least one equity trade."""
        return self.trade_date is not None and bool(self.trades)

    @property
    def recognised(self) -> bool:
        """The file looks like a contract note at all."""
        return bool(self.note_no) or bool(self.trades)


@dataclass
class _Line:
    text: str
    x0: float
    x1: float
    chars: list

    def x_at(self, index: int) -> float:
        if len(self.chars) == len(self.text) and 0 <= index < len(self.chars):
            return float(self.chars[index].get("x0", self.x0))
        n = max(len(self.text), 1)
        return self.x0 + (self.x1 - self.x0) * min(index, n) / n


@dataclass
class _Column:
    """Where a trade row's numbers sit relative to the buy/sell token: kinds in left to right order."""

    before: list[str]
    after: list[str]


def _decimal(token: str) -> Decimal | None:
    if not _NUMBER.match(token):
        return None
    try:
        return Decimal(token.replace(",", ""))
    except Exception:  # noqa: BLE001 - InvalidOperation
        return None


def _is_long_number(token: str) -> bool:
    """An order or trade number: nine or more digits with no decimal point."""
    digits = token.replace(",", "")
    return digits.isdigit() and len(digits) >= 9


def _header_columns(lines: list[_Line], start: int) -> _Column | None:
    """Labels of the trade table header that starts at ``lines[start]``, placed by x position. The header may wrap
    over up to HEADER_LINES lines; labels within a few points of an earlier label (the wrapped second half of the
    same title) are folded into it."""
    if not _HEADER_HINT.search(lines[start].text):
        return None
    # The title row may start one line earlier (no digits: a trade row is never taken for a title).
    first = start - 1 if start > 0 and not any(c.isdigit() for c in lines[start - 1].text) else start
    found: list[tuple[float, str]] = []
    for line in lines[first : first + HEADER_LINES]:
        for match in _LABELS.finditer(line.text[:600]):
            kind = match.lastgroup
            if kind is None:
                continue
            x = line.x_at(match.start())
            found.append((x, kind))
    found.sort(key=lambda item: item[0])
    ordered: list[tuple[float, str]] = []
    for x, kind in found:
        if ordered and (kind == ordered[-1][1] or abs(x - ordered[-1][0]) < 12):
            continue
        ordered.append((x, kind))
    kinds = [k for _, k in ordered]
    if "qty" not in kinds or not any(k in kinds for k in ("net", "gross")):
        return None
    side_pos = kinds.index("side") if "side" in kinds else None
    if side_pos is None:
        return _Column(before=[], after=[k for k in kinds if k in NUMERIC_KINDS])
    return _Column(
        before=[k for k in kinds[:side_pos] if k in NUMERIC_KINDS],
        after=[k for k in kinds[side_pos + 1 :] if k in NUMERIC_KINDS],
    )


def _security(before: list[str], line: str) -> tuple[str, str | None, str] | None:
    """(symbol, isin, name) from the tokens before the buy/sell token, or None."""
    isin_match = ISIN_TEXT.search(line)
    isin = isin_match.group(0) if isin_match else None
    words: list[str] = []
    last_run: list[str] = []
    for token in before:
        if _TIME.match(token) or _is_long_number(token) or _decimal(token) is not None:
            if words:
                last_run = words  # order no, times and trade no come first; a quantity may follow the security
            words = []
            continue
        words.append(token)
    words = [w for w in (words or last_run) if w not in ("/", "-", "|")]
    if not words:
        return None
    joined = " ".join(words)
    symbol_token = next((w for w in words if w != isin and not ISIN_TEXT.fullmatch(w)), "")
    for part in re.split(r"[/|]", symbol_token)[:3]:
        part = part.strip()
        if part and not ISIN_TEXT.fullmatch(part):
            symbol_token = part
            break
    symbol = _EQUITY_SUFFIX.sub("", symbol_token).strip("-/ ")
    symbol = KITE_SUFFIX.sub("", symbol.upper()) if symbol else ""
    if not symbol and isin:
        symbol = isin
    if not symbol or not _SYMBOL.match(symbol):
        return None
    name = " ".join(joined.split())[:255]
    return symbol[:100], isin, name


def _is_derivative(words: list[str]) -> bool:
    for token in words:
        upper = token.upper()
        if upper in _DERIVATIVE_WORDS or _SYMBOL_FUTURE.match(upper):
            return True
    return False


def _row(line: str, column: _Column | None, warnings: list[str]) -> tuple[str, NoteTrade | None] | None:
    """("equity" | "other", trade) when ``line`` is a trade row, else None. A derivative returns ("other", None)."""
    tokens = line.split()[:MAX_TOKENS]
    side_idx = next((i for i, t in enumerate(tokens) if i >= 1 and _SIDE.match(t)), None)
    if side_idx is None:
        return None
    before, after = tokens[:side_idx], tokens[side_idx + 1 :]
    after_numbers = [d for t in after if not _TIME.match(t) and (d := _decimal(t)) is not None]
    if len(after_numbers) < 2:
        return None
    if column is None and ISIN_TEXT.search(line) is None:
        return None  # no header and no ISIN: too loose to call it a trade
    security = _security(before, line)
    if security is None:
        return None
    symbol, isin, name = security
    if _is_derivative(before):
        return "other", None
    side = "buy" if tokens[side_idx].upper().startswith("B") or tokens[side_idx].upper() == "(B)" else "sell"
    values: dict[str, Decimal] = {}
    if column is not None and column.after:
        kinds = column.after[: len(after_numbers)]
        for kind, number in zip(kinds, after_numbers):
            values.setdefault(kind, number)
        if len(after_numbers) != len(column.after):
            warnings.append("columns_guessed")
        before_numbers = [
            d for t in before if not _TIME.match(t) and not _is_long_number(t) and not ISIN_TEXT.fullmatch(t) and (d := _decimal(t)) is not None
        ]
        for kind, number in zip(column.before, before_numbers[-len(column.before) :] if column.before else []):
            values.setdefault(kind, number)
    qty = values.get("qty")
    price = values.get("net") or values.get("gross")
    if qty is None or price is None:
        warnings.append("columns_guessed")
        rest = list(after_numbers)
        if qty is None:
            qty = rest.pop(0)
        elif qty in rest:
            rest.remove(qty)
        if price is None:
            price = next((n for n in rest if n > 0), None)
    if price is None or qty is None:
        return None
    if qty <= 0 or qty >= MAX_QTY or price <= 0 or price >= MAX_COST:
        warnings.append(f"{symbol}: quantity or rate out of range, row skipped")
        return None
    return "equity", NoteTrade(
        symbol=symbol,
        isin=isin,
        name=name,
        side=side,
        quantity=qty.quantize(QTY_QUANT, rounding=ROUND_HALF_UP),
        price=price.quantize(COST_QUANT, rounding=ROUND_HALF_UP),
    )


def net_trades(raw: list[NoteTrade], warnings: list[str]) -> list[NoteTrade]:
    """One trade per security: buys and sells of the day net out (intraday), the rest is the delivery trade."""
    book: dict[str, dict] = {}
    order: list[str] = []
    for trade in raw:
        key = trade.isin or f"sym:{trade.symbol}"
        entry = book.get(key)
        if entry is None:
            if len(book) >= MAX_SECURITIES:
                warnings.append("security_cap_reached")
                continue
            entry = book[key] = {
                "symbol": trade.symbol, "isin": trade.isin, "name": trade.name,
                "buy_q": Decimal(0), "buy_v": Decimal(0), "sell_q": Decimal(0), "sell_v": Decimal(0),
            }
            order.append(key)
        if trade.isin and not entry["isin"]:
            entry["isin"] = trade.isin
        prefix = "buy" if trade.side == "buy" else "sell"
        entry[f"{prefix}_q"] += trade.quantity
        entry[f"{prefix}_v"] += trade.quantity * trade.price
    out: list[NoteTrade] = []
    for key in order:
        e = book[key]
        net = e["buy_q"] - e["sell_q"]
        if net == 0:
            warnings.append(f"{e['symbol']}: bought and sold the same day, nothing to change")
            continue
        side, qty, value = ("buy", e["buy_q"], e["buy_v"]) if net > 0 else ("sell", e["sell_q"], e["sell_v"])
        price = (value / qty).quantize(COST_QUANT, rounding=ROUND_HALF_UP)
        if e["buy_q"] and e["sell_q"]:
            warnings.append(f"{e['symbol']}: part bought and sold the same day; only the net {abs(net)} counts")
        out.append(
            NoteTrade(
                symbol=e["symbol"], isin=e["isin"], name=e["name"], side=side,
                quantity=abs(net).quantize(QTY_QUANT, rounding=ROUND_HALF_UP), price=price,
            )
        )
    return out


def _header_fields(lines: list[_Line], note: ContractNote, today: date) -> None:
    for i, line in enumerate(lines):
        text = line.text[:400]
        if note.trade_date is None:
            m = _TRADE_DATE.search(text)
            if m:
                raw = " ".join(m.group(1).replace(",", ", ").split()).replace(" ,", ",")
                parsed = parse_sms_date(raw) or parse_sms_date(raw.replace(",", ""))
                if parsed is not None and date(2000, 1, 1) <= parsed <= today:
                    note.trade_date = parsed
        if note.note_no is None:
            m = _NOTE_NO.search(text)
            value = m.group(1) if m else None
            if value is None and _NOTE_NO_ALONE.search(text) and i + 1 < len(lines):
                nxt = lines[i + 1].text.split()
                value = nxt[0] if nxt else None
            if value and any(c.isdigit() for c in value):
                note.note_no = value[:60]
        if note.client_code is None:
            m = _CLIENT.search(text)
            value = m.group(1) if m else None
            if value is None and _CLIENT_ALONE.search(text) and i + 1 < len(lines):
                nxt = lines[i + 1].text.split()
                value = nxt[0] if nxt else None
            if value and any(c.isdigit() for c in value) and 3 <= len(value) <= 20 and value.isalnum():
                note.client_code = value.upper()


def _read_lines(pdf) -> tuple[list[_Line], list[str]]:
    notes: list[str] = []
    lines: list[_Line] = []
    pages = pdf.pages
    if len(pages) > MAX_PAGES:
        notes.append("page_cap_reached")
    for page in pages[:MAX_PAGES]:
        raw = page.extract_text_lines() or []
        if len(raw) > MAX_LINES_PER_PAGE:
            notes.append("line_cap_reached")
        for d in raw[:MAX_LINES_PER_PAGE]:
            lines.append(
                _Line(
                    text=str(d.get("text", ""))[:1000],
                    x0=float(d.get("x0", 0)),
                    x1=float(d.get("x1", 0)),
                    chars=list(d.get("chars") or []),
                )
            )
    return lines, notes


def parse_open(lines: list[_Line], notes: list[str], today: date | None = None) -> ContractNote:
    today = today or date.today()
    note = ContractNote(warnings=list(notes))
    _header_fields(lines, note, today)
    full = " ".join(line.text for line in lines[:60]).lower()
    note.broker = next(
        (b for b in ("zerodha", "groww", "upstox", "angel", "icici", "hdfc", "kotak") if b in full), None
    )
    raw: list[NoteTrade] = []
    column: _Column | None = None
    segment = "equity"
    for i, line in enumerate(lines):
        if len(raw) >= MAX_RAW_TRADES:
            note.warnings.append("row_cap_reached")
            break
        header = _header_columns(lines, i)
        if header is not None:
            column = header
            continue
        parsed = _row(line.text, column, note.warnings)
        if parsed is None:
            low = line.text
            if len(low) <= 100 and not any(_SIDE.match(t) for t in low.split()[:MAX_TOKENS]):
                if _GENERAL_HEADING_OTHER.search(low):
                    segment = "other"
                elif _GENERAL_HEADING_EQUITY.search(low):
                    segment = "equity"
            continue
        kind, trade = parsed
        note.raw_rows += 1
        if kind == "other" or segment == "other" or trade is None:
            note.ignored_rows += 1
            continue
        raw.append(trade)
    note.trades = net_trades(raw, note.warnings)
    note.warnings = list(dict.fromkeys(note.warnings))[:100]
    return note


def parse_contract_note_pdf(path: str, candidates: list[tuple[str, str]], today: date | None = None) -> ContractNote:
    """Blocking (run via asyncio.to_thread). Opens ``path`` trying ``candidates`` in order when it is encrypted.
    ``locked=True`` when none works. A corrupt file raises."""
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
            lines, notes = _read_lines(pdf)
        note = parse_open(lines, notes, today)
        note.protected = protected
        if protected:
            note.pattern, note.password = pattern, password
        return note
    return ContractNote(protected=True, locked=True)
