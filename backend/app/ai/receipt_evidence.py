"""Phase 18.2: receipts as evidence, and the receipt-to-receipt duplicate rules.

A receipt that books a transaction, or merges into a bank transaction, leaves one ``kind='receipt'`` evidence row:
file hash, amount, printed moment (IST, minute precision, or the day alone), card last four, payment method and the
reference read from the slip text by regex. The reference never takes the UPI key (the index skips receipts): it
is only compared for equality, and only when the bank side holds the same twelve digits.

Two receipts are a POSSIBLE duplicate (never merged by themselves; Review decides) when
1. they are the same file (SHA-256), or
2. they have the same total on the same Indian day.
"""

import uuid
from datetime import date as Date, datetime, time as Time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import duplicates as dup
from app.ai.parsing import IST, day_stamp, ist_moment
from app.models import AITask, Transaction, TransactionEvidence

RECEIPT_TIME_SOURCE = "receipt_print"
SAME_FILE_REASON = "This is the same file as a receipt already added (identical bytes). Photographing or buying twice gives different files."
MERGE_MARK = {"receipt_merge": True}  # a receipt merged into a bank transaction: undone from the receipt, not from Sources


def receipt_moment(day: Date, printed: Time | None) -> tuple[datetime, str, str]:
    """(moment, precision, source) of a receipt. The printed time makes a minute-precision moment in India; a
    receipt with no printed time is the day alone (noon IST, like every other date-only row)."""
    if printed is None:
        return day_stamp(day), "day", RECEIPT_TIME_SOURCE
    return ist_moment(day, printed.replace(second=0, microsecond=0)), "minute", RECEIPT_TIME_SOURCE


def printed_time_of(parsed: dict) -> Time | None:
    raw = parsed.get("printed_time")
    if not isinstance(raw, str):
        return None
    try:
        hour, minute = raw.split(":")[:2]
        return Time(int(hour), int(minute))
    except ValueError:
        return None


def _day_of(parsed: dict) -> Date | None:
    try:
        return Date.fromisoformat(str(parsed.get("date") or parsed.get("date_assumed")))
    except ValueError:
        return None


def candidate_from_result(
    task: AITask, parsed: dict, *, account_id: uuid.UUID | None, currency: str, tx_type: str = "expense",
) -> dup.Candidate | None:
    """The evidence a finished receipt task stands for, from what the task stored. None when it read no total or date."""
    try:
        amount = Decimal(str(parsed["total_amount"]))
    except (KeyError, ArithmeticError, ValueError):
        return None
    day = _day_of(parsed)
    if day is None:
        return None
    # A date the receipt did not print was assumed: no printed time is trusted with it.
    printed = None if parsed.get("date_assumed") else printed_time_of(parsed)
    moment, precision, source = receipt_moment(day, printed)
    return dup.Candidate(
        user_id=task.user_id,
        kind="receipt",
        amount=amount,
        currency=currency,
        direction="debit",
        account_id=account_id,
        occurred_at=moment,
        precision=precision,
        time_source=source,
        last_four=parsed.get("card_last_four"),
        merchant=parsed.get("store_name"),
        rrn=parsed.get("rrn"),
        file_sha256=parsed.get("file_sha256"),
        method=parsed.get("payment_method"),
        task_id=task.id,
        tx_type=tx_type,
        source_account_id=account_id,
        description=(parsed.get("store_name") or "Receipt")[:500],
    )


async def _own_evidence(session: AsyncSession, task_id: uuid.UUID) -> TransactionEvidence | None:
    return (
        await session.execute(
            select(TransactionEvidence)
            .where(TransactionEvidence.task_id == task_id, TransactionEvidence.kind == "receipt", TransactionEvidence.separated.is_(False))
            .order_by(TransactionEvidence.created_at)
            .limit(1)
            .with_for_update()
        )
    ).scalars().first()


async def attach_to_bank(session: AsyncSession, task: AITask, target: Transaction) -> None:
    """The receipt merged into ``target``: its evidence now lives on that transaction (created if the receipt had
    no transaction of its own). Flushes."""
    row = await _own_evidence(session, task.id)
    if row is None:
        c = candidate_from_result(
            task, task.parsed_result or {}, account_id=target.source_account_id, currency=target.currency
        )
        if c is None:
            return
        row = dup.evidence_row(c, target.id, "duplicate")
        session.add(row)
    else:
        row.transaction_id = target.id
        row.account_id = target.source_account_id
        row.link = "duplicate"
        row.possible_of = row.possible_reason = None
    row.merge = dict(MERGE_MARK)
    await session.flush()


async def detach_from_bank(session: AsyncSession, task: AITask, target_id: uuid.UUID, restored: Transaction | None) -> None:
    """The merge was undone: the evidence goes back to the receipt's own transaction, or goes away when there is none."""
    row = (
        await session.execute(
            select(TransactionEvidence).where(
                TransactionEvidence.task_id == task.id, TransactionEvidence.kind == "receipt",
                TransactionEvidence.transaction_id == target_id, TransactionEvidence.link == "duplicate",
            )
        )
    ).scalars().first()
    if row is None:
        return
    if restored is not None:
        row.transaction_id = restored.id
        row.link = "primary"
        row.merge = None
    else:
        await session.delete(row)
    await session.flush()


