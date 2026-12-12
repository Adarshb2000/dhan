"""One-time sweep for card statement notices already waiting in Review (Phase 22.11), run from the ai-worker loop.

Before 22.11 a mail like "Credit Card Statement for the period ..." was read from its body as one purchase and waits
in Review. This sweep runs ONCE: the first run claims a fixed marker and records its time as the cutoff, so only
transactions created before it are considered (later ones are caught as they are read). Every pending SMS/email
transaction whose STORED description and merchant read like a card statement notice is discarded exactly as the
Discard button does it (inside a savepoint with the task's mark, so both happen or neither), and its task is marked
``card_statement_notice``. Approved transactions and tasks the owner overrode are never touched. No message text
exists (mail text is erased); nothing is stored or logged but counts.

Bounded, owner by owner (ordered by id), and resumable: each owner gets a "done" marker once their sweep finished
without hitting the per-owner cap. A timeout or a cap leaves the remaining owners for a retry on a LATER IST day
(a daily gate); markers are written only after an owner's work committed, so a rollback never spends one. When every
owner is done a "finished" marker ends it for good. Never raises.
"""

import asyncio
import logging
from datetime import datetime, time, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import card_statement
from app.ai import duplicates as dup
from app.investments import service as investments
from app.models import AITask, JobRun, Transaction
from app.review import service as review
from app.timeutil import IST

logger = logging.getLogger("ai-worker.card-notice")

JOB = "card_notice_sweep"  # its time is the cutoff; claimed once, ever
DAY_GATE = "card_notice_sweep:day"
FINISHED = "card_notice_sweep:finished"
DONE = "card_notice_sweep:done:"
EPOCH = datetime(1970, 1, 2, tzinfo=timezone.utc)  # a marker wins against this only when it never ran
OVERALL_TIMEOUT = 120.0
CAP = 200  # transactions looked at per owner and run, newest first
MAX_USERS = 100  # owners per run; the rest wait for the next day

_CARD_SQL = r"(credit\s*card|card\s+statement)"


def _waiting(cutoff: datetime) -> list:
    return [
        Transaction.status == "pending_review",
        Transaction.ai_source.in_(("email", "sms")),
        Transaction.ai_task_id.is_not(None),
        Transaction.created_at <= cutoff,
        Transaction.description.ilike("%statement%"),
        Transaction.description.op("~*")(_CARD_SQL),
    ]


async def _marker(session: AsyncSession, name: str) -> datetime | None:
    return (await session.execute(select(JobRun.last_run_at).where(JobRun.name == name))).scalar_one_or_none()


async def _pending_users(session_maker: async_sessionmaker[AsyncSession], cutoff: datetime) -> list:
    async with session_maker() as session:
        done = {
            n[len(DONE):] for n in (await session.execute(select(JobRun.name).where(JobRun.name.like(f"{DONE}%")))).scalars()
        }
        users = (
            await session.execute(select(Transaction.user_id).where(*_waiting(cutoff)).distinct().order_by(Transaction.user_id))
        ).scalars()
        return [u for u in users if str(u) not in done]


async def sweep_user(session: AsyncSession, user_id, cutoff: datetime | None = None) -> tuple[int, bool]:
    """Discard this user's waiting notice transactions. Returns (how many were discarded, whether the owner is finished
    because the cap did not cut the list short)."""
    cutoff = cutoff or datetime.now(timezone.utc)
    rows = (
        await session.execute(
            select(Transaction.id, Transaction.description, AITask.id, AITask.parsed_result)
            .join(AITask, AITask.id == Transaction.ai_task_id)
            .where(*_waiting(cutoff), Transaction.user_id == user_id, AITask.user_id == user_id)
            .order_by(Transaction.created_at.desc(), Transaction.id)
            .limit(CAP)
        )
    ).all()
    await session.commit()  # end the read's transaction
    done = 0
    for tx_id, description, task_id, parsed in rows:
        if (parsed or {}).get(card_statement.FLAG) or not card_statement.is_waiting_notice(description, (parsed or {}).get("merchant")):
            continue  # the owner said "not a statement": never swept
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
            if (task.parsed_result or {}).get(card_statement.FLAG) or task.linked_transaction_id != tx_id:
                await session.rollback()  # changed since the read: leave it
                continue
            async with session.begin_nested():  # the mark and the discard are one unit
                task.parsed_result = {**(task.parsed_result or {}), "unlinked_reason": card_statement.NOTICE}
                await review.discard_transaction(session, user_id, tx_id, commit=False)
            await session.commit()
            done += 1
        except Exception as exc:  # noqa: BLE001 - a split or pairing refuses the discard; logged without any content
            await session.rollback()
            logger.info("card notice left in Review (%s)", exc.__class__.__name__)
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
        logger.info("card statement notices: %d discarded", total)
        return True
    except Exception:  # noqa: BLE001 - the scheduler must never die
        logger.exception("card statement notice sweep failed")
        return False


async def run_if_due_bounded(session_maker: async_sessionmaker[AsyncSession], *, timeout: float = OVERALL_TIMEOUT) -> bool:
    try:
        async with asyncio.timeout(timeout):
            return await run_if_due(session_maker)
    except TimeoutError:
        logger.warning("card statement notice sweep timed out after %.0fs; the rest waits for the next day", timeout)
        return False
