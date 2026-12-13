"""Where each Review item came from (Phase 22.6), so the owner can check it by hand.

Reads only what paisa already keeps: nothing new is stored. A mail stays sealed (only a link to its Inbox
message); an SMS is shown from its task's ``raw_input`` (kept after processing, unlike a mail's); a statement from
its import (file name, and the row number when exactly one row of the import fits the transaction); a receipt
from its file name. A fixed number of queries for any number of items, all scoped to the user."""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import case, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.mail.links import inbox_links
from app.models import AITask, Receipt, StatementImport, Transaction
from app.review.schemas import ReviewSource

SMS_TEXT_CAP = 1000
MAX_ROWS = 5000  # an import with more rows than this gets no row number (it is a statement of its own size)
SPREADSHEET_LINES = 1_000_000  # statement rows numbered from here up come from PDF pages: they have no file row number


@dataclass
class Ref:
    """What one item knows about its origin. ``tx`` is set for a transaction (the statement row is found from it)."""

    key: uuid.UUID
    task_id: uuid.UUID | None = None
    import_id: uuid.UUID | None = None
    tx: Transaction | None = None


def _sms(raw: str | None, created_at: datetime) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    body, sender = data.get("body"), data.get("sender")
    received = None
    if data.get("received_at"):
        try:
            received = datetime.fromisoformat(str(data["received_at"]))
        except ValueError:
            received = None
    return {
        "sms_text": body[:SMS_TEXT_CAP] if isinstance(body, str) and body else None,
        "sms_sender": sender if isinstance(sender, str) else None,
        "received_at": received or created_at,
    }


def _direction(tx: Transaction) -> str:
    if tx.type == "transfer":
        return "debit" if tx.source_account_id else "credit"
    return "debit" if tx.type == "expense" else "credit"


def _row_key(date: str, amount, direction: str, notes: str | None) -> tuple | None:
    try:
        return (date, Decimal(str(amount)).quantize(Decimal("0.01")), direction, notes or "")
    except (InvalidOperation, ValueError):
        return None


def _tx_key(tx: Transaction) -> tuple | None:
    return _row_key(tx.date.date().isoformat() if tx.date else "", tx.total_amount, _direction(tx), tx.notes)


_CANDIDATES = text(
    """
    SELECT s.id, e->>'line', e->>'description', e->>'reference', e->>'date', e->>'amount', e->>'direction', e->>'page'
    FROM statement_imports s, jsonb_array_elements(s.rows) AS e
    WHERE s.user_id = :uid AND s.id = ANY(CAST(:ids AS uuid[]))
      AND jsonb_array_length(s.rows) <= :cap
      AND e->>'skip' IS NULL
      AND e->>'date' = ANY(CAST(:dates AS text[]))
      AND e->>'direction' = ANY(CAST(:dirs AS text[]))
      AND CASE WHEN e->>'amount' ~ '^-?[0-9]+([.][0-9]+)?$' THEN (e->>'amount')::numeric END = ANY(CAST(:amounts AS numeric[]))
    """
)


async def _statement_places(
    session: AsyncSession, user_id: uuid.UUID, wanted: list[tuple[StatementImport, Transaction]]
) -> dict[uuid.UUID, tuple[int | None, int | None]]:
    """{transaction id: (spreadsheet row number, PDF page)}. The match runs in the database over the import's JSON
    rows, so only the few rows that fit the wanted date, amount and direction come back. A transaction gets a place
    only when exactly one row fits all of date, amount, direction and narration. A PDF has no file row numbers (its
    rows are numbered across a grid of all pages): it gets the page, when the row records one. An import of more
    than MAX_ROWS rows gets none."""
    keys = {tx.id: _tx_key(tx) for _, tx in wanted}
    keys = {i: k for i, k in keys.items() if k is not None}
    if not keys:
        return {}
    rows = await session.execute(
        _CANDIDATES,
        {
            "uid": user_id,
            "ids": list({imp.id for imp, _ in wanted}),
            "cap": MAX_ROWS,
            "dates": list({k[0] for k in keys.values()}),
            "dirs": list({k[2] for k in keys.values()}),
            "amounts": list({k[1] for k in keys.values()}),
        },
    )
    by_import: dict[uuid.UUID, list[tuple]] = {}
    for import_id, line, description, reference, date, amount, direction, page in rows.all():
        parts = (description, f"Ref {reference}" if reference else None)
        notes = "\n".join(p for p in parts if p)[:2000]
        by_import.setdefault(import_id, []).append((_row_key(date or "", amount, direction or "", notes), int(line), page))
    out: dict[uuid.UUID, tuple[int | None, int | None]] = {}
    for imp, tx in wanted:
        key = keys.get(tx.id)
        found = [(line, page) for k, line, page in by_import.get(imp.id, []) if k == key]
        if imp.file_type != "pdf":
            found = [f for f in found if f[0] < SPREADSHEET_LINES]
        if len(found) != 1:
            continue
        line, page = found[0]
        if imp.file_type == "pdf":
            out[tx.id] = (None, int(page) if page else None)
        else:
            out[tx.id] = (line, None)
    return out