# --------------------------------------------------------------------------- receipt to receipt


def _task_hit(task: AITask, rule: str, reason: str) -> dup.Hit:
    """A twin that has no evidence row: a stand-in evidence carries the transaction it waits on (None when it has none)."""
    return dup.Hit("possible", rule, TransactionEvidence(transaction_id=_twin_task_id(task), task_id=task.id), reason)


def _clock(value: datetime) -> str:
    return value.astimezone(IST).strftime("%H:%M")


def _twin_task_id(task: AITask) -> uuid.UUID | None:
    return task.linked_transaction_id or task.matched_transaction_id


async def _task_twins(session: AsyncSession, c: dup.Candidate, day: Date) -> list[AITask]:
    """Receipts with no evidence row (a possible match still waiting, or one nobody could book yet) that are the same
    file, or have the same total on the same day. Read from what the task stored."""
    has_evidence = exists().where(TransactionEvidence.task_id == AITask.id, TransactionEvidence.kind == "receipt")
    sha = AITask.parsed_result["file_sha256"].astext
    same_day = and_(
        AITask.parsed_result["total_amount"].astext == str(c.amount),
        func.coalesce(AITask.parsed_result["date"].astext, AITask.parsed_result["date_assumed"].astext) == day.isoformat(),
    )
    wanted = or_(sha == c.file_sha256, same_day) if c.file_sha256 else same_day
    return list(
        (
            await session.execute(
                select(AITask).where(
                    AITask.user_id == c.user_id, AITask.type == "receipt", AITask.status == "completed",
                    AITask.id.is_distinct_from(c.task_id), ~has_evidence,
                    AITask.parsed_result["dismissed"].as_boolean().is_not(True),
                    AITask.parsed_result["merge"]["merged"].as_boolean().is_not(True),
                    # Only receipts really waiting: a possible match, or one nobody could book yet. A receipt that was
                    # booked and whose transaction the user then deleted has neither, and is not a twin.
                    or_(AITask.matched_transaction_id.is_not(None), AITask.parsed_result["unlinked_reason"].astext.is_not(None)),
                    wanted,
                ).order_by(AITask.created_at, AITask.id)
            )
        ).scalars().all()
    )


async def find_twin(session: AsyncSession, c: dup.Candidate, *, not_these: frozenset[uuid.UUID] = frozenset()) -> dup.Hit | None:
    """An earlier receipt this one might be the same as: the same file, else the same total on the same Indian day.
    Only a possible duplicate, never merged by itself. Reads only; the caller holds the user's duplicate lock.
    ``not_these``: the mails about this very purchase (Phase 22.27); an invoice is no copy of the mail that carried it."""
    day = c.occurred_at.astimezone(IST).date()
    start = datetime.combine(day, Time.min, tzinfo=IST)
    end = start + timedelta(days=1)
    same_day = and_(TransactionEvidence.amount == c.amount, TransactionEvidence.occurred_at >= start, TransactionEvidence.occurred_at < end)
    wanted = or_(same_day, TransactionEvidence.file_sha256 == c.file_sha256) if c.file_sha256 else same_day
    rows = (
        await session.execute(
            select(TransactionEvidence)
            .join(Transaction, Transaction.id == TransactionEvidence.transaction_id)
            .where(
                TransactionEvidence.user_id == c.user_id,
                TransactionEvidence.kind == "receipt",
                TransactionEvidence.separated.is_(False),
                TransactionEvidence.method.is_distinct_from("deposit"),  # a fixed deposit advice is no receipt (Phase 19.2)
                TransactionEvidence.task_id.is_distinct_from(c.task_id),
                Transaction.status != "discarded",
                wanted,
            )
            .order_by(TransactionEvidence.created_at, TransactionEvidence.id)
        )
    ).scalars().all()
    rows = [e for e in rows if e.task_id not in not_these]
    same_file = [e for e in rows if c.file_sha256 and e.file_sha256 == c.file_sha256]
    if not same_file:
        waiting = [t for t in await _task_twins(session, c, day) if t.id not in not_these]
        file_twins = [t for t in waiting if c.file_sha256 and (t.parsed_result or {}).get("file_sha256") == c.file_sha256]
        if file_twins:
            return _task_hit(file_twins[0], "same_file", SAME_FILE_REASON)
        if waiting and not [e for e in rows if e.currency == c.currency and e.amount == c.amount]:
            return _task_hit(waiting[0], "receipt_twin", "Same receipt total on the same day as one still waiting in Review.")
    if same_file:
        return dup.Hit(
            "possible", "same_file", same_file[0],
            SAME_FILE_REASON,
        )
    twins = [e for e in rows if e.currency == c.currency and e.amount == c.amount]
    if not twins:
        return None

    def distance(e: TransactionEvidence) -> timedelta:
        timed = c.precision == "minute" and e.time_precision == "minute"
        return abs(c.occurred_at - e.occurred_at) if timed else timedelta(days=1)

    twins.sort(key=lambda e: (distance(e), e.created_at))
    e = twins[0]
    if c.precision == "minute" and e.time_precision == "minute":
        times = f"printed {_clock(c.occurred_at)} here and {_clock(e.occurred_at)} there"
    else:
        times = "at least one has no printed time"
    return dup.Hit("possible", "receipt_twin", e, f"Same receipt total on the same day; {times}.")
