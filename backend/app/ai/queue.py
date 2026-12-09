"""ai_tasks queue protocol. The table IS the queue (no Redis/Celery).

Claim is a short transaction: lock one queued row with SKIP LOCKED, flip it to
processing, COMMIT. Processing then happens with no row lock held, so the LLM
call never blocks other workers or the enqueue side.
"""

import os
import socket
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AITask, InboxMessage

# raw_input of a mail-origin task (see app.ai.service.ENCRYPTED_PREFIX; duplicated to avoid an import cycle).
_ENCRYPTED_LIKE = "enc:v1:%"

ERROR_MESSAGE_LIMIT = 2000
PUSH_BACK = timedelta(seconds=30)  # a task whose user's duplicate lock was busy waits this long before it can be claimed again
CLOCK_GRACE = timedelta(seconds=2)  # queued_at is written by the app or the DB clock: a hair of slack


def make_worker_id() -> str:
    """Stable for the process lifetime: hostname-pid."""
    return f"{socket.gethostname()}-{os.getpid()}"


# Switching models costs a model load (tens of seconds on a small GPU), so it is done rarely:
# the worker stays on its model while that model has work, unless the other model's work has waited this long.
OTHER_MODEL_MAX_WAIT = timedelta(minutes=10)
# After a switch the worker stays at least this long before a waiting task may force the next one. With
# both models backlogged this makes it swap once per OTHER_MODEL_MAX_WAIT, not on every task.
MIN_MODEL_DWELL = OTHER_MODEL_MAX_WAIT


def _claim_rank(current_model: str | None, allow_override: bool):
    """Sort key ahead of (priority, created_at, id): 0 live task of the current model, 1 live task of the
    other model, 2 any task of the current model, 3 any task of the other model. When the oldest-waiting task
    of the other model has waited past OTHER_MODEL_MAX_WAIT (and the worker has held its model for MIN_MODEL_DWELL),
    that model's tasks go first (-1). Waiting is measured from queued_at, not created_at: a receipt that spent
    ten minutes in the OCR queue has just started waiting for the text model."""
    live = AITask.priority == 0
    mine = AITask.model == current_model
    rank = case((and_(live, mine), 0), (live, 1), (mine, 2), else_=3)
    if not allow_override:
        return rank
    overdue = exists().where(
        AITask.status == "queued",
        AITask.model != current_model,
        AITask.queued_at < func.now() - OTHER_MODEL_MAX_WAIT,
    )
    return case((and_(overdue, ~mine), -1), else_=rank)