async def resolve(session: AsyncSession, user_id: uuid.UUID, refs: list[Ref]) -> dict[uuid.UUID, ReviewSource]:
    """{ref.key: its source}."""
    task_ids = {r.task_id for r in refs if r.task_id}
    tasks: dict[uuid.UUID, tuple] = {}
    if task_ids:
        rows = await session.execute(
            select(
                AITask.id,
                AITask.type,
                AITask.created_at,
                case((AITask.type == "sms", AITask.raw_input), else_=None),
                Receipt.original_filename,
                AITask.parsed_result["order_mail"].astext,
            )
            .outerjoin(Receipt, Receipt.ai_task_id == AITask.id)
            .where(AITask.user_id == user_id, AITask.id.in_(task_ids))
        )
        tasks = {i: (kind, created, raw, filename, order == "true") for i, kind, created, raw, filename, order in rows.all()}
    links = await inbox_links(
        session,
        user_id,
        mail_task_ids=[i for i, t in tasks.items() if t[0] == "email"],
        receipt_task_ids=[i for i, t in tasks.items() if t[0] == "receipt"],
    )

    import_ids = {r.import_id for r in refs if r.import_id}
    imports: dict[uuid.UUID, StatementImport] = {}
    if import_ids:  # the rows (deferred) are never loaded here
        found = await session.execute(select(StatementImport).where(StatementImport.user_id == user_id, StatementImport.id.in_(import_ids)))
        imports = {i.id: i for i in found.scalars()}
    places = await _statement_places(
        session, user_id, [(imports[r.import_id], r.tx) for r in refs if r.tx is not None and r.import_id in imports]
    )
    out: dict[uuid.UUID, ReviewSource] = {}
    for ref in refs:
        task = tasks.get(ref.task_id) if ref.task_id else None
        if ref.import_id in imports:
            imp = imports[ref.import_id]
            line, page = places.get(ref.tx.id, (None, None)) if ref.tx is not None else (None, None)
            out[ref.key] = ReviewSource(
                kind="statement", statement_import_id=imp.id, filename=imp.filename, statement_line=line, statement_page=page
            )
        elif ref.tx is not None and ref.tx.ai_source == "statement":  # its import was deleted: the file name is gone
            out[ref.key] = ReviewSource(kind="statement")
        elif task is None:
            out[ref.key] = ReviewSource(kind="manual")
        elif task[0] == "sms":
            out[ref.key] = ReviewSource(kind="sms", **_sms(task[2], task[1]))
        elif task[0] == "email" or task[4] or str(ref.task_id) in links:
            message_id = links.get(str(ref.task_id))
            out[ref.key] = ReviewSource(
                kind="mail",
                inbox_message_id=message_id,
                gone=message_id is None,
                filename=task[3],
                receipt_task_id=ref.task_id if task[0] == "receipt" and not task[4] else None,  # an order mail has no file (22.21)
            )
        elif task[0] == "receipt":
            out[ref.key] = ReviewSource(kind="receipt", filename=task[3], receipt_task_id=ref.task_id)
        else:
            out[ref.key] = ReviewSource(kind="manual")
    return out
