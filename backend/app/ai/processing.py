"""Processing page support: per-task summary and outcome, retry of failed tasks, queue status.

Nothing here logs or returns message content beyond a short safe preview (SMS: first 80 characters;
receipt: filename; typed email: subject). Mail from the Inbox is sealed, so it shows a fixed label.
"""

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import array, insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import service
from app.ai.wake_retry import is_local_server
from app.config import settings
from app.mail import service as mail_service
from app.models import AITask, InboxMessage, JobRun, Receipt, StatementImport, Transaction
from app.review.service import task_outcome

SMS_PREVIEW = 80
RETRY_LIMIT = 30
RETRY_WINDOW = timedelta(hours=1)
HEALTH_TTL = 15.0
HEALTH_TIMEOUT = httpx.Timeout(2.0, connect=1.0)
HEALTH_OVERALL = 3.0
_health_lock = asyncio.Lock()


class RetryError(Exception):
    pass


class NotRetryable(RetryError):
    """The task is not failed (409)."""


class RetryLimited(RetryError):
    """Too many retries this hour (429)."""


def failure_reason(raw: str | None) -> str:
    """Plain words for a failed task. The raw text stays in error_message for a Details view."""
    head = (raw or "").split(":", 1)[0].strip()
    text = (raw or "").lower()
    # A private task's error is a chain of class names ("LLMError: ConnectError"): look at every one.
    names = [t.strip() for t in (raw or "").split(":") if t.strip().isidentifier()]
    if any(n in ("ConnectError", "ConnectTimeout", "NetworkError", "RemoteProtocolError") for n in names) or "connection attempts failed" in text:
        return "The local model was not reachable. It may still be starting; try again in a few minutes."
    if head == "StatementPageError" and ":" in (raw or ""):
        return (raw or "").split(":", 1)[1].strip()
    if any("timeout" in n.lower() or n == "TimeoutError" for n in names) or "timed out" in text:
        return "The model took too long."
    return "Could not read it."


def _short(text: str, limit: int = SMS_PREVIEW) -> str:
    return "".join(ch if ch.isprintable() else " " for ch in text).strip()[:limit]


def _summary(task: AITask, filename: str | None, from_inbox: bool, chained_from_inbox: bool = False) -> str:
    if task.type == "statement_page":
        return f"Statement page {(task.parsed_result or {}).get('page', '?')}: {filename or 'statement'}"
    if task.type == "receipt":
        name = filename or "Receipt"
        return f"Attachment from Inbox: {name}" if chained_from_inbox else name
    if task.type == "email":
        if from_inbox or service.is_mail_origin(task):
            return "Email from Inbox"
        try:
            subject = str(service.load_raw_input(task.raw_input).get("subject") or "")
        except Exception:  # noqa: BLE001 — a preview must never fail the list
            subject = ""
        return _short(subject) or "Email"
    try:
        body = str(service.load_raw_input(task.raw_input).get("body") or "")
    except Exception:  # noqa: BLE001
        body = ""
    return _short(body) or "SMS"


def _public_result(task: AITask) -> dict | None:
    """A statement page's rows are statement content: they belong to the import, not to this list."""
    if task.type == "statement_page" and task.parsed_result:
        return {k: v for k, v in task.parsed_result.items() if k != "rows"}
    return task.parsed_result


def _stage(task: AITask) -> str | None:
    """A queued receipt or scanned statement page: 'ocr' (waiting to be read) or 'text' (read, waiting for the
    text model). A statement page with a text layer never needs the OCR model: no stage."""
    if task.status != "queued":
        return None
    if task.type == "receipt":
        return task.model
    if task.type == "statement_page" and (task.model == "ocr" or (task.parsed_result or {}).get("ocr")):
        return task.model
    return None


