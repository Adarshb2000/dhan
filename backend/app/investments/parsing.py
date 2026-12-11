"""Holdings file parsing (XLSX / CSV). Pure functions: no DB, no FastAPI.

Files are untrusted. Nothing is evaluated: XLSX is read with openpyxl
read-only + data_only (cached values), and any file that contains formulas,
macros, or encryption is rejected.
"""

import csv
import io
import logging
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_ROWS = 10_000

ISIN_IN = re.compile(r"^IN[A-Z0-9]{9}[0-9]$")
ISIN_ANY = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
ETF_NAME = re.compile(r"ETF\b|BEES")

QTY_QUANT = Decimal("0.000001")
COST_QUANT = Decimal("0.0001")
MAX_QTY = Decimal("100000000000000")  # Numeric(20,6) holds < 1e14
MAX_COST = Decimal("100000000000000")  # Numeric(18,4) holds < 1e14

ISIN_HEADERS = ["isin", "isincode", "isinno", "isinnumber"]
SYMBOL_HEADERS = [
    "symbol",
    "instrument",
    "tradingsymbol",
    "scrip",
    "scripname",
    "stock",
    "security",
    "securityname",
    "tickersymbol",
]
NAME_HEADERS = ["stockname", "schemename", "name"]
# Order is the pick order: the total, else what is available. Pledged / T1 / collateral columns are never aliases.
QTY_HEADERS = [
    "totalquantity",
    "quantityavailable",
    "quantityheld",
    "holdingqty",
    "quantity",
    "qty",
    "units",
    "freequantity",
    "balance",
]
COST_HEADERS = [
    "averageprice",
    "avgcost",
    "averagecost",
    "avgprice",
    "averagebuyprice",
    "avgbuyprice",
    "averagecostprice",
    "buyavg",
    "buyprice",
]
KITE_HEADERS = {"instrument", "qty", "avgcost", "ltp", "curval"}
HEADER_SCAN_ROWS = 50
# Kite adds the NSE series to some symbols ("-BE"); the bhavcopy symbol has none.
KITE_SUFFIX = re.compile(r"-(?:BE|BZ|BL|BT|SM|ST|IL|GB|GS|E1|N\d|W\d)$")


class ParseError(Exception):
    """The file is unusable (mapped to 422)."""


@dataclass
class ParsedRow:
    isin: str
    symbol: str
    name: str
    asset_class: str
    quantity: Decimal
    avg_cost: Decimal | None

    def as_json(self) -> dict:
        return {
            "isin": self.isin,
            "symbol": self.symbol,
            "name": self.name,
            "asset_class": self.asset_class,
            "quantity": str(self.quantity),
            "avg_cost": None if self.avg_cost is None else str(self.avg_cost),
        }


@dataclass
class PendingRow:
    """A holding with no ISIN column: resolved later from the symbol maps."""

    label: str
    symbol: str
    name: str
    sheet: str
    quantity: Decimal
    avg_cost: Decimal | None


@dataclass
class SymbolMaps:
    """nse: bhavcopy symbol -> (isin, instrument name). amfi: normalised scheme name -> isin."""

    nse: dict[str, tuple[str, str]] = field(default_factory=dict)
    amfi: dict[str, str] = field(default_factory=dict)
    nse_ok: bool = True
    amfi_ok: bool = True


@dataclass
class ParseResult:
    source: str
    rows: list[ParsedRow]
    warnings: list[str] = field(default_factory=list)
    client_id: str | None = None  # the broker client ID named in the file, if exactly one
    unresolved: list["PendingRow"] = field(default_factory=list)  # symbols no list could place


@dataclass
class SheetRows:
    name: str
    rows: list[ParsedRow]
    pending: list[PendingRow]


@dataclass
class RawParse:
    """Stage one: rows with an ISIN are final, pending rows still need a symbol lookup."""

    source: str
    sheets: list[SheetRows]
    warnings: list[str]
    client_id: str | None = None

    @property
    def pending(self) -> list[PendingRow]:
        return [p for sheet in self.sheets for p in sheet.pending]


def _norm(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower()) if value is not None else ""


