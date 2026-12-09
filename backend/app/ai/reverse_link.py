"""Phase 17.3: link a receipt to its bank transaction when the receipt arrived FIRST.

The forward path (``receipt_processor.process_receipt``) matches a receipt against bank
transactions that already exist. This is the mirror: a new bank transaction (SMS, email or
statement row) looks for receipts that were processed before it. The scoring and the
auto-merge / potential / tie decision are the forward path's (``score_match`` / ``decide``),
and the merge is ``merge_receipt_into``, so undo works as it always has.

It runs on the caller's session, in the caller's DB transaction (flushes only; the caller commits
with the bank transaction). Candidate rows are locked ``FOR UPDATE SKIP LOCKED``: a receipt another
worker or a review action holds right now is left alone, so two completions never double-merge.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import date as Date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import Numeric, cast, delete, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import transaction_matcher as matcher
from app.ai.parsing import IST
from app.models import AITask, Split, Transaction, TransactionTag

logger = logging.getLogger(__name__)

# A receipt that completed without a transaction, with its total known.
UNLINKED_REASONS = ("no_account", "currency_mismatch")


@dataclass
class _Candidate:
    task: AITask
    own: Transaction | None  # the receipt's own pending/confirmed transaction, if it made one
    total: Decimal
    day: Date
    touched: bool = False  # the user confirmed or edited the receipt's own transaction


def _window(day: Date) -> tuple[datetime, datetime]:
    start = datetime.combine(day - timedelta(days=matcher.DATE_TOLERANCE_DAYS), time.min, tzinfo=IST)
    end = datetime.combine(day + timedelta(days=matcher.DATE_TOLERANCE_DAYS + 1), time.min, tzinfo=IST)
    return start, end


def _is_open(task: AITask) -> bool:
    """Not dismissed and not already merged / flagged as a potential match."""
    parsed = task.parsed_result or {}
    return task.matched_transaction_id is None and parsed.get("dismissed") is not True and "merge" not in parsed


async def _candidates(session: AsyncSession, tx: Transaction) -> tuple[list[_Candidate], bool]:
    """(candidates, skipped): ``skipped`` is True when a fitting receipt was locked by someone else."""
    tx_day = matcher._utc_date(tx.date)
    tx_total = Decimal(tx.total_amount)
    start, end = _window(tx_day)
    # The receipt total may differ from the bank amount by the tolerance, so widen the amount filter both ways.
    low = tx_total / (1 + matcher.AMOUNT_TOLERANCE)
    high = tx_total / (1 - matcher.AMOUNT_TOLERANCE)
    found: list[_Candidate] = []
    skipped = False

    # 1. Receipts that made their own transaction (transaction row first, then task: the review lock order).
    own_where = (
        Transaction.user_id == tx.user_id,
        Transaction.id != tx.id,
        Transaction.type == "expense",
        Transaction.ai_source == "receipt",
        Transaction.status.in_(("pending_review", "confirmed")),
        Transaction.ai_task_id.is_not(None),
        Transaction.currency == tx.currency,
        Transaction.source_account_id == tx.source_account_id,
        Transaction.total_amount >= low,
        Transaction.total_amount <= high,
        Transaction.date >= start,
        Transaction.date < end,
        ~exists().where(Split.transaction_id == Transaction.id),
    )
    owns = (
        (
            await session.execute(
                select(Transaction).where(*own_where).with_for_update(skip_locked=True).execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    all_own = (await session.execute(select(func.count()).select_from(Transaction).where(*own_where))).scalar_one()
    skipped = all_own > len(owns)
    if owns:
        tagged = set(
            (
                await session.execute(
                    select(TransactionTag.transaction_id).where(TransactionTag.transaction_id.in_([o.id for o in owns]))
                )
            ).scalars()
        )
        tasks = {
            t.id: t
            for t in (
                await session.execute(
                    select(AITask)
                    .where(
                        AITask.id.in_([o.ai_task_id for o in owns]),
                        AITask.user_id == tx.user_id,
                        AITask.type == "receipt",
                        AITask.status == "completed",
                    )
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        }
        for own in owns:
            task = tasks.get(own.ai_task_id)
            if task is None:
                skipped = True  # its task row is locked elsewhere
                continue
            if task.linked_transaction_id == own.id and _is_open(task):
                touched = (
                    own.status == "confirmed"
                    or own.updated_at > own.created_at
                    or own.notes is not None
                    or own.id in tagged
                )
                found.append(_Candidate(task, own, Decimal(own.total_amount), matcher._utc_date(own.date), touched))

    # 2. Receipts that completed with a total but no transaction.
    total_text = AITask.parsed_result["total_amount"].astext
    unlinked_where = (
        AITask.user_id == tx.user_id,
        AITask.type == "receipt",
        AITask.status == "completed",
        AITask.linked_transaction_id.is_(None),
        AITask.matched_transaction_id.is_(None),
        AITask.parsed_result["unlinked_reason"].astext.in_(UNLINKED_REASONS),
        total_text.op("~")(r"^[0-9]+(\.[0-9]+)?$"),  # guards the cast below
        cast(total_text, Numeric(15, 2)) >= low,
        cast(total_text, Numeric(15, 2)) <= high,
    )
    unlinked = (
        (
            await session.execute(
                select(AITask).where(*unlinked_where).with_for_update(skip_locked=True).execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    all_unlinked = (await session.execute(select(func.count()).select_from(AITask).where(*unlinked_where))).scalar_one()
    skipped = skipped or all_unlinked > len(unlinked)
    for task in unlinked:
        parsed = task.parsed_result or {}
        if not _is_open(task):
            continue
        try:
            total = Decimal(str(parsed["total_amount"]))
            day = Date.fromisoformat(str(parsed.get("date") or parsed.get("date_assumed")))
        except (InvalidOperation, ValueError, KeyError):
            continue
        if parsed.get("currency") and parsed["currency"] != tx.currency:
            continue
        if parsed.get("account_id") and parsed["account_id"] != str(tx.source_account_id):
            continue
        found.append(_Candidate(task, None, total, day))
    return found, skipped


def _flag_potential(c: _Candidate, score: Decimal, tie: bool, tx_id: uuid.UUID) -> None:
    # The shape the forward path writes, so the Review "possible match" card needs nothing new.
    parsed = dict(c.task.parsed_result or {})
    parsed["merge"] = {
        "merged": False,
        "score": str(score),
        "tie": tie,
        "candidate_ids": [str(tx_id)] if tie else [],
        "has_splits": False,
        "reverse": True,
    }
    if c.own is None:
        parsed.pop("unlinked_reason", None)  # it now waits as a possible match, not as unlinked
    c.task.parsed_result = parsed
    c.task.matched_transaction_id = tx_id


async def _auto_merge(session: AsyncSession, c: _Candidate, tx: Transaction, score: Decimal) -> None:
    # Raises MergeConflict before writing anything, so the caller can fall back to a possible match.
    snapshot = await matcher.snapshot_transaction(session, c.own) if c.own is not None else None
    await matcher.merge_receipt_into(session, c.task, tx, auto=True, score=score)
    parsed = dict(c.task.parsed_result or {})
    parsed.pop("unlinked_reason", None)
    record = {**parsed["merge"], "reverse": True}
    if c.own is not None:
        record["replaced_transaction_id"] = str(c.own.id)
        record["own_snapshot"] = snapshot  # so undo can bring the receipt's own transaction back
    parsed["merge"] = record
    c.task.parsed_result = parsed
    if c.own is not None:
        # The bank transaction is the one kept; the receipt's own copy goes away in the same DB transaction.
        c.task.linked_transaction_id = None
        await session.flush()
        await session.execute(delete(Transaction).where(Transaction.id == c.own.id))
        session.expunge(c.own)
    await session.flush()


async def link_receipts(session: AsyncSession, tx: Transaction) -> uuid.UUID | None:
    """Link a receipt that arrived before ``tx`` to it. Returns the merged receipt task id, if any.

    ``tx`` must already be flushed with its components. Only expenses carry a receipt. A linking
    problem never raises: the bank transaction must still be created (the savepoint undoes the attempt).
    Callers read ``tx.id`` BEFORE calling, as a rolled-back savepoint expires loaded objects.
    """
    if tx.type != "expense" or tx.ai_source == "receipt" or tx.status == "discarded" or tx.source_account_id is None:
        return None
    tx_id = tx.id
    try:
        async with session.begin_nested():
            return await _link(session, tx)
    except Exception:  # noqa: BLE001
        logger.warning("reverse receipt link failed for transaction %s", tx_id, exc_info=True)
        return None


async def _link(session: AsyncSession, tx: Transaction) -> uuid.UUID | None:
    candidates, skipped = await _candidates(session, tx)
    if not candidates:
        return None
    here = matcher.MatchCandidate(tx.id, Decimal(tx.total_amount), tx.date, False)
    scored = []
    for c in candidates:
        decision = matcher.decide(c.total, c.day, [here])
        if decision.action != "none":
            scored.append((c, decision))
    if not scored:
        return None
    best = max(d.score for _, d in scored)
    top = sorted(
        (pair for pair in scored if pair[1].score == best),
        key=lambda p: (
            abs(Decimal(tx.total_amount) - p[0].total),
            abs((matcher._utc_date(tx.date) - p[0].day).days),
            str(p[0].task.id),
        ),
    )
    if len(top) > 1:  # several receipts fit one bank transaction equally: never guess
        for c, d in top:
            _flag_potential(c, d.score, True, tx.id)
        await session.flush()
        return None
    c, d = top[0]
    # Never auto-merge a receipt transaction the user confirmed or edited (status, edit time, notes, tags), nor
    # when a fitting receipt was locked by someone else (it might be a tie partner we cannot see).
    if d.action == "auto_merge" and not c.touched and not skipped:
        try:
            await _auto_merge(session, c, tx, d.score)
            return c.task.id
        except matcher.MergeConflict:
            pass  # fall back to a possible match
    _flag_potential(c, d.score, False, tx.id)
    await session.flush()
    return None
