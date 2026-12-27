"""ai-worker entry point: claim -> process -> complete/fail loop.

Run as: python -m app.ai.worker_main

Importing this module has no side effects (logging, signal handlers, provider
construction and DB access all happen inside main()).
"""

import asyncio
import logging
import signal
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.accounts import cash_job
from app.ai import card_notice_job
from app.ai import debit_notice_job
from app.ai import deposits
from app.ai import duplicates as dup
from app.ai import queue
from app.ai.llm import get_llm_provider
from app.ai.llm.base import LLMProvider, SerializedLLM
from app.ai.ocr import get_ocr_provider
from app.ai.ocr.base import OCRProvider
from app.ai.receipt_processor import StageDone, remove_leftover_copies
from app.ai.service import cleanup_mail_attachments, is_mail_origin, process_task
from app.auth import links as auth_links
from app.auth import passkeys as auth_passkeys
from app.auth import requests as auth_requests
from app.config import settings
from app.investments import scheduler as price_scheduler
from app.investments import service as inv_service
from app.mail import importer as mail_importer
from app.investments.service import remove_file

logger = logging.getLogger("ai-worker")

POLL_INTERVAL = float(settings.ai_worker_poll_interval or 15)


def error_chain(exc: BaseException) -> str:
    """Class names only, outermost first, following __cause__ / __context__: "LLMError: ConnectError".
    Never the messages: those can quote private content."""
    names: list[str] = []
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen and len(names) < 6:
        seen.add(id(exc))
        names.append(exc.__class__.__name__)
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return ": ".join(names)


@dataclass
class ModelState:
    """The model the worker used last (the one the router has loaded) and since when."""

    model: str | None = None
    since: datetime | None = None

    def used(self, model: str) -> None:
        if model != self.model:
            self.model, self.since = model, datetime.now(timezone.utc)


async def run_once(
    session_maker: async_sessionmaker[AsyncSession],
    worker_id: str,
    llm: LLMProvider,
    ocr: OCRProvider | None = None,
    state: ModelState | None = None,
) -> bool:
    """Claim and process at most one task. Returns False if the queue was empty.
    ``state`` carries the model of the last claim between calls (see queue.claim_next)."""
    state = state if state is not None else ModelState()
    async with session_maker() as session:
        task = await queue.claim_next(session, worker_id, state.model, state.since)
        if task is None:
            return False
        task_id, task_type, task_model, task_user = task.id, task.type, task.model, task.user_id
        state.used(task_model)
        mail_origin = is_mail_origin(task)
        # Content stays out of logs and error columns: mail, statement pages, and a receipt in its text stage
        # (its stored text can be quoted by a parse error).
        private = mail_origin or task_type == "statement_page" or (task_type == "receipt" and task_model == "text")
        try:
            outcome = await process_task(session, task, llm, ocr)
            if isinstance(outcome, StageDone):  # the receipt is read: it waits for the other model, not complete
                await queue.requeue_for_model(session, task_id, worker_id, outcome.model, outcome.values)
                logger.info("task %s (%s) read by the %s model, queued for the %s model", task_id, task_type, task_model, outcome.model)
                return True
            parsed_result, confidence, linked_id = outcome
            # No lock here: every stage that writes rows takes lock_task itself, before its first write (booking,
            # receipts, chained receipts, holdings imports). A stage that writes only its own task row (a statement
            # page, a dismissed message) must not wait for a long import: the TaskLost guard in complete() covers it.
            await queue.complete(
                session, task_id, worker_id, parsed_result, confidence, linked_id, task.matched_transaction_id
            )
            logger.info("task %s (%s) completed, linked transaction %s", task_id, task_type, linked_id)
            if linked_id is not None and task_type in ("sms", "email"):  # a debit may be what a waiting deposit needs
                await deposits.sweep_if_waiting(session_maker, task_user)
            for stored in getattr(task, "post_commit_delete", []):  # files whose rows are now committed
                await remove_file(stored)
            if mail_origin:  # the mail's own copy is sealed in the Inbox; the working files are not kept
                try:
                    await cleanup_mail_attachments(session, task_id)
                except Exception:  # noqa: BLE001 — the task is already committed; leftovers are harmless
                    logger.warning("task %s: could not clean up mail attachments", task_id)
        except dup.TaskGone:
            # The user reset their data while this task was in flight: its row is gone. Write nothing.
            await session.rollback()
            logger.info("task %s (%s) dropped: its row no longer exists or is not ours", task_id, task_type)
        except dup.LockBusy:
            # A long statement apply holds this user's duplicate lock: wait in the queue, do not fail.
            await session.rollback()
            async with session_maker() as fresh:
                try:
                    await queue.push_back(fresh, task_id, worker_id, task_model, queue.PUSH_BACK)
                except queue.TaskLost:
                    pass
            logger.info("task %s (%s) put back: the duplicate check is waiting behind a long import", task_id, task_type)
        except Exception as exc:  # noqa: BLE001 — any processing error fails the task, not the worker
            # Discard everything the processing session wrote (no half-written
            # transaction can commit), then record the failure in a fresh one.
            if private:  # the message may quote mail or statement content: class name only, no traceback values
                logger.error("task %s (%s) failed: %s", task_id, task_type, error_chain(exc))
            else:
                logger.exception("task %s (%s) failed", task_id, task_type)
            try:
                await session.rollback()
            except Exception:  # noqa: BLE001 — a dead connection must not block recording the failure
                logger.exception("rollback failed for task %s; recording failure in a fresh session", task_id)
            try:
                async with session_maker() as fresh:
                    # A statement page's own errors carry fixed text, so their reason can be shown.
                    safe = task_type == "statement_page" and exc.__class__.__name__ == "StatementPageError"
                    message = error_chain(exc) if private and not safe else f"{exc.__class__.__name__}: {exc}"
                    # A failed mail task keeps its encrypted raw_input and attachment directory
                    # until a later cleanup phase; there is no retry or expiry yet.
                    await queue.fail(fresh, task_id, worker_id, message)
            except queue.TaskLost:
                logger.warning("task %s was taken over by another worker; not marking it failed", task_id)
    return True