def _cell_text(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _to_decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def classify(isin: str, name: str, sheet: str) -> str:
    upper = f"{name}".upper()
    if ETF_NAME.search(upper) or "ETF" in sheet.upper():
        return "etf"
    if isin.startswith("INF"):
        return "mutual_fund"
    return "equity"


def _pick(header_index: dict[str, int], candidates: list[str]) -> int | None:
    for candidate in candidates:
        if candidate in header_index:
            return header_index[candidate]
    return None


def _check_formula_text(value) -> None:
    if isinstance(value, str) and value.lstrip().startswith("="):
        raise ParseError("The file contains formulas, which are not accepted. Export values only.")


FORMULA_MSG = "The workbook contains formulas, which are not accepted. Export values only."
_CLIENT_ID_TEXT = re.compile(r"\bclient\s*(?:id|code)\b\s*[:\-]?\s*([A-Za-z0-9]{4,16})\b", re.IGNORECASE)


def _client_id_value(value: str) -> str | None:
    """4 to 16 letters or digits with at least one digit (a real ID, not a word)."""
    ok = 4 <= len(value) <= 16 and value.isascii() and value.isalnum() and any(c.isdigit() for c in value)
    return value.upper() if ok else None


def find_client_id(rows: list[list]) -> str | None:
    """A broker client ID named in the first rows ("Client ID" cell then its value, or "Client ID: AB1234"
    in one cell). Upper case; None unless exactly one distinct value is found."""
    found: set[str] = set()
    for row in rows[:HEADER_SCAN_ROWS]:
        cells = [_cell_text(c) for c in row]
        for i, text in enumerate(cells):
            if _norm(text) in ("clientid", "clientcode"):
                value = _client_id_value(next((c for c in cells[i + 1 :] if c), ""))
                if value:
                    found.add(value)
            elif (m := _CLIENT_ID_TEXT.search(text)) and (value := _client_id_value(m.group(1))):
                found.add(value)
    return found.pop() if len(found) == 1 else None


def _find_header(rows: list[list]) -> tuple[int, dict[str, int]] | None:
    """First row (of the first 50) with a quantity column and an ISIN, symbol or name column."""
    for i, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        index: dict[str, int] = {}
        for col, cell in enumerate(row):
            key = _norm(cell)
            if key and key not in index:
                index[key] = col
        if _pick(index, QTY_HEADERS) is None:
            continue
        if any(_pick(index, group) is not None for group in (ISIN_HEADERS, SYMBOL_HEADERS, NAME_HEADERS)):
            return i, index
    return None


def _parse_table(
    sheet_name: str,
    rows: list[list],
    warnings: list[str],
    pending: list[PendingRow],
    formulas: frozenset | set = frozenset(),
) -> tuple[list[ParsedRow], bool]:
    """Returns (rows with an ISIN, header_found). Rows without an ISIN column go to ``pending``."""
    found = _find_header(rows)
    if found is None:
        for row in rows[:HEADER_SCAN_ROWS]:
            if any(_norm(cell) in ISIN_HEADERS for cell in row):
                warnings.append(f"{sheet_name}: no quantity column found, sheet skipped")
                return [], True
        return [], False
    header_pos, header_index = found
    if any((header_pos, c) in formulas for c in range(len(rows[header_pos]))):
        raise ParseError(FORMULA_MSG)
    isin_col = _pick(header_index, ISIN_HEADERS)
    qty_col = _pick(header_index, QTY_HEADERS)
    cost_col = _pick(header_index, COST_HEADERS)
    symbol_col = _pick(header_index, SYMBOL_HEADERS)
    name_col = _pick(header_index, NAME_HEADERS)
    key_col = isin_col if isin_col is not None else (symbol_col if symbol_col is not None else name_col)

    def cell(row: list, col: int | None):
        return row[col] if col is not None and col < len(row) else None

    out: list[ParsedRow] = []
    used_cols = [c for c in (key_col, qty_col, cost_col, symbol_col, name_col) if c is not None]
    for pos in range(header_pos + 1, len(rows)):
        row = rows[pos]
        raw_key = _cell_text(cell(row, key_col))
        if not raw_key:
            break  # table ends at the first blank ISIN (or symbol) cell
        # A formula only matters where the import reads: the header and these columns. Elsewhere the
        # cached value is ignored, so a summary column of formulas does not sink the file.
        for c in used_cols:
            if (pos, c) in formulas:
                raise ParseError(FORMULA_MSG)
            _check_formula_text(cell(row, c))
        symbol = _cell_text(cell(row, symbol_col))
        name = _cell_text(cell(row, name_col))
        if isin_col is not None:
            isin = re.sub(r"\s+", "", raw_key).upper()
            label = isin
            if ISIN_IN.match(isin):
                pass
            elif ISIN_ANY.match(isin):
                warnings.append(f"{isin}: non-Indian ISIN accepted")
            else:
                warnings.append(f"{raw_key[:20]}: invalid ISIN, row skipped")
                continue
        else:
            isin = ""
            label = raw_key[:60]
        qty = _to_decimal(cell(row, qty_col))
        if qty is None:
            warnings.append(f"{label}: unreadable quantity, row skipped")
            continue
        if qty == 0:
            continue
        if qty < 0 or qty >= MAX_QTY:
            warnings.append(f"{label}: quantity out of range, row skipped")
            continue
        cost = None
        raw_cost = cell(row, cost_col)
        if cost_col is not None and _cell_text(raw_cost):
            cost = _to_decimal(raw_cost)
            if cost is None or cost < 0 or cost >= MAX_COST:
                warnings.append(f"{label}: unreadable average cost, left blank")
                cost = None
        qty = qty.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        cost = None if cost is None else cost.quantize(COST_QUANT, rounding=ROUND_HALF_UP)
        if isin_col is None:
            pending.append(PendingRow(label, symbol, name, sheet_name, qty, cost))
            continue
        name = name or symbol or isin
        out.append(
            ParsedRow(
                isin=isin,
                symbol=(symbol or name)[:100],
                name=name[:255],
                asset_class=classify(isin, f"{name} {symbol}", sheet_name),
                quantity=qty,
                avg_cost=cost,
            )
        )
    return out, True


def resolve_pending(
    pending: list[PendingRow], maps: SymbolMaps, warnings: list[str]
) -> tuple[list[ParsedRow], list[PendingRow]]:
    """NSE symbol first (Kite suffix stripped), then exact AMFI scheme name. Never a guess.
    Returns (resolved rows, rows no list could place)."""
    out: list[ParsedRow] = []
    unresolved: list[PendingRow] = []
    for p in pending:
        ident = (p.symbol or p.name).strip().upper()
        hit = maps.nse.get(ident) or maps.nse.get(KITE_SUFFIX.sub("", ident))
        isin, name = (hit[0], hit[1]) if hit else ("", "")
        if not isin:
            fund = maps.amfi.get(_norm(p.name or p.symbol))
            if fund:
                isin, name = fund, p.name or p.symbol
        if not isin:
            down = [label for label, ok in (("NSE", maps.nse_ok), ("AMFI", maps.amfi_ok)) if not ok]
            if down:
                warnings.append(
                    f"{p.label}: the {' and '.join(down)} list could not be downloaded, try again later; row left out"
                )
            else:
                warnings.append(f"{p.label}: no NSE symbol or fund name found, row left out")
            unresolved.append(p)
            continue
        name = name or p.name or p.symbol
        out.append(
            ParsedRow(
                isin=isin,
                symbol=(p.symbol or p.name)[:100],
                name=name[:255],
                asset_class=classify(isin, f"{name} {p.symbol}", p.sheet),
                quantity=p.quantity,
                avg_cost=p.avg_cost,
            )
        )
    return out, unresolved


def merge_duplicates(rows: list[ParsedRow], warnings: list[str]) -> list[ParsedRow]:
    """Same ISIN more than once: quantities add up, average cost is quantity-weighted."""
    merged: dict[str, ParsedRow] = {}
    cost_basis: dict[str, Decimal] = {}
    missing_cost: set[str] = set()
    for row in rows:
        existing = merged.get(row.isin)
        if existing is None:
            merged[row.isin] = ParsedRow(**{**row.__dict__})
            cost_basis[row.isin] = (row.avg_cost or Decimal(0)) * row.quantity
            if row.avg_cost is None:
                missing_cost.add(row.isin)
            continue
        warnings.append(f"{row.isin}: appears more than once, quantities merged")
        existing.quantity += row.quantity
        cost_basis[row.isin] += (row.avg_cost or Decimal(0)) * row.quantity
        if row.avg_cost is None:
            missing_cost.add(row.isin)
    for isin, row in merged.items():
        if isin in missing_cost:
            row.avg_cost = None
        elif row.quantity > 0:
            row.avg_cost = (cost_basis[isin] / row.quantity).quantize(COST_QUANT, rounding=ROUND_HALF_UP)
        row.quantity = row.quantity.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    return list(merged.values())


def _read_csv(content: bytes) -> list[list]:
    if b"\x00" in content:
        raise ParseError("The file is not a readable CSV")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1")
    sample = text[:4096]
    delimiter = ","
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
    except csv.Error:
        pass
    try:
        return [row for _, row in zip(range(MAX_ROWS + 1000), csv.reader(io.StringIO(text), delimiter=delimiter))]
    except csv.Error as exc:
        raise ParseError(f"The CSV could not be read: {exc}") from exc


NOT_XLSX = "The file is not a valid .xlsx workbook"
# Everything a corrupt zip member can raise while being read.
ZIP_READ_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    RuntimeError,
    NotImplementedError,
    EOFError,
    OSError,
    KeyError,
    ValueError,
)


