"""Daily gate for the Cash lines (Phase 22.9), run from the ai-worker loop. Never raises.

Once per IST calendar day (the first check after midnight IST, which is when a month closes) every user's Cash lines
are rebuilt, so the month that just ended gets its "Cash spent, not itemised" line even when nobody touched the
account. The run marker is claimed atomically first, so restarts and parallel callers never run it twice.
"""

import asyncio
import logging
from datetime import datetime, time, timezone

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.accounts import cash
from app.investments import service
from app.timeutil import IST

logger = logging.getLogger("ai-worker.cash")

JOB = "cash_lines"
OVERALL_TIMEOUT = 120.0


async def run_if_due(session_maker: async_sessionmaker[AsyncSession], *, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    try:
        midnight = datetime.combine(now.astimezone(IST).date(), time(0, 0), tzinfo=IST)
        async with session_maker() as session:
            if not await service.try_mark_run(session, JOB, now, midnight):
                return False
        changed = await cash.recompute_all_users(session_maker)
        logger.info("cash lines: %d changed", changed)
        return True
    except Exception:  # noqa: BLE001 - the scheduler must never die
        logger.exception("cash lines scheduling failed")
        return False


async def run_if_due_bounded(session_maker: async_sessionmaker[AsyncSession], *, timeout: float = OVERALL_TIMEOUT) -> bool:
    try:
        async with asyncio.timeout(timeout):
            return await run_if_due(session_maker)
    except TimeoutError:
        logger.warning("cash lines timed out after %.0fs", timeout)
        return False
