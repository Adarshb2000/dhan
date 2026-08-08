"""ai-worker entry point — idle polling loop.

Phase 1 skeleton: polls ai_tasks for status='queued', logs "no tasks" when empty,
sleeps, repeats. No processing logic until Phase 5.

Run as: python -m app.ai.worker_main
"""

import asyncio
import logging
import signal

from sqlalchemy import func, select

from app.config import settings
from app.database import async_session_maker
from app.models import AITask

logger = logging.getLogger("ai-worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

# Default poll interval in seconds; overridable via AI_WORKER_POLL_INTERVAL env.
POLL_INTERVAL = float(getattr(settings, "ai_worker_poll_interval", 15) or 15)
_shutdown = asyncio.Event()


async def poll_once() -> None:
    """Query queued ai_tasks; log count. No processing in Phase 1."""
    try:
        async with async_session_maker() as session:
            count = (
                await session.execute(
                    select(func.count()).select_from(AITask).where(AITask.status == "queued")
                )
            ).scalar_one()
        if count == 0:
            logger.info("no tasks")
        else:
            logger.info("%d queued task(s) found (processing arrives in Phase 5)", count)
    except Exception:  # noqa: BLE001 — worker must keep looping through transient DB errors
        logger.exception("poll iteration failed")


async def main() -> None:
    logger.info("ai-worker started (poll interval %.0fs)", POLL_INTERVAL)
    # Wire SIGTERM/SIGINT to a graceful shutdown event.
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _shutdown.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_: _shutdown.set())

    while not _shutdown.is_set():
        await poll_once()
        try:
            await asyncio.wait_for(_shutdown.wait(), timeout=POLL_INTERVAL)
        except asyncio.TimeoutError:
            continue

    logger.info("ai-worker shutting down gracefully")


if __name__ == "__main__":
    asyncio.run(main())