def _check_xlsx_container(content: bytes) -> None:
    try:
        _check_xlsx_container_inner(content)
    except ParseError:
        raise
    except ZIP_READ_ERRORS as exc:
        logger.warning("xlsx container check failed: %s", exc.__class__.__name__)
        raise ParseError(NOT_XLSX) from exc


def _check_xlsx_container_inner(content: bytes) -> None:
    if content[:8] == bytes.fromhex("D0CF11E0A1B11AE1"):
        raise ParseError("Encrypted or legacy Excel files are not supported. Export an unprotected .xlsx.")
    if not content.startswith(b"PK"):
        raise ParseError("The file is not a valid .xlsx workbook")
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise ParseError(NOT_XLSX) from exc
    with zf:
        infos = zf.infolist()
        if sum(i.file_size for i in infos) > MAX_UNCOMPRESSED_BYTES:
            raise ParseError("The workbook is too large when unpacked")
        names = {i.filename.lower() for i in infos}
        if "xl/workbook.xml" not in names:
            raise ParseError("The file is not a valid .xlsx workbook")
        if any("vbaproject" in n for n in names):
            raise ParseError("Macro-enabled workbooks are not accepted")
        try:
            types = zf.read("[Content_Types].xml")
        except KeyError:
            types = b""
        if b"macroEnabled" in types:
            raise ParseError("Macro-enabled workbooks are not accepted")


