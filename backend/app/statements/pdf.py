"""PDF bank statements: pages become the same rows of cells a CSV gives (``parser``), or are left to the model.

Blocking functions, no database (the service runs them in a thread). Per page the tables are read with
pdfplumber (ruled lines first, then text alignment). The tables of all pages are joined into one grid, a header
that repeats on every page is dropped, a row that wraps onto a second line is merged into the row above, and the
grid goes through the same header detection and mapping as a spreadsheet. A page whose table has no dated row
matching the columns is left for the model (``statement_page`` tasks), and a page with no text layer is OCRed
first (the worker does that).

Nothing here logs: statement contents must never reach a log line.
"""

import re
from dataclasses import dataclass, field

from app.ai.parsing import PROMPT_BODY_LIMIT
from app.statements import parser

MAX_PAGES = 50
MAX_MODEL_PAGES = 50
PAGE_TEXT_LIMIT = PROMPT_BODY_LIMIT  # chars sent to the model in one call (keeps the prompt inside n_ctx)
MAX_PAGE_TEXT = 100_000  # chars of one page that are read at all (in PAGE_TEXT_LIMIT chunks)
FIXED_LINE_BASE = 2_000_000  # rows of a page with its own columns: base + page * 10000 + index
# A page without one of these has no transaction in it (a cover page, terms and conditions).
_DATE_LIKE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}\b|\b\d{1,2}[ -][A-Za-z]{3,9}[ ,-]+\d{2,4}\b|\b[A-Za-z]{3,9}\.? \d{1,2},? \d{4}\b"
)


class PdfStatementError(parser.StatementError):
    """The PDF cannot be read as a statement (mapped to 422)."""


@dataclass
class Page:
    number: int  # 1-based
    text: str = ""
    rows: list[list[str]] = field(default_factory=list)  # the page's table rows, tables joined


@dataclass
class PdfRead:
    locked: bool = False
    protected: bool = False
    password: str | None = None  # the candidate that opened it, when the file is encrypted
    pages: list[Page] = field(default_factory=list)


@dataclass
class ModelPage:
    number: int
    text: str | None  # None: no text layer, the worker OCRs the page


@dataclass
class Plan:
    cells: list[list[str]]
    mapping: dict
    rows: list[dict]
    model_pages: list[ModelPage]
    skipped_pages: list[int]  # pages the model would read but the cap left out


# ------------------------------------------------------------------ reading the file (blocking)


def _clean_rows(tables: list[list[list]]) -> list[list[str]]:
    rows = []
    for table in tables:
        if max((len(r) for r in table), default=0) < 2:
            continue  # one column is a text block, not a table
        rows += [r for r in parser.finish_rows([list(r) for r in table]) if any(r)]
    return rows


def _page_rows(page) -> list[list[str]]:
    rows = _clean_rows(page.extract_tables() or [])
    if not rows:
        rows = _clean_rows(page.extract_tables({"vertical_strategy": "text", "horizontal_strategy": "text"}) or [])
    return rows


def read_pdf(path: str, candidates: list[tuple[str, str]]) -> PdfRead:
    """Open ``path`` with the first candidate password that works and read every page. ``locked`` when none
    does. Raises PdfStatementError for a file that is not a readable PDF or has too many pages."""
    import pdfplumber  # noqa: PLC0415
    from pdfminer.pdfdocument import PDFPasswordIncorrect  # noqa: PLC0415

    protected = False
    for _pattern, password in candidates:
        try:
            pdf = pdfplumber.open(path, password=password)
        except PDFPasswordIncorrect:
            protected = True
            continue
        except Exception as exc:  # noqa: BLE001 - corrupt or not a PDF
            raise PdfStatementError("Could not read this PDF.") from exc
        try:
            with pdf:
                protected = protected or getattr(pdf.doc, "encryption", None) is not None
                if len(pdf.pages) > MAX_PAGES:
                    raise PdfStatementError(f"This PDF has more than {MAX_PAGES} pages. Split it and import each part.")
                pages = []
                for index, page in enumerate(pdf.pages):
                    pages.append(Page(index + 1, (page.extract_text() or "").replace("\x00", ""), _page_rows(page)))
                    page.flush_cache()
        except PdfStatementError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise PdfStatementError("Could not read this PDF.") from exc
        if not pages:
            raise PdfStatementError("This PDF has no pages.")
        return PdfRead(protected=protected, password=password if protected else None, pages=pages)
    return PdfRead(locked=True, protected=True)