async def main() -> None:
    from app.database import async_session_maker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_: shutdown.set())

    worker_id = queue.make_worker_id()
    llm = SerializedLLM(get_llm_provider(settings))  # built once; max 1 LLM call in flight
    ocr = get_ocr_provider(settings)  # built once; heavy engine loads lazily on first receipt
    logger.info("ai-worker %s started (poll interval %.0fs, model %s)", worker_id, POLL_INTERVAL, llm.get_model_info())
    if not await llm.is_healthy():
        logger.warning("LLM provider reported unhealthy at startup; regex-parsed SMS still work")

    async with async_session_maker() as session:
        recovered = await queue.recover_stale_tasks(session, worker_id, settings.ai_worker_single_instance)
    if recovered:
        logger.info("requeued %d task(s) left processing by a previous run of %s", recovered, worker_id)

    if settings.ai_worker_single_instance:  # no other worker can be using them
        left = await asyncio.to_thread(remove_leftover_copies)
        if left:
            logger.info("removed %d folder(s) of picture copies left by a previous run", left)

    model_state = ModelState()
    price_check_every = 600.0
    loop_time = asyncio.get_running_loop().time
    last_price_check = loop_time()
    price_task: asyncio.Task | None = None  # reference kept so the task is not garbage-collected

    def start_price_job(startup: bool) -> None:
        """Price refresh runs in the background (120 s cap) so the AI queue never stalls."""
        nonlocal price_task
        if price_task is not None and not price_task.done():
            return
        price_task = asyncio.create_task(price_scheduler.run_if_due_bounded(async_session_maker, startup=startup))

    start_price_job(startup=True)
    try:  # 22.22: pending imports with no rows can no longer be applied; discard the old ones once
        async with async_session_maker() as session:
            await inv_service.sweep_empty_imports(session)
    except Exception:  # noqa: BLE001 - never stop the worker for a sweep
        logger.exception("sweep of empty holdings imports failed")
    cash_task: asyncio.Task | None = None  # Cash lines: once per IST day, in the background

    def start_cash_job() -> None:
        nonlocal cash_task
        if cash_task is not None and not cash_task.done():
            return
        cash_task = asyncio.create_task(cash_job.run_if_due_bounded(async_session_maker))

    start_cash_job()
    notice_task: asyncio.Task | None = None  # card statement notices waiting in Review: once per IST day

    def start_notice_job() -> None:
        nonlocal notice_task
        if notice_task is not None and not notice_task.done():
            return

        async def sweeps() -> None:  # one after the other: both discard under the owner's lock
            await card_notice_job.run_if_due_bounded(async_session_maker)
            await debit_notice_job.run_if_due_bounded(async_session_maker)

        notice_task = asyncio.create_task(sweeps())

    start_notice_job()

    # Mail imports run here, in the background, next to the AI queue: this process shares the data volume
    # with the backend (the uploaded files), already owns background jobs, and a backend restart never
    # interrupts one. A worker restart requeues them; stored messages are skipped as duplicates.
    import_task: asyncio.Task | None = None
    last_import_check = 0.0
    last_import_sweep = loop_time()
    last_request_sweep = float("-inf")  # the first pass runs at startup
    try:
        requeued = await mail_importer.requeue_running(async_session_maker, stale_only=not settings.ai_worker_single_instance)
        if requeued:
            logger.info("requeued %d mail import(s) left running by a previous run", requeued)
        await mail_importer.sweep_files(async_session_maker)
    except Exception:  # noqa: BLE001
        logger.exception("mail import recovery failed")

    def start_import_job() -> None:
        nonlocal import_task
        if import_task is not None and not import_task.done():
            return
        import_task = asyncio.create_task(mail_importer.run_pending(async_session_maker))

    while not shutdown.is_set():
        if loop_time() - last_price_check >= price_check_every:
            last_price_check = loop_time()
            start_price_job(startup=False)
            start_cash_job()
            start_notice_job()
        if loop_time() - last_import_check >= 10.0:
            last_import_check = loop_time()
            if not settings.ai_worker_single_instance:  # another worker may have died mid-import
                try:
                    await mail_importer.requeue_running(async_session_maker, stale_only=True)
                except Exception:  # noqa: BLE001
                    logger.exception("mail import stale sweep failed")
            start_import_job()
        if loop_time() - last_import_sweep >= 600.0:
            last_import_sweep = loop_time()
            try:
                await mail_importer.sweep_files(async_session_maker)
            except Exception:  # noqa: BLE001
                logger.exception("mail import file sweep failed")
        if loop_time() - last_request_sweep >= 3600.0:
            last_request_sweep = loop_time()
            try:
                async with async_session_maker() as session:
                    await auth_requests.delete_old(session)
            except Exception:  # noqa: BLE001
                logger.exception("deleting old access requests failed")
            try:
                async with async_session_maker() as session:
                    await auth_links.delete_old(session)
            except Exception:  # noqa: BLE001
                logger.exception("deleting old password links failed")
            try:
                async with async_session_maker() as session:
                    await auth_passkeys.delete_expired_challenges(session)
            except Exception:  # noqa: BLE001
                logger.exception("deleting old passkey challenges failed")
        try:
            worked = await run_once(async_session_maker, worker_id, llm, ocr, model_state)
        except Exception:  # noqa: BLE001 — keep looping through transient DB errors
            logger.exception("worker iteration failed")
            worked = False
        if worked:
            continue  # drain the queue without sleeping
        try:  # idle: only OUR OWN stuck claims (never another worker's in-flight task)
            async with async_session_maker() as session:
                recovered = await queue.recover_own_tasks(session, worker_id)
            if recovered:
                logger.warning("requeued %d stuck processing task(s)", recovered)
        except Exception:  # noqa: BLE001
            logger.exception("idle recovery failed")
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=POLL_INTERVAL)
        except asyncio.TimeoutError:
            pass
    if price_task is not None and not price_task.done():
        price_task.cancel()
    if cash_task is not None and not cash_task.done():
        cash_task.cancel()
    if import_task is not None and not import_task.done():
        import_task.cancel()  # the import stays 'running' and is requeued at the next start
    logger.info("ai-worker shutting down")


if __name__ == "__main__":
    asyncio.run(main())