def _sheet_rows(ws) -> list[list]:
    # Some exporters (Go excelize, Zerodha Console) write <dimension ref="A1"/> for every sheet and
    # openpyxl read-only trusts it, returning one cell. Ignore the declared size and read what is there.
    ws.reset_dimensions()
    rows: list[list] = []
    for row in ws.iter_rows(values_only=True):
        rows.append(list(row))
        if len(rows) > MAX_ROWS + 1000:
            break
    return rows


def _is_formula(cell) -> bool:
    """A formula as openpyxl gives it with data_only=False: a string, or an array / data table formula object."""
    from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula

    return isinstance(cell, (ArrayFormula, DataTableFormula)) or (isinstance(cell, str) and cell.lstrip().startswith("="))


def _read_xlsx(content: bytes) -> tuple[list[tuple[str, list[list]]], dict[str, set[tuple[int, int]]]]:
    """Sheets as cached values, plus per sheet the (row, col) of every cell that holds a formula.
    The workbook is opened twice, as the statements reader does: once for values, once for formulas."""
    _check_xlsx_container(content)
    from openpyxl import load_workbook

    try:
        values = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        formulas = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except Exception as exc:  # noqa: BLE001 — any openpyxl failure means an unusable file
        logger.warning("openpyxl load failed: %s", exc.__class__.__name__)
        raise ParseError(NOT_XLSX) from exc
    sheets: list[tuple[str, list[list]]] = []
    masks: dict[str, set[tuple[int, int]]] = {}
    try:
        for ws, wf in zip(values.worksheets, formulas.worksheets):
            rows = _sheet_rows(ws)
            sheets.append((ws.title, rows))
            masks[ws.title] = {
                (r, c)
                for r, raw in enumerate(_sheet_rows(wf))
                for c, cell in enumerate(raw)
                if _is_formula(cell)
            }
    except Exception as exc:  # noqa: BLE001
        logger.warning("openpyxl read failed: %s", exc.__class__.__name__)
        raise ParseError(NOT_XLSX) from exc
    finally:
        values.close()
        formulas.close()
    return sheets, masks