async def claim_next(
    session: AsyncSession,
    worker_id: str,
    current_model: str | None = None,
    model_since: datetime | None = None,
) -> AITask | None:
    """Claim the next task. ``current_model``: the model of this worker's last claim (the one loaded);
    ``model_since``: when it became current. With no current model the order is plain
    (priority, created_at, id)."""
    order = [AITask.priority, AITask.created_at, AITask.id]
    if current_model is not None:
        held = model_since is None or datetime.now(timezone.utc) - model_since >= MIN_MODEL_DWELL
        order = [_claim_rank(current_model, held), *order]
    stmt = (
        select(AITask)
        .where(AITask.status == "queued", AITask.queued_at <= func.now() + CLOCK_GRACE)  # a pushed-back task waits
        .order_by(*order)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    task = (await session.execute(stmt)).scalar_one_or_none()
    if task is None:
        await session.rollback()  # end the (empty) transaction
        return None
    task.status = "processing"
    task.claimed_by = worker_id
    # Commit releases the row lock and leaves NO open transaction: the session
    # is not touched again here (expire_on_commit=False keeps the attributes
    # readable), so it is not idle-in-transaction during the LLM call.
    await session.commit()
    return task


class TaskLost(Exception):
    """The task is no longer ours (requeued and re-claimed, or already finished)."""


def _owned(task_id: uuid.UUID, worker_id: str):
    return (AITask.id == task_id, AITask.status == "processing", AITask.claimed_by == worker_id)


async def _finish(session: AsyncSession, task_id: uuid.UUID, worker_id: str, values: dict) -> None:
    result = await session.execute(update(AITask).where(*_owned(task_id, worker_id)).values(**values))
    if result.rowcount == 1:
        # The Inbox card follows the task, in the same transaction.
        inbox_status = "processed" if values["status"] == "completed" else "failed"
        await session.execute(
            update(InboxMessage).where(InboxMessage.ai_task_id == task_id).values(status=inbox_status)
        )
    if result.rowcount != 1:
        # Someone requeued/re-claimed it: committing would double-book. Discard
        # everything this session flushed (e.g. the auto-created transaction).
        await session.rollback()
        raise TaskLost(f"task {task_id} is no longer claimed by {worker_id}")
    await session.commit()


async def complete(
    session: AsyncSession,
    task_id: uuid.UUID,
    worker_id: str,
    parsed_result: dict,
    confidence: float | Decimal | None,
    linked_transaction_id: uuid.UUID | None,
    matched_transaction_id: uuid.UUID | None = None,
) -> None:
    """Mark completed and COMMIT — together with anything the caller flushed
    on this session (e.g. the auto-created transaction), atomically.

    Guarded by status='processing' AND claimed_by=worker_id; otherwise raises
    TaskLost and rolls back.
    """
    await _finish(
        session,
        task_id,
        worker_id,
        dict(
            status="completed",
            parsed_result=parsed_result,
            confidence=confidence,
            linked_transaction_id=linked_transaction_id,
            matched_transaction_id=matched_transaction_id,
            error_message=None,
            ocr_text=None,
            processed_at=func.now(),
            # Mail-origin input and a statement page's text are erased once processed; everything else is kept.
            raw_input=case(
                (or_(AITask.raw_input.like(_ENCRYPTED_LIKE), AITask.type == "statement_page"), None), else_=AITask.raw_input
            ),
        ),
    )


async def push_back(session: AsyncSession, task_id: uuid.UUID, worker_id: str, model: str, delay: timedelta) -> None:
    """Queue a task again, but not claimable for ``delay`` (its user's duplicate lock is busy: claiming it again
    at once would wait for the same lock and stall everyone behind it). Same ownership guard as complete()."""
    result = await session.execute(
        update(AITask)
        .where(*_owned(task_id, worker_id))
        .values(status="queued", claimed_by=None, model=model, queued_at=func.now() + delay)
    )
    if result.rowcount != 1:
        await session.rollback()
        raise TaskLost(f"task {task_id} is no longer claimed by {worker_id}")
    await session.commit()


async def requeue_for_model(
    session: AsyncSession, task_id: uuid.UUID, worker_id: str, model: str, values: dict | None = None
) -> None:
    """A stage is done and the task needs the other model: queue it again for ``model`` and COMMIT, together
    with anything the caller flushed on this session. Priority and created_at are kept; queued_at restarts.
    ``values``: other columns to set (e.g. ocr_text). Same ownership guard as complete(): otherwise TaskLost
    and everything flushed is rolled back."""
    result = await session.execute(
        update(AITask)
        .where(*_owned(task_id, worker_id))
        .values(status="queued", claimed_by=None, model=model, queued_at=func.now(), **(values or {}))
    )
    if result.rowcount != 1:
        await session.rollback()
        raise TaskLost(f"task {task_id} is no longer claimed by {worker_id}")
    await session.commit()


async def fail(session: AsyncSession, task_id: uuid.UUID, worker_id: str, error_message: str) -> None:
    await _finish(
        session,
        task_id,
        worker_id,
        dict(status="failed", error_message=error_message[:ERROR_MESSAGE_LIMIT], ocr_text=None, processed_at=func.now()),
    )


async def recover_stale_tasks(session: AsyncSession, worker_id: str, single_instance: bool) -> int:
    """Requeue tasks stuck in 'processing' (crash / failed failure-path).

    A receipt keeps its stage: ``model`` and any stored text were committed together when the stage ended, so
    a task stuck in the text stage requeues for the text model with its text (no second OCR pass), and one
    stuck in the OCR stage reads the file again.

    single_instance=True: every processing task is requeued (the one worker
    that could own them is us; a container restart changes the worker id).
    False: only tasks claimed by this worker id; other workers' tasks are
    never touched.
    """
    stmt = update(AITask).where(AITask.status == "processing")
    if not single_instance:
        stmt = stmt.where(AITask.claimed_by == worker_id)
    result = await session.execute(stmt.values(status="queued", claimed_by=None, queued_at=func.now()))
    await session.commit()
    return result.rowcount or 0


async def recover_own_tasks(session: AsyncSession, worker_id: str) -> int:
    """Per-id crash recovery (multi-worker mode)."""
    return await recover_stale_tasks(session, worker_id, single_instance=False)
