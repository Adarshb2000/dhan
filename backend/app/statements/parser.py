"""Bank statement parsing: a file becomes rows of cells, a mapping turns cells into normalised rows.

Pure functions, no database. The two halves are separate on purpose: ``read_cells`` is the only part that
knows about file formats (``pdf`` is the PDF reader, it returns the same shape), and ``detect_mapping`` /
``parse_rows`` work on any list of rows of strings.

Nothing here logs: statement contents (descriptions, amounts) must never reach a log line.
"""

import csv
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ROWS = 5000
HEADER_SCAN_ROWS = 30
MAX_COLUMNS = 40
MAX_CELL_CHARS = 300
MAX_UNZIPPED_BYTES = 200 * 1024 * 1024
# Lines read from the file: the data rows plus room for a preamble and a trailer.
MAX_READ_ROWS = MAX_ROWS + 200

MAPPING_FIELDS = ("date", "description", "reference", "debit", "credit", "amount", "type", "balance")
UNSIGNED = ("debit", "credit")


class StatementError(Exception):
    """The file cannot be read as a statement (mapped to 422)."""


class UnsupportedType(StatementError):
    """Not a CSV or xlsx file (mapped to 415)."""


# ------------------------------------------------------------------ reading files


def _clean_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == datetime.min.time() else value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        if value == int(value) and abs(value) < 1e15:
            return str(int(value))
        return repr(value)
    if value == FORMULA_NO_VALUE:
        return value
    return " ".join(str(value).split())[:MAX_CELL_CHARS]


def _finish(rows: list[list[str]]) -> list[list[str]]:
    """Trim trailing blank cells and trailing blank rows, cap the width. Blank rows in the middle stay (as
    empty lists) so a row number here is the row number a person sees in Excel."""
    out: list[list[str]] = []
    for row in rows:
        cells = [_clean_cell(c) for c in row[:MAX_COLUMNS]]
        while cells and not cells[-1]:
            cells.pop()
        out.append(cells)
    while out and not out[-1]:
        out.pop()
    return out


finish_rows = _finish  # the PDF reader cleans its cells the same way