# ------------------------------------------------------------------ pages into one grid (pure)


def _same_header(row: list[str], header_map: dict[str, int]) -> bool:
    return not any(parser.parse_date(c) for c in row) and parser._map_header_row(row) == header_map


# Lines that sit in or under a table but are not part of a narration: page counters, account headers, footers.
_BOILERPLATE = re.compile(
    r"\bpage\s*\d+\s*(?:of|/)\s*\d+\b|statement\s+(?:of|for|period)\b|\baccount\s*(?:no|number|#)|"
    r"\bgenerated\s+(?:on|by)\b|computer[- ]generated|\bcustomer\s+(?:id|name)\b|\bifsc\b|\bregistered\s+office\b",
    re.IGNORECASE,
)


def _merge_wrapped(grid: list[list[str]], owner: list[int], mapping: dict) -> tuple[list[list[str]], list[int]]:
    """A row with no date and no amount whose description continues the one above joins that row. Only within a
    page, or for the first row of a page (a narration that wraps over the page break); never a page counter or
    an account header line."""
    description, date_col = mapping.get("description"), mapping.get("date")
    header = mapping["header_row"]
    if description is None or date_col is None:
        return grid, owner
    numbers = [mapping[k] for k in ("amount", "debit", "credit", "balance") if mapping.get(k) is not None]
    out: list[list[str]] = []
    out_owner: list[int] = []
    last_dated = False
    for index, row in enumerate(grid):
        if index >= header:
            text = parser._cell(row, description).strip()
            first_of_page = index == 0 or owner[index - 1] != owner[index]
            continues = (
                last_dated
                and text
                and (out_owner[-1] == owner[index] or first_of_page)
                and not parser._cell(row, date_col).strip()
                and not any(parser._cell(row, c).strip() for c in numbers)
                and not any(_BOILERPLATE.search(c) for c in row)
                and parser._skip_reason_for_text(row, text, False) is None
            )
            if continues:
                above = out[-1] + [""] * max(0, description + 1 - len(out[-1]))
                above[description] = f"{above[description]} {text}".strip()
                out[-1] = above
                continue
            last_dated = parser.parse_date(parser._cell(row, date_col)) is not None
        out.append(row)
        out_owner.append(owner[index])
    return out, out_owner


def _dedupe_headers(grid: list[list[str]], owner: list[int], header: int) -> tuple[list[list[str]], list[int]]:
    header_map = parser._map_header_row(grid[header - 1])
    kept = [(r, o) for i, (r, o) in enumerate(zip(grid, owner)) if i < header or not _same_header(r, header_map)]
    return [r for r, _ in kept], [o for _, o in kept]


def _fold_split_narration(grid: list[list[str]], mapping: dict) -> list[list[str]]:
    """Unruled text cuts a narration at its spaces into columns the header leaves unlabelled: put the words
    between the description column and the next labelled column back into the description."""
    header, description = mapping["header_row"], mapping.get("description")
    if description is None:
        return grid
    labelled = sorted(c for c in (mapping.get(f) for f in parser.MAPPING_FIELDS) if c is not None and c > description)
    end = labelled[0] if labelled else None
    head = grid[header - 1]
    if end is None or end - description < 2 or any(head[c] for c in range(description + 1, min(end, len(head)))):
        return grid
    out = grid[:header]
    for row in grid[header:]:
        if len(row) > description + 1:
            row = list(row)
            row[description] = " ".join(c for c in row[description:end] if c)
            for c in range(description + 1, min(end, len(row))):
                row[c] = ""
        out.append(row)
    return out


