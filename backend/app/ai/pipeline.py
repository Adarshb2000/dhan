"""Processing as a pipeline (Phase 22.12): where every task stands, in six stages, and which batch it belongs to.

``stage_expr`` is the SQL twin of ``review.service.task_outcome`` mapped to stages, so thousands of tasks are counted
and filtered by the database, never decided row by row in Python. A test keeps the two in step.

Stages: waiting (queued), reading (processing), booked (a transaction, or receipts sent on), review (needs the user),
aside (nothing to do: dismissed, duplicate, merged, statement, deposit, information only, no transaction), failed.

Batches: a mail import, a statement import, or otherwise the live mail, SMS or uploads of one IST day.
"""

import re
import uuid
from datetime import date, datetime, timezone

from sqlalchemy import Date, Text, and_, case, cast, exists, func, not_, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AITask, HoldingImport, MailImport, Receipt, StatementImport, Transaction
from app.review.service import INFO_ONLY_REASONS

STAGES = ("waiting", "reading", "booked", "review", "aside", "failed")
BATCH_LIMIT = 40
IMPORT_RUNNING = ("uploading", "queued", "running")
IST = "Asia/Kolkata"

_OUTCOME_STAGE = {
    "transaction": "booked",
    "receipts": "booked",
    "review": "review",
    "needs_password": "review",
    "failed": "failed",
}


def stage_of(status: str, outcome: str | None) -> str:
    """The Python side of the mapping, for one decorated item."""
    if status == "queued":
        return "waiting"
    if status == "processing":
        return "reading"
    return _OUTCOME_STAGE.get(outcome or "none", "aside")


def _text_present(expr):
    return and_(expr.is_not(None), expr != "")


def stage_expr():
    pr = AITask.parsed_result
    merged_true = pr["merge"]["merged"].as_boolean().is_(True)
    merged_false = pr["merge"]["merged"].as_boolean().is_(False)
    reason_text = pr["unlinked_reason"].astext
    has_reason = _text_present(reason_text)
    is_receipt = AITask.type == "receipt"
    matched = AITask.matched_transaction_id.is_not(None)

    # a locked receipt (its own, or one a mail chained) or a locked statement a mail chained. The locked ids are
    # gathered once per query (uncorrelated subqueries), never searched again for every task row.
    locked_receipts = select(Receipt.ai_task_id).where(Receipt.needs_password.is_(True))
    locked = or_(
        AITask.id.in_(locked_receipts),
        pr["receipt_task_ids"].has_any(
            func.array(select(cast(Receipt.ai_task_id, Text)).where(Receipt.needs_password.is_(True)).scalar_subquery())
        ),
        pr["holding_import_ids"].has_any(
            func.array(select(cast(HoldingImport.id, Text)).where(HoldingImport.status == "needs_password").scalar_subquery())
        ),
    )
    deposit = func.jsonb_typeof(cast(pr["deposit"], JSONB)) == "object"
    deposit_state = pr["deposit"]["state"].astext
    unconfirmed = exists().where(Transaction.id == AITask.linked_transaction_id, Transaction.status != "confirmed")
    reverse_potential = and_(is_receipt, matched, pr["merge"]["reverse"].as_boolean().is_(True), merged_false)
    chained_receipts = pr["receipt_task_ids"].astext.not_in(("[]", "null"))
    review_unlinked = or_(
        # the stored reason, unless the receipt was merged into a transaction that still exists
        and_(has_reason, not_(and_(merged_true, matched))),
        # a receipt whose merge target was deleted
        and_(not_(has_reason), is_receipt, AITask.matched_transaction_id.is_(None), pr.has_key("merge")),
    )

    return case(
        (AITask.status == "failed", "failed"),
        (AITask.status == "queued", "waiting"),
        (AITask.status == "processing", "reading"),
        (AITask.type == "statement_page", "aside"),
        (locked, "review"),
        (pr["dismissed"].as_boolean().is_(True), "aside"),
        (reason_text.in_(INFO_ONLY_REASONS), "aside"),
        (and_(deposit, deposit_state.in_(("review", "awaiting_source"))), "review"),
        (deposit, "aside"),
        (
            AITask.linked_transaction_id.is_not(None),
            case(
                (_text_present(pr["duplicate_of"].astext), "aside"),
                (and_(reverse_potential, not_(has_reason)), "review"),
                (unconfirmed, "review"),
                else_="booked",
            ),
        ),
        (and_(AITask.type == "email", chained_receipts), "booked"),
        (review_unlinked, "review"),
        (merged_true, "aside"),
        (and_(is_receipt, matched, merged_false), "review"),
        else_="aside",
    )


def _kind_expr():
    """Which live source a day batch is: mail, sms or upload."""
    return case((AITask.type == "email", "mail"), (AITask.type == "sms", "sms"), else_="upload")


def _day_expr():
    return cast(func.timezone(IST, AITask.created_at), Date)