def decode_text(content: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("latin-1")  # never fails


def sniff_delimiter(text: str) -> str:
    """The delimiter that splits the most lines into the same (largest) number of fields. A preamble of
    free text breaks csv.Sniffer, so this looks at the table, not at the first lines."""
    lines = [ln for ln in text.splitlines()[:80] if ln.strip()]
    best, best_width = ",", 1
    for delimiter in (",", "\t", ";", "|"):
        widths: dict[int, int] = {}
        for fields in csv.reader(lines, delimiter=delimiter):
            if len(fields) >= 3:
                widths[len(fields)] = widths.get(len(fields), 0) + 1
        for width, count in widths.items():
            if count >= 3 and width > best_width:
                best, best_width = delimiter, width
    return best


def _read_csv(content: bytes) -> list[list[str]]:
    text = decode_text(content).replace("\x00", "")
    delimiter = sniff_delimiter(text)
    rows: list[list[str]] = []
    try:
        for row in csv.reader(io.StringIO(text), delimiter=delimiter):
            rows.append(row)
            if len(rows) > MAX_READ_ROWS * 2:
                raise StatementError(f"This file has more than {MAX_ROWS} rows. Split it by month and import each part.")
    except csv.Error as exc:
        raise StatementError("Could not read this CSV file.") from exc
    return _finish(rows)


FORMULA_NO_VALUE = "\x00formula"  # a formula cell Excel never calculated: openpyxl has no value to give
FORMULA_REASON = "Formula without a saved value; open and save the file in Excel."


def _sheet_rows(sheet) -> list[list]:
    """The sheet's rows, bounded in both directions: a stray cell far to the right (column 16000) must not
    make openpyxl pad every row to that width."""
    sheet.reset_dimensions()  # some exporters (Go excelize) write <dimension ref="A1"/>, which read-only mode trusts
    rows: list[list] = []
    for row in sheet.iter_rows(max_col=MAX_COLUMNS, max_row=MAX_READ_ROWS * 2 + 1, values_only=True):
        rows.append(list(row))
    if len(rows) > MAX_READ_ROWS * 2:
        raise StatementError(f"This file has more than {MAX_ROWS} rows. Split it by month and import each part.")
    return rows


def _read_xlsx(content: bytes) -> list[list[str]]:
    from openpyxl import load_workbook

    unreadable = StatementError("Could not read this Excel file. Save it as .xlsx or CSV and try again.")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(i.file_size for i in archive.infolist()) > MAX_UNZIPPED_BYTES:
                raise StatementError("This Excel file is too large to read.")
        values = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        formulas = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except StatementError:
        raise
    except Exception as exc:  # BadZipFile, KeyError, InvalidFileException, ...
        raise unreadable from exc
    try:
        best: list[list[str]] = []
        for shown, raw in zip(values.worksheets, formulas.worksheets):
            rows = _sheet_rows(shown)
            for row, source in zip(rows, _sheet_rows(raw)):
                for column, cell in enumerate(row):
                    if cell is None and column < len(source) and isinstance(source[column], str) and source[column].startswith("="):
                        row[column] = FORMULA_NO_VALUE
            cleaned = _finish(rows)
            if sum(1 for r in cleaned if r) > sum(1 for r in best if r):  # the statement is the sheet with the most rows
                best = cleaned
        return best
    except StatementError:
        raise
    except Exception as exc:
        raise unreadable from exc
    finally:
        values.close()
        formulas.close()


def file_kind(filename: str) -> str:
    name = (filename or "").lower().strip()
    if name.endswith(".xls"):
        raise UnsupportedType("Save it as .xlsx or CSV.")
    if name.endswith(".csv"):
        return "csv"
    if name.endswith(".xlsx"):
        return "xlsx"
    if name.endswith(".pdf"):
        return "pdf"
    raise UnsupportedType("Upload a .csv, .xlsx or .pdf file.")


def read_cells(filename: str, content: bytes) -> tuple[str, list[list[str]]]:
    """(file type, rows of cell strings). Row n of the result is row n of the file; blank rows are empty lists.
    A PDF is not read here: ``statements.pdf`` turns it into the same shape (and may queue pages for the model)."""
    kind = file_kind(filename)
    if kind == "pdf":
        raise StatementError("A PDF statement is read page by page, not as a table file.")
    rows = _read_csv(content) if kind == "csv" else _read_xlsx(content)
    if sum(1 for r in rows if r) > MAX_READ_ROWS:
        raise StatementError(f"This file has more than {MAX_ROWS} rows. Split it by month and import each part.")
    if not rows:
        raise StatementError("This file is empty.")
    return kind, rows


# ------------------------------------------------------------------ header and mapping

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _norm(text: str) -> str:
    return _NON_ALNUM.sub(" ", text.lower()).strip()


def _classify_header(label: str) -> tuple[str, int] | None:
    """(field, rank) a header label names, higher rank = preferred when several columns match."""
    n = _norm(label)
    if not n:
        return None
    words = set(n.split())
    if n in ("dr cr", "cr dr", "debit credit", "credit debit", "drcr", "dr cr indicator", "cr dr indicator", "type", "txn type", "transaction type", "dr or cr"):
        return "type", 1
    if "balance" in words or n in ("bal", "closing bal"):
        return "balance", 1
    if "date" in words or n in ("dt", "txn dt", "tran dt", "value dt"):
        value = "value" in words
        return "date", 1 if value else 2
    if words & {"withdrawal", "withdrawals", "debit", "debits"} or n in ("dr", "dr amt", "dr amount", "debit amt"):
        return "debit", 1
    if words & {"deposit", "deposits", "credit", "credits"} or n in ("cr", "cr amt", "cr amount", "credit amt"):
        return "credit", 1
    if "amount" in words or n in ("amt", "txn amt"):
        return "amount", 1
    if words & {"ref", "utr", "chq", "cheque", "reference", "refno", "chqno"} or "ref" in n:
        return "reference", 1
    if words & {"narration", "description", "particulars", "remarks", "details"}:
        return "description", 2 if words & {"narration", "description", "particulars"} else 1
    return None


def _map_header_row(row: list[str]) -> dict[str, int]:
    best: dict[str, tuple[int, int]] = {}  # field -> (rank, column)
    for column, label in enumerate(row):
        found = _classify_header(label)
        if found is None:
            continue
        field, rank = found
        if field not in best or rank > best[field][0]:
            best[field] = (rank, column)
    return {field: column for field, (_, column) in best.items()}


def _usable(mapping: dict) -> bool:
    return mapping.get("date") is not None and (
        mapping.get("amount") is not None or mapping.get("debit") is not None or mapping.get("credit") is not None
    )


def infer_unsigned(cells: list[list[str]], mapping: dict, default: str) -> str:
    """What an amount with no sign and no Dr/Cr means in this file, learned from the amounts that do say.
    An explicit Cr and nothing marking a debit: the unmarked ones are debits (card charges). Any Dr, minus or
    parentheses: the unmarked ones are credits. No evidence: ``default`` (by account type)."""
    column, header = mapping.get("amount"), mapping.get("header_row")
    if column is None or not header:
        return default
    explicit_credit = explicit_debit = False
    for row in cells[header:]:
        hint = direction_from_text(_cell(row, mapping.get("type")))
        parsed = parse_amount(_cell(row, column))
        sign = hint or (parsed.sign if parsed else None)
        explicit_credit |= sign == "credit"
        explicit_debit |= sign == "debit"
    if explicit_credit and not explicit_debit:
        return "debit"
    if explicit_debit:
        return "credit"
    return default


def detect_mapping(cells: list[list[str]], default_unsigned: str = "credit") -> dict:
    """Find the header row in the first 30 rows and map its columns. ``header_row`` is 1-based (the
    line a person counts). Nothing found: every field is None, header_row is None."""
    empty = {"header_row": None, **{f: None for f in MAPPING_FIELDS}, "unsigned_as": None}
    for index, row in enumerate(cells[:HEADER_SCAN_ROWS]):
        if not any(row):
            continue
        mapped = _map_header_row(row)
        if _usable(mapped):
            if mapped.get("amount") is not None and (mapped.get("debit") is not None or mapped.get("credit") is not None):
                mapped.pop("amount")  # separate columns win over a stray "Amount" header
            found = {**empty, **mapped, "header_row": index + 1}
            if found["amount"] is not None:
                found["unsigned_as"] = infer_unsigned(cells, found, default_unsigned)
            return found
    return empty


def validate_mapping(mapping: dict, width: int, row_count: int) -> dict:
    """Clean a user-supplied mapping. Raises StatementError when it cannot work. ``unsigned_as`` is left
    None when the caller gave none (the service then infers it)."""
    out = {"header_row": None, **{f: None for f in MAPPING_FIELDS}, "unsigned_as": None}
    unsigned = mapping.get("unsigned_as")
    if unsigned is not None and unsigned not in UNSIGNED:
        raise StatementError("Amounts without Dr/Cr must be money out or money in.")
    out["unsigned_as"] = unsigned
    header = mapping.get("header_row")
    if header is not None:
        if not isinstance(header, int) or isinstance(header, bool) or not 1 <= header <= max(row_count, 1):
            raise StatementError("The header row is not a row of this file.")
        out["header_row"] = header
    else:
        raise StatementError("Choose the header row.")
    for field in MAPPING_FIELDS:
        value = mapping.get(field)
        if value is None:
            continue
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < width:
            raise StatementError(f"The {field} column is not a column of this file.")
        out[field] = value
    if out["date"] is None:
        raise StatementError("Choose the date column.")
    if out["amount"] is None and out["debit"] is None and out["credit"] is None:
        raise StatementError("Choose the amount column, or the debit and credit columns.")
    if out["amount"] is not None and (out["debit"] is not None or out["credit"] is not None):
        raise StatementError("Use either one amount column or debit and credit columns, not both.")
    return out


def table_width(cells: list[list[str]]) -> int:
    return max((len(r) for r in cells), default=0)


def layout_signature(cells: list[list[str]], header_row: int | None) -> str | None:
    """sha256 hex of the header row (cells lower-cased, whitespace collapsed, joined with \\x1f) and the table width:
    the same bank export gives the same signature, a different column order or width does not. None when there is
    no header row. Only the header text goes in: no transaction data."""
    if not header_row or header_row > len(cells):
        return None
    header = "\x1f".join(" ".join(cell.lower().split()) for cell in cells[header_row - 1])
    return hashlib.sha256(f"{header}\x1e{table_width(cells)}".encode()).hexdigest()


def column_labels(cells: list[list[str]], header_row: int | None) -> list[str]:
    width = table_width(cells)
    header = cells[header_row - 1] if header_row and header_row <= len(cells) else []
    labels = []
    for i in range(width):
        label = header[i] if i < len(header) else ""
        labels.append(label or f"Column {_column_letter(i)}")
    return labels


def _column_letter(i: int) -> str:
    letters = ""
    i += 1
    while i:
        i, rem = divmod(i - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


# ------------------------------------------------------------------ values

_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_ISO = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T].*)?$")
_MONTH_FIRST = re.compile(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4}|\d{2})$")
_SERIAL = re.compile(r"^(\d{5})(?:\.0+)?$")
_NUMERIC = re.compile(r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4}|\d{2})(?:[ T,].*)?$")
_NAMED = re.compile(r"^(\d{1,2})[\s/\-.]*([A-Za-z]{3,9})[\s/\-.,]*(\d{4}|\d{2})(?:[ T,].*)?$")