async def decorate(session: AsyncSession, user_id: uuid.UUID, tasks: list[AITask]) -> list[dict]:
    """Dicts ready for AITaskItem: the task columns plus summary, outcome and transaction_id.
    A fixed number of queries however many tasks."""
    if not tasks:
        return []
    ids = [t.id for t in tasks]
    receipts = {
        r.ai_task_id: r
        for r in (
            await session.execute(
                select(Receipt).join(AITask, AITask.id == Receipt.ai_task_id).where(
                    AITask.user_id == user_id, Receipt.ai_task_id.in_(ids)
                )
            )
        ).scalars()
    }
    inbox = set(
        (
            await session.execute(
                select(InboxMessage.ai_task_id).where(InboxMessage.user_id == user_id, InboxMessage.ai_task_id.in_(ids))
            )
        ).scalars()
    )
    # Receipt tasks that were chained from a sealed Inbox mail: the mail lists them in receipt_task_ids.
    receipt_ids = [str(t.id) for t in tasks if t.type == "receipt"]
    chained: set[str] = set()
    if receipt_ids:
        lists = await session.execute(
            select(AITask.parsed_result["receipt_task_ids"])
            .join(InboxMessage, InboxMessage.ai_task_id == AITask.id)
            .where(
                AITask.user_id == user_id,
                InboxMessage.user_id == user_id,
                AITask.parsed_result["receipt_task_ids"].has_any(array(receipt_ids)),
            )
        )
        chained = {str(i) for ids in lists.scalars() for i in (ids or [])} & set(receipt_ids)
    statement_ids = {t.statement_import_id for t in tasks if t.statement_import_id is not None}
    statement_names = {}
    if statement_ids:
        statement_names = dict(
            (
                await session.execute(
                    select(StatementImport.id, StatementImport.filename).where(
                        StatementImport.user_id == user_id, StatementImport.id.in_(statement_ids)
                    )
                )
            ).all()
        )
    tx_ids = {t.linked_transaction_id for t in tasks if t.linked_transaction_id is not None}
    tx_status = {}
    if tx_ids:
        rows = await session.execute(
            select(Transaction.id, Transaction.status).where(Transaction.user_id == user_id, Transaction.id.in_(tx_ids))
        )
        tx_status = {i: s for i, s in rows}
    done = [t for t in tasks if t.status == "completed"]
    locked = await mail_service.locked_receipt_task_ids(session, user_id, done)
    out = []
    for t in tasks:
        receipt = receipts.get(t.id)
        needs_pw = bool(receipt is not None and receipt.needs_password) or mail_service._needs_password(t, locked)
        outcome = task_outcome(
            t, needs_password=needs_pw, tx_confirmed=tx_status.get(t.linked_transaction_id, "confirmed") == "confirmed"
        )
        out.append(
            {
                "id": t.id,
                "type": t.type,
                "status": t.status,
                "parsed_result": _public_result(t),
                "confidence": t.confidence,
                "linked_transaction_id": t.linked_transaction_id,
                "matched_transaction_id": t.matched_transaction_id,
                "error_message": t.error_message,
                "created_at": t.created_at,
                "processed_at": t.processed_at,
                "summary": _summary(
                    t,
                    receipt.original_filename if receipt else statement_names.get(t.statement_import_id),
                    t.id in inbox,
                    str(t.id) in chained,
                ),
                "reason": failure_reason(t.error_message) if t.status == "failed" else None,
                "outcome": outcome,
                "stage": _stage(t),
                "transaction_id": t.linked_transaction_id or t.matched_transaction_id,
            }
        )
    return out


async def list_items(session, user_id, status, task_type, limit, offset) -> list[dict]:
    tasks = await service.list_tasks(session, user_id, status, task_type, limit, offset)
    return await decorate(session, user_id, tasks)


async def get_item(session, user_id, task_id) -> dict:
    task = await service.get_task(session, user_id, task_id)
    return (await decorate(session, user_id, [task]))[0]


# ------------------------------------------------------------------ retry


