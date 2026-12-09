"""Statement pages read by the local model (worker side), and the rows they give back.

One ``statement_page`` task is one page. The page text sits in the task's ``raw_input`` (a scanned page has none:
the worker OCRs it from the stored PDF); ``queue.complete`` erases it when the task finishes. The model's rows
are validated one by one, anything bad is dropped, and they join the import's rows as ``model`` rows (low
confidence) when the import's last page task is done (``service.refresh_processing``).

Exceptions raised here carry fixed messages only: a statement's text must never reach a log or an error column.
"""

import asyncio
import os
import shutil
import tempfile
import uuid
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.llm.base import LLMInvalidJSON, LLMProvider
from app.ai.ocr.base import OCRProvider
from app.ai.receipt_processor import StageDone
from app.ai.parsing import clean_text, clean_type, parse_iso_date
from app.models import AITask, StatementImport
from app.statements import parser, pdf

MODEL_LINE_BASE = 1_000_000  # model rows are numbered above any spreadsheet row: base + page * 10000 + index
MAX_ROWS_PER_PAGE = 200  # per call to the model
MODEL_CONFIDENCE = 0.6  # the task's confidence; created transactions carry LOW_TRANSACTION_CONFIDENCE
LOW_TRANSACTION_CONFIDENCE = Decimal("0.50")  # under Review's 0.90 threshold: shows the low-confidence badge
MAX_RENDER_PIXELS = 25_000_000

ROWS_SCHEMA = {
    "type": "object",
    "properties": {
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "date": {"type": "string"},
                    "description": {"type": "string"},
                    "reference": {"type": ["string", "null"]},
                    "amount": {"type": "number"},
                    "direction": {"type": "string", "enum": ["debit", "credit"]},
                    "balance": {"type": ["number", "null"]},
                },
                "required": ["date", "description", "amount", "direction"],
            },
        }
    },
    "required": ["rows"],
}
_SYSTEM = "You read one page of a bank statement and return its transactions."
_PROMPT = (
    'Return JSON {"rows": [...]} with one object per transaction on this page, in page order. Each object has '
    'exactly these keys: "date" (YYYY-MM-DD), "description" (the narration, one line), "reference" (cheque or '
    'reference number, or null), "amount" (positive number, no currency symbol), "direction" ("debit" for money '
    'out, "credit" for money in), "balance" (running balance after it, or null). Skip opening and closing '
    'balance lines, totals and headings. Do not invent rows. Use {"rows": []} when there is no transaction.\n\n'
    "Page text:\n"
)


class StatementPageError(Exception):
    """A page the model could not give rows for. The message is fixed text, safe to store and show."""


def _text(value, limit: int) -> str | None:
    return clean_text(value, limit)


def chunks(text: str, limit: int = pdf.PAGE_TEXT_LIMIT) -> list[str]:
    """The text in pieces of at most ``limit`` characters, cut at line ends (a longer line is cut where it is)."""
    out: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines():
        while len(line) > limit:
            if current:
                out.append("\n".join(current))
                current, size = [], 0
            out.append(line[:limit])
            line = line[limit:]
        if size + len(line) + 1 > limit and current:
            out.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        out.append("\n".join(current))
    return [c for c in out if c.strip()]


def validate_rows(raw, page: int, start: int = 0) -> tuple[list[dict], int]:
    """(rows, dropped) from the model's answer. Raises StatementPageError when the answer has no rows list or
    gives rows and none of them is valid. A bad row is dropped, never repaired."""
    items = raw.get("rows") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        raise StatementPageError("The model's answer had no list of rows.")
    rows: list[dict] = []
    dropped = 0
    for item in items[:MAX_ROWS_PER_PAGE]:
        row = _row(item, page, start + len(rows))
        if row is None:
            dropped += 1
        else:
            rows.append(row)
    dropped += max(0, len(items) - MAX_ROWS_PER_PAGE)
    if items and not rows:
        raise StatementPageError("None of the rows the model gave could be used.")
    return rows, dropped


