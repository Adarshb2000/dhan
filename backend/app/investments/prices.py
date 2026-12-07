"""End-of-day price fetching from free public sources.

AMFI NAVAll.txt (mutual funds) and the NSE CM bhavcopy (listed securities).
``_get`` is the single HTTP call; tests monkeypatch it. A source failure is
logged and leaves existing prices untouched; nothing here raises out of
``refresh_prices``.
"""

import asyncio
import csv
import io
import logging
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Holding, SecurityPrice

logger = logging.getLogger(__name__)

MAX_ZIP_BYTES = 50 * 1024 * 1024
NSE_LOOKBACK_DAYS = 7
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "*/*",
}
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

SERIES_RANK = {"EQ": 2, "BE": 1}

PriceMap = dict[str, tuple[Decimal, date]]


class PriceFetchError(Exception):
    """A price source could not be fetched or parsed."""


async def _get(url: str) -> bytes:
    """GET with a 30 s timeout. Raises PriceFetchError (404 included)."""
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers=HEADERS) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content
    except httpx.HTTPError as exc:
        raise PriceFetchError(f"{exc.__class__.__name__} fetching price source") from exc


def _price(text: str) -> Decimal | None:
    try:
        value = Decimal(text.strip().replace(",", ""))
    except InvalidOperation:
        return None
    return value if value.is_finite() and 0 < value < Decimal("100000000000000") else None


def _amfi_date(text: str) -> date | None:
    parts = text.strip().split("-")
    if len(parts) != 3 or parts[1][:3].lower() not in MONTHS:
        return None
    try:
        return date(int(parts[2]), MONTHS[parts[1][:3].lower()], int(parts[0]))
    except ValueError:
        return None


def parse_amfi(text: str) -> PriceMap:
    """Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;NAV;Date"""
    out: PriceMap = {}
    for line in text.splitlines():
        parts = line.split(";")
        if len(parts) < 8:  # headings, blanks and fund-house lines
            continue
        nav = _price(parts[6])
        day = _amfi_date(parts[7])
        if nav is None or day is None:  # 'N.A.' and the header line
            continue
        for isin in (parts[1].strip().upper(), parts[2].strip().upper()):
            if len(isin) == 12 and isin.isalnum():
                out[isin] = (nav, day)
    return out


def _nse_date(text: str, fallback: date) -> date:
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    return fallback


def parse_nse_zip(data: bytes, day: date) -> PriceMap:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            members = [i for i in zf.infolist() if i.filename.lower().endswith(".csv")]
            if len(members) != 1:
                raise PriceFetchError("unexpected bhavcopy archive layout")
            member = members[0]
            if member.file_size > MAX_ZIP_BYTES:
                raise PriceFetchError("bhavcopy archive too large")
            with zf.open(member) as fh:
                raw = fh.read(MAX_ZIP_BYTES + 1)
            if len(raw) > MAX_ZIP_BYTES:
                raise PriceFetchError("bhavcopy archive too large")
    except zipfile.BadZipFile as exc:
        raise PriceFetchError("bhavcopy is not a zip file") from exc
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig", errors="replace")))
    out: PriceMap = {}
    rank: dict[str, int] = {}
    for row in reader:
        isin = (row.get("ISIN") or "").strip().upper()
        close = _price(row.get("ClsPric") or "")
        if len(isin) != 12 or close is None:
            continue
        # An ISIN can trade in several series: the main EQ row wins, then BE; otherwise the last row.
        series_rank = SERIES_RANK.get((row.get("SctySrs") or "").strip().upper(), 0)
        if series_rank < rank.get(isin, 0):
            continue
        rank[isin] = series_rank
        out[isin] = (close, _nse_date(row.get("TradDt") or "", day))
    return out


async def fetch_amfi() -> PriceMap:
    data = await _get(settings.amfi_nav_url)
    return parse_amfi(data.decode("utf-8", errors="replace"))


async def fetch_nse(day: date) -> PriceMap:
    """Bhavcopy for ``day``, falling back day by day (weekends, holidays)."""
    last_error: Exception | None = None
    for back in range(NSE_LOOKBACK_DAYS + 1):
        d = day - timedelta(days=back)
        url = settings.nse_bhavcopy_url_template.replace("{YYYYMMDD}", d.strftime("%Y%m%d"))
        try:
            return parse_nse_zip(await _get(url), d)
        except PriceFetchError as exc:
            last_error = exc
    raise PriceFetchError(f"no bhavcopy in the last {NSE_LOOKBACK_DAYS} days: {last_error}")


async def held_isins(session: AsyncSession) -> set[str]:
    return set((await session.execute(select(Holding.isin).distinct())).scalars().all())


AMFI_TIMEOUT = 40.0
NSE_TIMEOUT = 70.0  # the whole day-by-day fallback loop; AMFI + NSE stay under the 120 s overall cap


async def _store(session: AsyncSession, found: dict[str, tuple[Decimal, date]], source: str) -> None:
    """Upsert one source's prices and commit at once, so a later timeout cannot lose them."""
    if not found:
        return
    now = datetime.now().astimezone()
    stmt = pg_insert(SecurityPrice).values(
        [
            {"isin": i, "price_date": d, "close": c, "source": source, "fetched_at": now}
            for i, (c, d) in found.items()
        ]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["isin", "price_date"],
        set_={"close": stmt.excluded.close, "source": stmt.excluded.source, "fetched_at": stmt.excluded.fetched_at},
    )
    await session.execute(stmt)
    await session.commit()


async def refresh_prices(session: AsyncSession, today: date) -> dict:
    """Upsert prices for ISINs some user holds. Never raises; each source is stored
    and committed as soon as it returns, under its own timeout."""
    summary = {"held": 0, "updated": 0, "amfi": "skipped", "nse": "skipped"}
    try:
        held = await held_isins(session)
        summary["held"] = len(held)
        await session.commit()  # end the read transaction before the slow network calls
        if not held:
            return summary
        for name, fetch, limit in (
            ("amfi", fetch_amfi, AMFI_TIMEOUT),
            ("nse", lambda: fetch_nse(today), NSE_TIMEOUT),
        ):
            try:
                async with asyncio.timeout(limit):
                    fetched = await fetch()
            except Exception as exc:  # noqa: BLE001 — a source failure (or timeout) keeps the old prices
                logger.warning("price source %s failed: %s", name, exc.__class__.__name__)
                summary[name] = "failed"
                continue
            found = {isin: pair for isin, pair in fetched.items() if isin in held}
            try:
                await _store(session, found, name)
            except Exception:  # noqa: BLE001
                logger.exception("storing %s prices failed", name)
                await session.rollback()
                summary[name] = "failed"
                continue
            summary[name] = "ok"
            summary["updated"] += len(found)
    except Exception:  # noqa: BLE001 — never raise out of the scheduler
        logger.exception("price refresh failed")
        await session.rollback()
    return summary