async def _claim_retry_slot(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> bool:
    """Sliding window of RETRY_LIMIT per hour: each retry takes one expired slot (same pattern as unlock)."""
    not_after = now - RETRY_WINDOW
    for slot in range(RETRY_LIMIT):
        stmt = pg_insert(JobRun).values(name=f"retry:{user_id}:{slot}", last_run_at=now)
        stmt = stmt.on_conflict_do_update(
            index_elements=["name"], set_={"last_run_at": stmt.excluded.last_run_at}, where=JobRun.last_run_at < not_after
        ).returning(JobRun.name)
        if (await session.execute(stmt)).first() is not None:
            return True
    return False


async def retry_task(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> dict:
    # A statement page: the import is locked before the task, as statements.service.refresh_processing does.
    import_id = (
        await session.execute(select(AITask.statement_import_id).where(AITask.id == task_id, AITask.user_id == user_id))
    ).scalar_one_or_none()
    if import_id is not None:
        await session.execute(
            select(StatementImport.id).where(StatementImport.id == import_id, StatementImport.user_id == user_id).with_for_update()
        )
    task = (
        await session.execute(
            select(AITask).where(AITask.id == task_id, AITask.user_id == user_id).with_for_update()
        )
    ).scalar_one_or_none()
    if task is None:
        raise service.AITaskNotFound("Task not found")
    if task.status != "failed":
        await session.rollback()
        raise NotRetryable("Only a failed task can be retried")
    if not await _claim_retry_slot(session, user_id, datetime.now(timezone.utc)):
        await session.rollback()
        raise RetryLimited("Too many retries. Try again later.")
    task.status = "queued"
    task.queued_at = datetime.now(timezone.utc)
    task.ocr_text = None
    if task.type == "receipt":  # a retried receipt reads the file again from the OCR model
        task.model = "ocr"
    elif task.type == "statement_page" and (task.parsed_result or {}).get("ocr"):  # so does a scanned page
        task.model, task.raw_input = "ocr", None
    task.error_message = None
    task.claimed_by = None
    task.processed_at = None
    await session.execute(
        update(InboxMessage).where(InboxMessage.ai_task_id == task.id, InboxMessage.user_id == user_id).values(status="queued")
    )
    if task.statement_import_id is not None:  # the import waits for this page again
        await session.execute(
            update(StatementImport)
            .where(
                StatementImport.id == task.statement_import_id,
                StatementImport.user_id == user_id,
                StatementImport.status == "pending_review",
            )
            .values(status="processing")
        )
    await session.commit()
    return (await decorate(session, user_id, [task]))[0]


# ------------------------------------------------------------------ status

_health_cache: tuple[float, dict[str, str]] | None = None


def reset_health_cache() -> None:
    global _health_cache
    _health_cache = None


def _local_targets() -> dict[str, str]:
    """Health URL of the bundled local model server this install uses (one router serves both
    the text and the OCR model, so one probe). Remote or in-process models: none."""
    urls = []
    if settings.llm_backend.strip().lower() == "openai_compat" and is_local_server(settings.openai_compat_base_url):
        urls.append(settings.openai_compat_base_url)
    if settings.ocr_backend.strip().lower() == "vlm" and is_local_server(settings.ocr_vlm_base_url):
        urls.append(settings.ocr_vlm_base_url)
    return {"llm": _health_url(urls[0])} if urls else {}


def _health_url(base: str) -> str:
    url = httpx.URL(base)
    return str(url.copy_with(path="/health", query=None))


async def _probe(url: str) -> str:
    """ready | idle | down. Neither request loads a model or wakes a sleeping one.
    A 503 (loading or sleeping) is idle, not down. The router answers /health as soon as it runs,
    so a healthy answer is followed by GET /models: a model that is loading (first download or a
    swap) is idle, a model whose last load failed (no network, out of memory) is down."""
    try:
        async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT) as client:
            resp = await asyncio.wait_for(client.get(url), HEALTH_OVERALL)
            if resp.status_code == 200:
                models = await asyncio.wait_for(client.get(str(httpx.URL(url).copy_with(path="/models"))), HEALTH_OVERALL)
    except (httpx.HTTPError, asyncio.TimeoutError):
        return "down"
    if resp.status_code == 503:
        return "idle"
    if resp.status_code != 200:
        return "down"
    return _router_state(models)


def _router_state(resp: httpx.Response) -> str:
    """State from the router's GET /models, for the models text and ocr. Anything unreadable: ready."""
    try:
        entries = resp.json()["data"]
        states = [e["status"] for e in entries if e.get("id") in ("text", "ocr")]
    except (ValueError, KeyError, TypeError):
        return "ready"
    if any(isinstance(st, dict) and st.get("failed") for st in states):
        return "down"
    if any(isinstance(st, dict) and st.get("value") == "loading" for st in states):
        return "idle"
    return "ready"


def _fresh() -> dict[str, str] | None:
    if _health_cache is not None and time.monotonic() - _health_cache[0] < HEALTH_TTL:
        return _health_cache[1]
    return None


async def model_health() -> dict[str, str]:
    """Probes run together; concurrent callers at cache expiry share one probe round."""
    global _health_cache
    cached = _fresh()
    if cached is not None:
        return cached
    async with _health_lock:
        cached = _fresh()
        if cached is not None:
            return cached
        targets = _local_targets()
        states = await asyncio.gather(*(_probe(url) for url in targets.values()))
        result = dict(zip(targets, states))
        _health_cache = (time.monotonic(), result)
        return result


async def get_status(session: AsyncSession, user_id: uuid.UUID) -> dict:
    counts = dict(
        (
            await session.execute(
                select(AITask.status, func.count())
                .where(AITask.user_id == user_id, AITask.status.in_(("queued", "processing")))
                .group_by(AITask.status)
            )
        ).all()
    )
    oldest = (
        await session.execute(
            select(func.min(AITask.created_at)).where(AITask.user_id == user_id, AITask.status == "queued")
        )
    ).scalar_one()
    age = None if oldest is None else max(int((datetime.now(timezone.utc) - oldest).total_seconds()), 0)
    models = await model_health()
    return {
        "queued": counts.get("queued", 0),
        "processing": counts.get("processing", 0),
        "oldest_queued_age_seconds": age,
        "models": models,
        "models_healthy": all(v != "down" for v in models.values()),
    }