def _read_grid(grid: list[list[str]], owner: list[int], default_unsigned: str) -> tuple[list[list[str]], list[int], dict]:
    """Detect the header, drop repeats of it, merge wrapped rows, detect again."""
    mapping = parser.detect_mapping(grid, default_unsigned)
    header = mapping["header_row"]
    if not header:
        return grid, owner, mapping
    grid = _fold_split_narration(grid, mapping)
    grid, owner = _dedupe_headers(grid, owner, header)
    grid, owner = _merge_wrapped(grid, owner, mapping)
    return grid, owner, parser.detect_mapping(grid, default_unsigned)


def _overflows(rows: list[list[str]], header: int) -> bool:
    """Most data rows are wider than the header: a narration with spaces was cut into columns, so the
    description would lose its end."""
    width = len(rows[header - 1])
    data = rows[header:]
    return bool(data) and sum(1 for r in data if len(r) > width) * 2 > len(data)


def _own_layout_rows(page: Page, mapping: dict, default_unsigned: str) -> list[dict]:
    """Rows of a page whose table has its own header (other columns than the first page's), numbered above
    every spreadsheet row. Only the usable ones count; a page with none goes to the model."""
    grid, owner, own = _read_grid(page.rows, [page.number] * len(page.rows), default_unsigned)
    rows = parser.parse_rows(grid, own)
    out = []
    for row in rows:
        out.append({**row, "line": FIXED_LINE_BASE + page.number * 10000 + min(row["line"], 9998), "fixed": True, "page": page.number})
    return out


def plan(pages: list[Page], default_unsigned: str) -> Plan:
    """The grid, its mapping and rows, and which pages the model has to read."""
    base: dict[str, int] | None = None  # the header of the first table: the columns of the shared grid
    grid: list[list[str]] = []
    owner: list[int] = []
    fixed: list[dict] = []
    fixed_pages: set[int] = set()
    for page in pages:
        found = parser.detect_mapping(page.rows, default_unsigned)
        header = found["header_row"]
        page_map = parser._map_header_row(page.rows[header - 1]) if header else None
        if base is None and page_map:
            base = page_map
        if page_map and base is not None and page_map != base:  # this page's table has its own columns
            own = _own_layout_rows(page, found, default_unsigned)
            if any(r["skip"] is None for r in own):
                fixed += own
                fixed_pages.add(page.number)
            continue  # no usable rows: the page goes to the model and its table rows are dropped
        if header and _overflows(page.rows, header):
            continue  # unruled text split into more columns than the header has: the model reads the page
        grid += page.rows
        owner += [page.number] * len(page.rows)
    grid, owner, mapping = _read_grid(grid, owner, default_unsigned)
    rows = parser.parse_rows(grid, mapping)
    good = {owner[r["line"] - 1] for r in rows if r["skip"] is None}
    in_grid = set(owner)
    dead = in_grid - good  # pages of the grid with no usable row: the model reads them, their table rows go
    if dead and mapping["header_row"]:
        header = mapping["header_row"]
        kept = [(r, o) for i, (r, o) in enumerate(zip(grid, owner)) if i < header or o not in dead]
        grid, owner = [r for r, _ in kept], [o for _, o in kept]
        mapping = parser.detect_mapping(grid, default_unsigned)
        rows = parser.parse_rows(grid, mapping)
    covered = {o for r in rows if r["skip"] is None for o in [owner[r["line"] - 1]]} | fixed_pages
    model: list[ModelPage] = []
    left_out: list[int] = []
    for page in pages:
        if page.number in covered:
            continue
        text = page.text.strip()
        if text and not _DATE_LIKE.search(text):
            continue  # a cover page or terms: nothing to read
        if len(model) >= MAX_MODEL_PAGES:
            left_out.append(page.number)
            continue
        model.append(ModelPage(page.number, text[: MAX_PAGE_TEXT + 1] if text else None))
    return Plan(grid, mapping, rows + fixed, model, left_out)
