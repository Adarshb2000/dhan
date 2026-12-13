"""One-time sweep for upcoming-debit notices already waiting in Review (Phase 22.15), run from the ai-worker loop.

Before 22.15 a bank reminder like "There is an upcoming E-mandate of INR 299.00 ... will be debited on ..." was booked
as a spend. This sweep runs ONCE, built like the card notice sweep (22.11): the first run claims a fixed marker and
records its time as the cutoff, so only transactions created before it are considered. Every PENDING SMS/email expense
whose STORED text (description, merchant, and the SMS body while the task still holds it) reads like such a notice is
discarded exactly as the Discard button does it (inside a savepoint with the task's mark) and its task is marked
``upcoming_debit_notice``. Confirmed transactions and tasks the owner overrode are never touched. A mail's text is
erased once read, so only a stored subject or merchant can reveal an old mail notice. Only counts are logged.

Bounded, owner by owner, resumable: an owner gets a "done" marker once their sweep finished without hitting the cap;
a timeout or a cap leaves the rest for a later IST day (a daily gate). When every owner is done a "finished" marker
ends it for good. Never raises.
"""

import asyncio
import logging
from datetime import datetime, time, timezone

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import debit_notice
from app.ai import duplicates as dup
from app.ai import service as ai_service
from app.investments import service as investments
from app.models import AITask, JobRun, Transaction
from app.review import service as review
from app.timeutil import IST

logger = logging.getLogger("ai-worker.debit-notice")

JOB = "debit_notice_sweep"  # its time is the cutoff; claimed once, ever
DAY_GATE = "debit_notice_sweep:day"
FINISHED = "debit_notice_sweep:finished"
DONE = "debit_notice_sweep:done:"
EPOCH = datetime(1970, 1, 2, tzinfo=timezone.utc)  # a marker wins against this only when it never ran
OVERALL_TIMEOUT = 120.0
CAP = 200  # transactions looked at per owner and run, newest first
MAX_USERS = 100  # owners per run; the rest wait for the next day

# A cheap pre-filter in SQL; the Python rule decides.
_WORDS_SQL = r"(upcoming|pre[ -]?debit|(will|to) (be|get) (auto[ -]?)?(debited|deducted)|scheduled (to|for)|will be (processed|charged))"


def _waiting(cutoff: datetime) -> list:
    return [
        Transaction.status == "pending_review",
        Transaction.type == "expense",
        Transaction.ai_source.in_(("email", "sms")),
        Transaction.ai_task_id.is_not(None),
        Transaction.created_at <= cutoff,
        or_(Transaction.description.op("~*")(_WORDS_SQL), AITask.raw_input.op("~*")(_WORDS_SQL)),
    ]


async def _marker(session: AsyncSession, name: str) -> datetime | None:
    return (await session.execute(select(JobRun.last_run_at).where(JobRun.name == name))).scalar_one_or_none()


async def _pending_users(session_maker: async_sessionmaker[AsyncSession], cutoff: datetime) -> list:
    async with session_maker() as session:
        done = {
            n[len(DONE):] for n in (await session.execute(select(JobRun.name).where(JobRun.name.like(f"{DONE}%")))).scalars()
        }
        users = (
            await session.execute(
                select(Transaction.user_id)
                .join(AITask, AITask.id == Transaction.ai_task_id)
                .where(*_waiting(cutoff))
                .distinct()
                .order_by(Transaction.user_id)
            )
        ).scalars()
        return [u for u in users if str(u) not in done]


def _body(task_type: str, raw_input: str | None) -> str | None:
    """An SMS keeps its body in raw_input; a mail's is encrypted or erased."""
    if task_type != "sms" or not raw_input:
        return None
    try:
        return str(ai_service.load_raw_input(raw_input).get("body") or "")
    except (ValueError, TypeError):
        return None


async def sweep_user(session: AsyncSession, user_id, cutoff: datetime | None = None) -> tuple[int, bool]:
    """Discard this user's waiting notice transactions. Returns (how many were discarded, whether the owner is finished
    because the cap did not cut the list short)."""
    cutoff = cutoff or datetime.now(timezone.utc)
    rows = (
        await session.execute(
            select(Transaction.id, Transaction.description, AITask.id, AITask.parsed_result, AITask.type, AITask.raw_input)
            .join(AITask, AITask.id == Transaction.ai_task_id)
            .where(*_waiting(cutoff), Transaction.user_id == user_id, AITask.user_id == user_id)
            .order_by(Transaction.created_at.desc(), Transaction.id)
            .limit(CAP)
        )
    ).all()
    await session.commit()  # end the read's transaction
    done = 0
    for tx_id, description, task_id, parsed, task_type, raw_input in rows:
        parsed = parsed or {}
        if parsed.get(debit_notice.FLAG) or not debit_notice.is_waiting_notice(description, parsed.get("merchant"), _body(task_type, raw_input)):
            continue  # the owner said "not a reminder": never swept
        try:
            await dup.lock_user(session, user_id)  # first, before any row lock, as every other actor does
            task = (
                await session.execute(
                    select(AITask)
                    .where(AITask.id == task_id, AITask.user_id == user_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            if (task.parsed_result or {}).get(debit_notice.FLAG) or task.linked_transaction_id != tx_id:
                await session.rollback()  # changed since the read: leave it
                continue
            async with session.begin_nested():  # the mark and the discard are one unit
                task.parsed_result = {**(task.parsed_result or {}), "unlinked_reason": debit_notice.REASON}
                await review.discard_transaction(session, user_id, tx_id, commit=False)
            await session.commit()
            done += 1
        except Exception as exc:  # noqa: BLE001 - a split or pairing refuses the discard; logged without any content
            await session.rollback()
            logger.info("debit notice left in Review (%s)", exc.__class__.__name__)
    return done, len(rows) < CAP


async def run_if_due(session_maker: async_sessionmaker[AsyncSession], *, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    try:
        midnight = datetime.combine(now.astimezone(IST).date(), time(0, 0), tzinfo=IST)
        async with session_maker() as session:
            if await _marker(session, FINISHED) is not None:
                return False
            if not await investments.try_mark_run(session, DAY_GATE, now, midnight):
                return False  # already ran today
            await investments.try_mark_run(session, JOB, now, EPOCH)  # wins only the very first time
            cutoff = await _marker(session, JOB)
        users = await _pending_users(session_maker, cutoff)
        total = 0
        for user_id in users[:MAX_USERS]:
            async with session_maker() as session:
                discarded, finished = await sweep_user(session, user_id, cutoff)
                total += discarded
                if finished:
                    await investments.try_mark_run(session, f"{DONE}{user_id}", now, EPOCH)
        if len(users) <= MAX_USERS and not await _pending_users(session_maker, cutoff):
            async with session_maker() as session:
                await investments.try_mark_run(session, FINISHED, now, EPOCH)
        logger.info("upcoming debit notices: %d discarded", total)
        return True
    except Exception:  # noqa: BLE001 - the scheduler must never die
        logger.exception("upcoming debit notice sweep failed")
        return False


async def run_if_due_bounded(session_maker: async_sessionmaker[AsyncSession], *, timeout: float = OVERALL_TIMEOUT) -> bool:
    try:
        async with asyncio.timeout(timeout):
            return await run_if_due(session_maker)
    except TimeoutError:
        logger.warning("upcoming debit notice sweep timed out after %.0fs; the rest waits for the next day", timeout)
        return False