def read_holdings_file(filename: str, content: bytes) -> RawParse:
    lower = (filename or "").lower()
    warnings: list[str] = []
    if lower.endswith((".xlsm", ".xlsb", ".xltm")):
        raise ParseError("Macro-enabled or binary workbooks are not accepted")
    if lower.endswith(".xls"):
        raise ParseError("Legacy .xls files are not supported. Save as .xlsx or .csv.")
    if lower.endswith(".xlsx"):
        sheets, formula_masks = _read_xlsx(content)
        is_csv = False
    elif lower.endswith(".csv"):
        sheets = [("csv", _read_csv(content))]
        formula_masks = {}
        is_csv = True
    else:
        raise ParseError("Upload an .xlsx or .csv file")

    sheet_rows: list[SheetRows] = []
    header_texts: set[str] = set()
    found_header = False
    formula_skipped = False
    client_ids = {c for c in (find_client_id(rows) for _, rows in sheets) if c}
    for sheet_name, rows in sheets:
        sheet_pending: list[PendingRow] = []
        try:
            if is_csv:
                for row in rows:
                    for value in row:
                        _check_formula_text(value)
            parsed, header = _parse_table(sheet_name, rows, warnings, sheet_pending, formula_masks.get(sheet_name, set()))
        except ParseError:
            if is_csv:
                raise
            warnings.append(f"{sheet_name}: a formula is in a cell the import reads, sheet skipped")
            formula_skipped = True
            continue
        found_header = found_header or header
        if header:
            for row in rows:
                header_texts.update(_norm(c) for c in row)
        sheet_rows.append(SheetRows(sheet_name, parsed, sheet_pending))
    if not found_header and formula_skipped:
        raise ParseError(FORMULA_MSG)
    if not found_header:
        raise ParseError(
            "No holdings table found: looked in the first 50 rows for a header with a quantity column "
            "(Quantity, Qty, Units) and an ISIN, symbol, instrument or name column"
        )

    if KITE_HEADERS <= header_texts:
        source = "kite_csv"
    elif is_csv:
        source = "generic_csv"
    elif "quantityavailable" in header_texts:
        source = "zerodha_xlsx"
    elif "stockname" in header_texts or "schemename" in header_texts:
        source = "groww_xlsx"
    else:
        source = "generic_xlsx"
    client_id = client_ids.pop() if len(client_ids) == 1 else None
    return RawParse(source=source, sheets=sheet_rows, warnings=warnings, client_id=client_id)


def _drop_repeated_sheets(per_sheet: list[list[ParsedRow]]) -> list[int]:
    """Indexes of the sheets to keep. A sheet whose every row (same ISIN and quantity) is on other sheets
    is a summary (Console's "Combined" repeats Equity and Mutual Funds): dropped without a warning, so its
    rows are not counted twice. Checked from the last sheet back."""
    keep = list(range(len(per_sheet)))
    for i in reversed(range(len(per_sheet))):
        mine = {(r.isin, r.quantity) for r in per_sheet[i]}
        if not mine:
            continue
        others = {(r.isin, r.quantity) for j in keep if j != i for r in per_sheet[j]}
        if mine <= others:
            keep.remove(i)
    return keep


def finalize_holdings(raw: RawParse, maps: SymbolMaps | None = None) -> ParseResult:
    warnings = raw.warnings
    maps = maps or SymbolMaps(nse_ok=False, amfi_ok=False)
    per_sheet: list[list[ParsedRow]] = []
    unresolved: list[PendingRow] = []
    for sheet in raw.sheets:
        rows = list(sheet.rows)
        if sheet.pending:
            resolved, missed = resolve_pending(sheet.pending, maps, warnings)
            rows.extend(resolved)
            unresolved.extend(missed)
        per_sheet.append(merge_duplicates(rows, warnings))  # sums only within one sheet
    if raw.pending and not any(per_sheet):
        raise ParseError(
            f"None of the {len(raw.pending)} holdings could be matched to an ISIN (first: {raw.pending[0].label}). "
            "Check the symbols, or try again later if the NSE and AMFI lists were unavailable."
        )
    rows: list[ParsedRow] = []
    seen: set[str] = set()
    for i in _drop_repeated_sheets(per_sheet):
        for row in per_sheet[i]:
            if row.isin in seen:
                warnings.append(f"{row.isin}: appears on more than one sheet, the first one is kept")
                continue
            seen.add(row.isin)
            rows.append(row)
    if not rows:
        raise ParseError("The file has no holdings with a quantity above zero")
    if len(rows) > MAX_ROWS:
        raise ParseError("Too many holdings in one file")
    return ParseResult(source=raw.source, rows=rows, warnings=warnings, client_id=raw.client_id, unresolved=unresolved)


def parse_holdings_file(filename: str, content: bytes, maps: SymbolMaps | None = None) -> ParseResult:
    return finalize_holdings(read_holdings_file(filename, content), maps)