def parse_date(text: str) -> date | None:
    """Day-first dates: dd/mm/yyyy, dd-mm-yy, dd.mm.yyyy, dd MMM yyyy, dd-MMM-yy, "Mon dd, yyyy", ISO and
    yyyy/mm/dd, and an Excel serial number (20000-80000). A two-digit year is 20xx. None when it is not a date."""
    value = (text or "").strip()
    if not value:
        return None
    try:
        m = _ISO.match(value)
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
        m = _NUMERIC.match(value)
        if m:
            year = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
            return date(year, int(m[2]), int(m[1]))
        m = _MONTH_FIRST.match(value)
        if m:
            month = _MONTHS.get(m[1][:3].lower())
            if month is None:
                return None
            year = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
            return date(year, month, int(m[2]))
        m = _SERIAL.match(value)
        if m and 20000 <= int(m[1]) <= 80000:  # an Excel date serial in a General-formatted cell
            from openpyxl.utils.datetime import from_excel

            return from_excel(int(m[1])).date()
        m = _NAMED.match(value)
        if m:
            month = _MONTHS.get(m[2][:3].lower())
            if month is None:
                return None
            year = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
            return date(year, month, int(m[1]))
    except ValueError:
        return None
    return None


_CURRENCY = re.compile(r"₹|\brs\.?(?=\s|\d|$)|\binr\b", re.IGNORECASE)
_SUFFIX = re.compile(r"\s*\b(dr|cr|debit|credit)\b\.?\s*$", re.IGNORECASE)
_PREFIX = re.compile(r"^\s*\b(dr|cr)\b\.?\s*", re.IGNORECASE)
_INDIAN_GROUPS = re.compile(r"^\d{1,3}(?:,\d{2})*,\d{3}(?:\.\d+)?$")
_WESTERN_GROUPS = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$")
_NUMBER = re.compile(r"^\d+(?:\.\d+)?$|^\.\d+$")
MAX_AMOUNT = Decimal("9999999999999.99")


