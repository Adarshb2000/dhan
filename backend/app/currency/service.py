"""Currency rate fetching, caching, conversion. Thin service — no HTTP layer.

Rates flow as Decimals end to end; nothing passes through float. The
cache is stamped at UTC midnight so the unique constraint
(base, target, fetched_at) means exactly one row per pair per day.

Every function here flushes (never commits) so it is safe to call
mid-transaction from other services; the HTTP router commits.
"""

import json
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.models import CurrencyRate

SIX_DP = Decimal("0.000001")
TWO_DP = Decimal("0.01")


class RateFetchError(Exception):
    """The rate API could not be reached or returned an unusable payload."""


class RateUnavailable(Exception):
    """No rate exists for the pair and the API cannot fill the gap."""


def utc_midnight() -> datetime:
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


async def fetch_latest_rates(base: str) -> dict[str, Decimal]:
    """All rates for ``base`` from the API, as Decimals. Raises RateFetchError."""
    url = f"{settings.currency_api_url.rstrip('/')}/latest"
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
            resp = await client.get(url, params={"from": base})
            resp.raise_for_status()
            payload = json.loads(resp.text, parse_float=Decimal)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise RateFetchError(str(exc)) from exc
    rates = payload.get("rates") if isinstance(payload, dict) else None
    if not isinstance(rates, dict):
        raise RateFetchError("unexpected API payload")
    return {
        target.upper(): rate.quantize(SIX_DP)
        for target, rate in rates.items()
        if isinstance(target, str) and isinstance(rate, Decimal)
    }


async def _cached_row(session, base: str, target: str, *, since: datetime | None = None):
    stmt = select(CurrencyRate).where(
        CurrencyRate.base_currency == base,
        CurrencyRate.target_currency == target,
    )
    if since is not None:
        stmt = stmt.where(CurrencyRate.fetched_at >= since)
    stmt = stmt.order_by(CurrencyRate.fetched_at.desc()).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


async def _persist_rates(
    session, base: str, rates: dict[str, Decimal], fetched_at: datetime
) -> None:
    if not rates:
        return  # an empty VALUES list is invalid SQL; nothing to cache
    stmt = pg_insert(CurrencyRate).values(
        [
            {"base_currency": base, "target_currency": target, "rate": rate, "fetched_at": fetched_at}
            for target, rate in rates.items()
        ]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["base_currency", "target_currency", "fetched_at"],
        set_={"rate": stmt.excluded.rate},
    )
    await session.execute(stmt)
    await session.flush()


async def get_rate(session, base: str, target: str) -> Decimal:
    """Rate for a pair: fresh cache, else API, else stale cache, else inverse."""
    base = base.upper()
    target = target.upper()
    if base == target:
        return Decimal("1")
    fetched_at = utc_midnight()
    row = await _cached_row(session, base, target, since=fetched_at)
    if row is not None:
        return row.rate
    try:
        rates = await fetch_latest_rates(base)
    except RateFetchError:
        stale = await _cached_row(session, base, target)
        if stale is not None:
            return stale.rate
        # Stale fallback also tries the inverse pair, like the fresh path.
        inverse = await _cached_row(session, target, base)
        if inverse is not None and inverse.rate != 0:
            return (Decimal("1") / inverse.rate).quantize(SIX_DP)
        raise RateUnavailable(
            f"no rate for {base}->{target}: API unreachable and nothing cached"
        ) from None
    await _persist_rates(session, base, rates, fetched_at)
    if target in rates:
        return rates[target]
    inverse = await _cached_row(session, target, base)
    if inverse is not None and inverse.rate != 0:
        return (Decimal("1") / inverse.rate).quantize(SIX_DP)
    raise RateUnavailable(f"no rate for {base}->{target}: API lacks the pair")


async def convert(session, amount: Decimal, from_currency: str, to_currency: str) -> Decimal:
    rate = await get_rate(session, from_currency, to_currency)
    return (amount * rate).quantize(TWO_DP, rounding=ROUND_HALF_UP)


async def rates_for_base(session, base: str) -> tuple[dict[str, Decimal], datetime, bool]:
    """All rates for ``base`` plus their fetch date and whether they are stale."""
    base = base.upper()
    fetched_at = utc_midnight()
    rows = (
        await session.execute(
            select(CurrencyRate).where(
                CurrencyRate.base_currency == base,
                CurrencyRate.fetched_at >= fetched_at,
            )
        )
    ).scalars().all()
    if rows:
        return {r.target_currency: r.rate for r in rows}, fetched_at, False
    try:
        rates = await fetch_latest_rates(base)
    except RateFetchError:
        latest = (
            await session.execute(
                select(CurrencyRate.fetched_at)
                .where(CurrencyRate.base_currency == base)
                .order_by(CurrencyRate.fetched_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest is None:
            raise RateUnavailable(
                f"no rates for {base}: API unreachable and nothing cached"
            ) from None
        stale_rows = (
            await session.execute(
                select(CurrencyRate).where(
                    CurrencyRate.base_currency == base,
                    CurrencyRate.fetched_at == latest,
                )
            )
        ).scalars().all()
        return {r.target_currency: r.rate for r in stale_rows}, latest, True
    await _persist_rates(session, base, rates, fetched_at)
    return rates, fetched_at, False
