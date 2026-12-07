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
FORMULA_XML = re.compile(rb"<(?:\w+:)?f[ >/]")

QTY_QUANT = Decimal("0.000001")
COST_QUANT = Decimal("0.0001")
MAX_QTY = Decimal("100000000000000")  # Numeric(20,6) holds < 1e14
MAX_COST = Decimal("100000000000000")  # Numeric(18,4) holds < 1e14

SYMBOL_HEADERS = ["symbol", "instrument"]
NAME_HEADERS = ["stockname", "schemename", "name"]
QTY_HEADERS = ["quantityavailable", "quantity", "qty", "units"]
COST_HEADERS = ["averageprice", "avgcost", "averagecost", "avgprice", "averagebuyprice", "avgbuyprice"]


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
class ParseResult:
    source: str
    rows: list[ParsedRow]
    warnings: list[str] = field(default_factory=list)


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


def _parse_table(sheet_name: str, rows: list[list], warnings: list[str]) -> tuple[list[ParsedRow], bool]:
    """Returns (rows, header_found)."""
    header_pos = None
    for i, row in enumerate(rows):
        if any(_norm(cell) == "isin" for cell in row):
            header_pos = i
            break
    if header_pos is None:
        return [], False
    header_index: dict[str, int] = {}
    for col, cell in enumerate(rows[header_pos]):
        key = _norm(cell)
        if key and key not in header_index:
            header_index[key] = col
    isin_col = header_index["isin"]
    qty_col = _pick(header_index, QTY_HEADERS)
    if qty_col is None:
        warnings.append(f"{sheet_name}: no quantity column found, sheet skipped")
        return [], True
    cost_col = _pick(header_index, COST_HEADERS)
    symbol_col = _pick(header_index, SYMBOL_HEADERS)
    name_col = _pick(header_index, NAME_HEADERS)

    def cell(row: list, col: int | None):
        return row[col] if col is not None and col < len(row) else None

    out: list[ParsedRow] = []
    for row in rows[header_pos + 1 :]:
        raw_isin = _cell_text(cell(row, isin_col))
        if not raw_isin:
            break  # table ends at the first blank ISIN
        for value in row:
            _check_formula_text(value)
        isin = re.sub(r"\s+", "", raw_isin).upper()
        if ISIN_IN.match(isin):
            pass
        elif ISIN_ANY.match(isin):
            warnings.append(f"{isin}: non-Indian ISIN accepted")
        else:
            warnings.append(f"{raw_isin[:20]}: invalid ISIN, row skipped")
            continue
        qty = _to_decimal(cell(row, qty_col))
        if qty is None:
            warnings.append(f"{isin}: unreadable quantity, row skipped")
            continue
        if qty == 0:
            continue
        if qty < 0 or qty >= MAX_QTY:
            warnings.append(f"{isin}: quantity out of range, row skipped")
            continue
        cost = None
        raw_cost = cell(row, cost_col)
        if cost_col is not None and _cell_text(raw_cost):
            cost = _to_decimal(raw_cost)
            if cost is None or cost < 0 or cost >= MAX_COST:
                warnings.append(f"{isin}: unreadable average cost, left blank")
                cost = None
        symbol = _cell_text(cell(row, symbol_col))
        name = _cell_text(cell(row, name_col))
        name = name or symbol or isin
        out.append(
            ParsedRow(
                isin=isin,
                symbol=(symbol or name)[:100],
                name=name[:255],
                asset_class=classify(isin, f"{name} {symbol}", sheet_name),
                quantity=qty.quantize(QTY_QUANT, rounding=ROUND_HALF_UP),
                avg_cost=None if cost is None else cost.quantize(COST_QUANT, rounding=ROUND_HALF_UP),
            )
        )
    return out, True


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
        for info in infos:
            if info.filename.startswith("xl/worksheets/") and info.filename.endswith(".xml"):
                with zf.open(info) as fh:
                    tail = b""
                    while chunk := fh.read(1 << 20):
                        if FORMULA_XML.search(tail + chunk):
                            raise ParseError("The workbook contains formulas, which are not accepted. Export values only.")
                        tail = chunk[-4:]


def _read_xlsx(content: bytes) -> list[tuple[str, list[list]]]:
    _check_xlsx_container(content)
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 — any openpyxl failure means an unusable file
        logger.warning("openpyxl load failed: %s", exc.__class__.__name__)
        raise ParseError(NOT_XLSX) from exc
    sheets: list[tuple[str, list[list]]] = []
    try:
        for ws in wb.worksheets:
            rows: list[list] = []
            for row in ws.iter_rows(values_only=True):
                rows.append(list(row))
                if len(rows) > MAX_ROWS + 1000:
                    break
            sheets.append((ws.title, rows))
    except Exception as exc:  # noqa: BLE001
        logger.warning("openpyxl read failed: %s", exc.__class__.__name__)
        raise ParseError(NOT_XLSX) from exc
    finally:
        wb.close()
    return sheets


def parse_holdings_file(filename: str, content: bytes) -> ParseResult:
    lower = (filename or "").lower()
    warnings: list[str] = []
    if lower.endswith((".xlsm", ".xlsb", ".xltm")):
        raise ParseError("Macro-enabled or binary workbooks are not accepted")
    if lower.endswith(".xls"):
        raise ParseError("Legacy .xls files are not supported. Save as .xlsx or .csv.")
    if lower.endswith(".xlsx"):
        sheets = _read_xlsx(content)
        is_csv = False
    elif lower.endswith(".csv"):
        sheets = [("csv", _read_csv(content))]
        is_csv = True
    else:
        raise ParseError("Upload an .xlsx or .csv file")

    all_rows: list[ParsedRow] = []
    header_texts: set[str] = set()
    found_header = False
    for sheet_name, rows in sheets:
        for row in rows:
            for value in row:
                _check_formula_text(value)
        parsed, header = _parse_table(sheet_name, rows, warnings)
        found_header = found_header or header
        if header:
            for row in rows:
                header_texts.update(_norm(c) for c in row)
        all_rows.extend(parsed)
    if not found_header:
        raise ParseError("No holdings table found: need a header row with an ISIN column")
    if not all_rows:
        raise ParseError("The file has no holdings with a quantity above zero")
    rows = merge_duplicates(all_rows, warnings)
    if len(rows) > MAX_ROWS:
        raise ParseError("Too many holdings in one file")

    if is_csv:
        source = "generic_csv"
    elif "quantityavailable" in header_texts:
        source = "zerodha_xlsx"
    elif "stockname" in header_texts or "schemename" in header_texts:
        source = "groww_xlsx"
    else:
        source = "generic_xlsx"
    return ParseResult(source=source, rows=rows, warnings=warnings)