_BATCH_RE = re.compile(r"^(?:(mail_import|statement):([0-9a-f-]{36})|day:(mail|sms|upload):(\d{4}-\d{2}-\d{2}))$")


class BadBatch(ValueError):
    pass


def batch_condition(batch: str):
    """The WHERE clause of one batch id ('mail_import:<id>', 'statement:<id>', 'day:<kind>:<YYYY-MM-DD>')."""
    m = _BATCH_RE.match(batch)
    if not m:
        raise BadBatch(batch)
    kind, ident, day_kind, day = m.groups()
    try:
        if kind == "mail_import":
            return AITask.mail_import_id == uuid.UUID(ident)
        if kind == "statement":
            return AITask.statement_import_id == uuid.UUID(ident)
        return and_(
            AITask.mail_import_id.is_(None),
            AITask.statement_import_id.is_(None),
            _kind_expr() == day_kind,
            _day_expr() == date.fromisoformat(day),
        )
    except ValueError as exc:
        raise BadBatch(batch) from exc


def _batch_ident(key: str) -> uuid.UUID:
    return uuid.UUID(key.split(":", 1)[1])


async def summary(session: AsyncSession, user_id: uuid.UUID, batch_limit: int = BATCH_LIMIT) -> dict:
    """Counts per stage overall and per batch: one grouped query over the user's tasks, then the batch names."""
    stage = stage_expr().label("stage")
    plain = and_(AITask.mail_import_id.is_(None), AITask.statement_import_id.is_(None))
    day = case((plain, _day_expr())).label("day")
    kind = case((plain, _kind_expr())).label("kind")
    rows = (
        await session.execute(
            select(
                AITask.mail_import_id,
                AITask.statement_import_id,
                day,
                kind,
                stage,
                func.count(),
                func.min(AITask.created_at),
                func.min(AITask.processed_at),
                func.max(AITask.processed_at),
            )
            .where(AITask.user_id == user_id)
            .group_by(AITask.mail_import_id, AITask.statement_import_id, day, kind, stage)
        )
    ).all()

    overall = dict.fromkeys(STAGES, 0)
    batches: dict[str, dict] = {}
    for mail_id, statement_id, d, k, st, n, started, first_done, last_done in rows:
        overall[st] += n
        if mail_id is not None:
            key, bkind = f"mail_import:{mail_id}", "mail_import"
        elif statement_id is not None:
            key, bkind = f"statement:{statement_id}", "statement"
        else:
            key, bkind = f"day:{k}:{d.isoformat()}", k
        b = batches.setdefault(
            key,
            {
                "id": key,
                "kind": bkind,
                "day": d.isoformat() if d is not None else None,
                "label": None,
                "started_at": started,
                "first_done_at": None,
                "last_done_at": None,
                "total": 0,
                "counts": dict.fromkeys(STAGES, 0),
                "import_status": None,
                "import_total": None,
            },
        )
        b["total"] += n
        b["counts"][st] += n
        b["started_at"] = min(b["started_at"], started)
        # the pace of what has finished: only a finished item carries a processed_at that means "done"
        if first_done is not None and st not in ("waiting", "reading"):
            b["first_done_at"] = first_done if b["first_done_at"] is None else min(b["first_done_at"], first_done)
            b["last_done_at"] = last_done if b["last_done_at"] is None else max(b["last_done_at"], last_done)
    # A mail import still uploading, queued or reading its file is running even when every task so far is done.
    mail_ids = [_batch_ident(k) for k, v in batches.items() if v["kind"] == "mail_import"]
    if mail_ids:
        info = {
            i: (st, t)
            for i, st, t in (
                await session.execute(
                    select(MailImport.id, MailImport.status, MailImport.total).where(
                        MailImport.user_id == user_id, MailImport.id.in_(mail_ids)
                    )
                )
            ).all()
        }
        for key, v in batches.items():
            if v["kind"] == "mail_import":
                v["import_status"], v["import_total"] = info.get(_batch_ident(key), (None, None))
    for v in batches.values():
        v["running"] = v["counts"]["waiting"] + v["counts"]["reading"] > 0 or v["import_status"] in IMPORT_RUNNING

    ordered = sorted(batches.values(), key=lambda b: (not b["running"], -b["started_at"].timestamp()))
    shown = ordered[:batch_limit]
    statement_ids = [_batch_ident(b["id"]) for b in shown if b["kind"] == "statement"]
    if statement_ids:
        names = dict(
            (
                await session.execute(
                    select(StatementImport.id, StatementImport.filename).where(
                        StatementImport.user_id == user_id, StatementImport.id.in_(statement_ids)
                    )
                )
            ).all()
        )
        for b in shown:
            if b["kind"] == "statement":
                b["label"] = names.get(_batch_ident(b["id"]))
    return {
        "stages": overall,
        "total": sum(overall.values()),
        "batches": shown,
        "more_batches": max(len(ordered) - len(shown), 0),
        "now": datetime.now(timezone.utc),
    }