@dataclass(frozen=True)
class Amount:
    value: Decimal  # absolute
    sign: str | None  # "debit" | "credit" | None (no hint in the text)


def parse_amount(text: str) -> Amount | None:
    """Amount with Indian grouping and bank decorations. ₹, Rs, INR and commas are stripped. A
    leading minus or parentheses or a trailing Dr means debit, a trailing Cr means credit. None when the
    text is not a number or is empty."""
    value = (text or "").strip()
    if not value:
        return None
    sign: str | None = None
    value = _CURRENCY.sub(" ", value).strip()
    suffix = _SUFFIX.search(value)
    if suffix:
        sign = "debit" if suffix[1].lower() in ("dr", "debit") else "credit"
        value = value[: suffix.start()].strip()
    else:
        prefix = _PREFIX.match(value)
        if prefix:
            sign = "debit" if prefix[1].lower() == "dr" else "credit"
            value = value[prefix.end():].strip()
    if value.startswith("(") and value.endswith(")"):
        sign = "debit"
        value = value[1:-1].strip()
    if value.startswith("-"):
        sign = "debit"
        value = value[1:].strip()
    elif value.startswith("+"):
        value = value[1:].strip()
    if value.endswith("-"):  # "1,200.00-" trailing minus
        sign = "debit"
        value = value[:-1].strip()
    value = value.replace(" ", "")
    if "," in value:
        # Only real grouping: Indian (1,23,456.78) or western (123,456.78). "1.250,00" and "1250,50" use a decimal
        # comma, and stripping the commas would silently turn them into other numbers.
        if not _INDIAN_GROUPS.match(value) and not _WESTERN_GROUPS.match(value):
            return None
        value = value.replace(",", "")
    if not _NUMBER.match(value):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    if number > MAX_AMOUNT:
        return None
    return Amount(number.quantize(Decimal("0.01")), sign)


def direction_from_text(text: str) -> str | None:
    n = _norm(text)
    if n in ("dr", "debit", "d", "withdrawal", "debited"):
        return "debit"
    if n in ("cr", "credit", "c", "deposit", "credited"):
        return "credit"
    return None


# ------------------------------------------------------------------ rows

_OPENING_CLOSING = re.compile(
    r"\b(?:opening|closing)\s+(?:bal|balance)\b|\bbal(?:ance)?\s+(?:b/?f|c/?f)\b|\b(?:brought|carried)\s+forward\b|\bbalance\s+as\s+(?:on|of|at)\b",
    re.IGNORECASE,
)
# A row without a date is a totals line when it starts with "Total"; a dated row only when it is nothing but "Total"
# (a shop called "Total Petrol" is a purchase).
_TOTAL_LOOSE = re.compile(r"^\s*(?:grand\s+|sub\s*)?total\b|\bstatement\s+(?:summary|total)\b", re.IGNORECASE)
_TOTAL_STRICT = re.compile(r"^\s*(?:grand\s+|sub\s*)?totals?\s*[:\-]?\s*$", re.IGNORECASE)