def _row(item, page: int, index: int) -> dict | None:
    if not isinstance(item, dict):
        return None
    day = parser.parse_date(item["date"]) if isinstance(item.get("date"), str) else None
    if day is None or parse_iso_date(day.isoformat()) is None:
        return None
    amount_value = item.get("amount")
    if isinstance(amount_value, bool) or not isinstance(amount_value, (int, float, str)):
        return None
    amount = parser.parse_amount(str(amount_value))
    if amount is None or amount.value == 0:
        return None
    direction = clean_type(item.get("direction")) or amount.sign
    if direction is None:
        return None
    balance = None
    if isinstance(item.get("balance"), (int, float, str)) and not isinstance(item.get("balance"), bool):
        parsed = parser.parse_amount(str(item["balance"]))
        if parsed is not None:
            balance = str(-parsed.value if parsed.sign == "debit" else parsed.value)
    return {
        "line": MODEL_LINE_BASE + page * 10000 + index,
        "date": day.isoformat(),
        "description": _text(item.get("description"), parser.MAX_CELL_CHARS) or "",
        "reference": _text(item.get("reference"), 60),
        "amount": str(amount.value),
        "direction": direction,
        "balance": balance,
        "skip": None,
        "model": True,
        "page": page,
    }


# ------------------------------------------------------------------ scanned pages


def _render_page(path: str, number: int, out_dir: str) -> str:
    """Blocking. One page of the (unprotected) stored PDF as a PNG, capped at MAX_RENDER_PIXELS."""
    import pypdfium2  # noqa: PLC0415

    doc = pypdfium2.PdfDocument(path)
    try:
        page = doc[number - 1]
        try:
            width, height = page.get_size()
            scale = min(200 / 72, (MAX_RENDER_PIXELS / max(width * height, 1.0)) ** 0.5)
            bitmap = page.render(scale=scale)
            try:
                target = os.path.join(out_dir, f"page-{number}.png")
                bitmap.to_pil().save(target, "PNG")
            finally:
                bitmap.close()
        finally:
            page.close()
    finally:
        doc.close()
    return target


async def _ocr_page(imp: StatementImport, number: int, ocr: OCRProvider | None) -> str:
    if ocr is None:
        raise RuntimeError("No OCR provider configured for the worker")
    from app.documents.service import _inside_receipts  # noqa: PLC0415

    path = Path(imp.file_path).resolve() if imp.file_path else None
    if path is None or not _inside_receipts(path) or not await asyncio.to_thread(path.is_file):
        raise StatementPageError("The statement file is no longer available.")
    tmp = await asyncio.to_thread(tempfile.mkdtemp, prefix="paisa-stmt-")
    try:
        image = await asyncio.to_thread(_render_page, str(path), number, tmp)
        return await ocr.extract_text(image)
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp, True)


# ------------------------------------------------------------------ the task


async def process_statement_page(
    session: AsyncSession, task: AITask, llm: LLMProvider, ocr: OCRProvider | None
) -> tuple[dict, float, uuid.UUID | None] | StageDone:
    """Read one page. A scanned page takes two turns, like a receipt: the OCR model reads it and the text is
    stored in ``raw_input`` (private, erased on completion); the text model then extracts the rows. Does not commit (the worker's ``queue.complete`` does). The result holds the rows until
    the import collects them."""
    if task.statement_import_id is None:
        raise StatementPageError("The task has no statement.")
    imp = (
        await session.execute(
            select(StatementImport).where(StatementImport.id == task.statement_import_id, StatementImport.user_id == task.user_id)
        )
    ).scalar_one_or_none()
    page = int((task.parsed_result or {}).get("page") or 0)
    result: dict = {"import_id": str(task.statement_import_id), "page": page}
    if imp is None or imp.status not in ("processing", "pending_review"):
        result["skipped"] = "The import is no longer waiting for this page."
        return result, 0.0, None
    text = task.raw_input
    if text is None:
        text = (await _ocr_page(imp, page, ocr) or "").replace("\x00", "")
        return StageDone("text", {"raw_input": text, "parsed_result": {**(task.parsed_result or {}), "ocr": True}})
    if (task.parsed_result or {}).get("ocr"):
        result["ocr"] = True
    text = (text or "").replace("\x00", "").strip()
    if len(text) > pdf.MAX_PAGE_TEXT:
        text, result["truncated"] = text[: pdf.MAX_PAGE_TEXT], True
    rows: list[dict] = []
    dropped = 0
    for piece in chunks(text):
        try:
            raw = await llm.generate_json(_PROMPT + piece, system=_SYSTEM, schema=ROWS_SCHEMA)
        except LLMInvalidJSON:
            raise StatementPageError("The model did not return valid JSON for this page.") from None
        got, lost = validate_rows(raw, page, len(rows))
        rows += got
        dropped += lost
    result["rows"], result["dropped"] = rows, dropped
    return result, (MODEL_CONFIDENCE if rows else 0.0), None
