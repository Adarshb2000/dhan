"""ai_tasks queue protocol. The table IS the queue (no Redis/Celery).

Claim is a short transaction: lock one queued row with SKIP LOCKED, flip it to
processing, COMMIT. Processing then happens with no row lock held, so the LLM
call never blocks other workers or the enqueue side.
"""

import os
import socket
import uuid
from decimal import Decimal

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AITask, InboxMessage

# raw_input of a mail-origin task (see app.ai.service.ENCRYPTED_PREFIX; duplicated to avoid an import cycle).
_ENCRYPTED_LIKE = "enc:v1:%"

ERROR_MESSAGE_LIMIT = 2000


def make_worker_id() -> str:
    """Stable for the process lifetime: hostname-pid."""
    return f"{socket.gethostname()}-{os.getpid()}"


async def claim_next(session: AsyncSession, worker_id: str) -> AITask | None:
    stmt = (
        select(AITask)
        .where(AITask.status == "queued")
        .order_by(AITask.priority, AITask.created_at, AITask.id)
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
            processed_at=func.now(),
            # Mail-origin input and a statement page's text are erased once processed; everything else is kept.
            raw_input=case(
                (or_(AITask.raw_input.like(_ENCRYPTED_LIKE), AITask.type == "statement_page"), None), else_=AITask.raw_input
            ),
        ),
    )


async def fail(session: AsyncSession, task_id: uuid.UUID, worker_id: str, error_message: str) -> None:
    await _finish(
        session,
        task_id,
        worker_id,
        dict(status="failed", error_message=error_message[:ERROR_MESSAGE_LIMIT], processed_at=func.now()),
    )


async def recover_stale_tasks(session: AsyncSession, worker_id: str, single_instance: bool) -> int:
    """Requeue tasks stuck in 'processing' (crash / failed failure-path).

    single_instance=True: every processing task is requeued (the one worker
    that could own them is us; a container restart changes the worker id).
    False: only tasks claimed by this worker id; other workers' tasks are
    never touched.
    """
    stmt = update(AITask).where(AITask.status == "processing")
    if not single_instance:
        stmt = stmt.where(AITask.claimed_by == worker_id)
    result = await session.execute(stmt.values(status="queued", claimed_by=None))
    await session.commit()
    return result.rowcount or 0


async def recover_own_tasks(session: AsyncSession, worker_id: str) -> int:
    """Per-id crash recovery (multi-worker mode)."""
    return await recover_stale_tasks(session, worker_id, single_instance=False)