def _cell(row: list[str], column: int | None) -> str:
    if column is None or column >= len(row) or row[column] == FORMULA_NO_VALUE:
        return ""
    return row[column]


def _is_formula(row: list[str], column: int | None) -> bool:
    return column is not None and column < len(row) and row[column] == FORMULA_NO_VALUE


def _skip_reason_for_text(row: list[str], description: str, dated: bool) -> str | None:
    first = next((c for c in row if c and c != FORMULA_NO_VALUE), "")
    total = _TOTAL_STRICT if dated else _TOTAL_LOOSE
    for text in (description, first):
        if text and _OPENING_CLOSING.search(text):
            return "Opening or closing balance line"
        if text and total.search(text):
            return "Totals line"
    return None


def _label(row: list[str], description: str) -> str:
    return (description or next((c for c in row if c and c != FORMULA_NO_VALUE), ""))[:120]


def parse_rows(cells: list[list[str]], mapping: dict) -> list[dict]:
    """Normalise every non-blank row after the header. Each result row:
    ``{line, date, description, reference, amount, direction, balance, skip}`` where ``skip`` is None for a
    row that becomes a transaction, else the reason. ``line`` is the 1-based row number in the file."""
    header_row = mapping.get("header_row")
    if not header_row or not _usable(mapping):
        return []
    header = cells[header_row - 1] if header_row <= len(cells) else []
    out: list[dict] = []
    for index in range(header_row, len(cells)):
        row = cells[index]
        if not any(row):
            continue
        line = index + 1
        description = " ".join(_cell(row, mapping.get("description")).split())
        base = {"line": line, "date": None, "description": description, "reference": _cell(row, mapping.get("reference")) or None,
                "amount": None, "direction": None, "balance": None, "skip": None}
        if row == header:
            out.append({**base, "skip": "Repeated header row"})
            continue
        if any(_is_formula(row, mapping.get(f)) for f in ("date", "amount", "debit", "credit")):
            out.append({**base, "description": _label(row, description), "skip": FORMULA_REASON})
            continue
        day = parse_date(_cell(row, mapping.get("date")))
        text_reason = _skip_reason_for_text(row, description, day is not None)
        if day is None:
            if text_reason:
                out.append({**base, "description": _label(row, description), "skip": text_reason})
            elif _cell(row, mapping.get("date")):
                out.append({**base, "description": _label(row, description), "skip": "Date could not be read"})
            else:
                out.append({**base, "description": _label(row, description), "skip": "No date"})
            continue
        base["date"] = day.isoformat()
        if text_reason:
            out.append({**base, "skip": text_reason})
            continue
        balance = parse_amount(_cell(row, mapping.get("balance")))
        base["balance"] = None if balance is None else str(balance.value if balance.sign != "debit" else -balance.value)
        amount, direction, reason = _amount_of(row, mapping)
        if reason:
            out.append({**base, "skip": reason})
            continue
        out.append({**base, "amount": str(amount), "direction": direction})
    return out


def _amount_of(row: list[str], mapping: dict) -> tuple[Decimal | None, str | None, str | None]:
    """(amount, direction, skip reason)."""
    if mapping.get("amount") is not None:
        text = _cell(row, mapping["amount"])
        if not text.strip():
            return None, None, "No amount"
        parsed = parse_amount(text)
        if parsed is None:
            return None, None, "Amount could not be read"
        if parsed.value == 0:
            return None, None, "Zero amount"
        direction = direction_from_text(_cell(row, mapping.get("type"))) or parsed.sign or mapping.get("unsigned_as") or "credit"
        return parsed.value, direction, None
    debit_text, credit_text = _cell(row, mapping.get("debit")), _cell(row, mapping.get("credit"))
    debit, credit = parse_amount(debit_text), parse_amount(credit_text)
    if debit_text.strip() and debit is None or credit_text.strip() and credit is None:
        return None, None, "Amount could not be read"
    debit_value = debit.value if debit else Decimal(0)
    credit_value = credit.value if credit else Decimal(0)
    if debit_value and credit_value:
        return None, None, "Both a debit and a credit amount"
    if debit_value:
        return debit_value, "debit", None
    if credit_value:
        return credit_value, "credit", None
    return None, None, "No amount" if not (debit_text.strip() or credit_text.strip()) else "Zero amount"
