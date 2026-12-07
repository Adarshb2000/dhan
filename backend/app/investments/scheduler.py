"""Daily price refresh gate for the ai-worker loop. Never raises."""

import asyncio
import logging
from datetime import datetime, time, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.investments import prices, service
from app.models import SecurityPrice

logger = logging.getLogger("ai-worker.prices")

JOB = "prices_refresh"
EVENING = time(20, 0)


async def _prices_missing(session: AsyncSession, today) -> bool:
    """True when some ISIN is held but nothing dated yesterday or later exists for any of them."""
    held = await prices.held_isins(session)
    if not held:
        return False
    recent = (
        await session.execute(
            select(func.count())
            .select_from(SecurityPrice)
            .where(SecurityPrice.isin.in_(held), SecurityPrice.price_date >= today - timedelta(days=1))
        )
    ).scalar_one()
    return recent == 0


async def run_if_due(
    session_maker: async_sessionmaker[AsyncSession], *, startup: bool = False, now: datetime | None = None
) -> bool:
    """Refresh at most once per IST calendar day after 20:00 IST; at startup also when
    yesterday's/today's prices are missing (once per IST day). The run marker is claimed
    atomically first, so restarts and parallel callers never refetch."""
    now = now or datetime.now(timezone.utc)
    try:
        ist_now = now.astimezone(service.IST)
        today = ist_now.date()
        midnight = datetime.combine(today, time(0, 0), tzinfo=service.IST)
        evening = datetime.combine(today, EVENING, tzinfo=service.IST)
        async with session_maker() as session:
            if ist_now >= evening:
                cutoff = evening
            elif startup and await _prices_missing(session, today):
                cutoff = midnight
            else:
                return False
            if not await service.try_mark_run(session, JOB, now, cutoff):
                return False
            summary = await prices.refresh_prices(session, today)
            logger.info("price refresh: %s", summary)
            return True
    except Exception:  # noqa: BLE001 — the scheduler must never die
        logger.exception("price refresh scheduling failed")
        return False


OVERALL_TIMEOUT = 120.0


async def run_if_due_bounded(
    session_maker: async_sessionmaker[AsyncSession], *, startup: bool = False, timeout: float = OVERALL_TIMEOUT
) -> bool:
    """run_if_due under an overall timeout. Never raises (except task cancellation)."""
    try:
        async with asyncio.timeout(timeout):
            return await run_if_due(session_maker, startup=startup)
    except TimeoutError:
        logger.warning("price refresh timed out after %.0fs", timeout)
        return False
