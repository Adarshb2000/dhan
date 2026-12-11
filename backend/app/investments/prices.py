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
from app.investments import parsing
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

# Symbol lists come out of the same two downloads that give prices, so one fetch fills both.
# Kept for the IST day it was asked for; a holdings upload reuses it instead of downloading again.
_nse_symbols: tuple[date, dict[str, tuple[str, str]]] | None = None
_amfi_names: tuple[date, dict[str, str]] | None = None
SYMBOL_FETCH_TIMEOUT = 25.0  # both lists together, under the client's 60 s


def clear_symbol_cache() -> None:
    global _nse_symbols, _amfi_names
    _nse_symbols = None
    _amfi_names = None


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


def parse_amfi_names(text: str) -> dict[str, str]:
    """Normalised scheme name -> ISIN. The growth / payout ISIN is the first one; a name shared by two
    different ISINs is ambiguous and left out."""
    out: dict[str, str] = {}
    ambiguous: set[str] = set()
    for line in text.splitlines():
        parts = line.split(";")
        if len(parts) < 8 or _price(parts[6]) is None:
            continue
        key = parsing._norm(parts[3])
        isin = next((i for i in (parts[1].strip().upper(), parts[2].strip().upper()) if len(i) == 12 and i.isalnum()), "")
        if not key or not isin:
            continue
        if out.get(key, isin) != isin:
            ambiguous.add(key)
        out[key] = isin
    return {k: v for k, v in out.items() if k not in ambiguous}


def _nse_date(text: str, fallback: date) -> date:
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    return fallback


def _bhav_rows(data: bytes) -> list[dict]:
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
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig", errors="replace"))))


def _nse_prices(rows: list[dict], day: date) -> PriceMap:
    out: PriceMap = {}
    rank: dict[str, int] = {}
    for row in rows:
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


def _nse_symbol_map(rows: list[dict]) -> dict[str, tuple[str, str]]:
    """TckrSymb -> (ISIN, FinInstrmNm). EQ beats BE beats other series; two ISINs for one symbol at the
    same rank are ambiguous and left out rather than guessed."""
    best: dict[str, tuple[int, str, str]] = {}
    ambiguous: set[str] = set()
    for row in rows:
        symbol = (row.get("TckrSymb") or "").strip().upper()
        isin = (row.get("ISIN") or "").strip().upper()
        if not symbol or len(isin) != 12 or not isin.isalnum():
            continue
        series_rank = SERIES_RANK.get((row.get("SctySrs") or "").strip().upper(), 0)
        name = (row.get("FinInstrmNm") or "").strip()
        current = best.get(symbol)
        if current is None or series_rank > current[0]:
            best[symbol] = (series_rank, isin, name)
            ambiguous.discard(symbol)
        elif series_rank == current[0] and isin != current[1]:
            ambiguous.add(symbol)
    return {sym: (isin, name) for sym, (_, isin, name) in best.items() if sym not in ambiguous}


def parse_nse_zip(data: bytes, day: date) -> PriceMap:
    return _nse_prices(_bhav_rows(data), day)


def parse_nse_symbols(data: bytes) -> dict[str, tuple[str, str]]:
    return _nse_symbol_map(_bhav_rows(data))


async def fetch_amfi(today: date | None = None) -> PriceMap:
    global _amfi_names
    text = (await _get(settings.amfi_nav_url)).decode("utf-8", errors="replace")
    _amfi_names = (today or date.today(), parse_amfi_names(text))
    return parse_amfi(text)


async def fetch_nse(day: date) -> PriceMap:
    """Bhavcopy for ``day``, falling back day by day (weekends, holidays). Also caches the symbol list."""
    global _nse_symbols
    last_error: Exception | None = None
    for back in range(NSE_LOOKBACK_DAYS + 1):
        d = day - timedelta(days=back)
        url = settings.nse_bhavcopy_url_template.replace("{YYYYMMDD}", d.strftime("%Y%m%d"))
        try:
            rows = _bhav_rows(await _get(url))
            _nse_symbols = (day, _nse_symbol_map(rows))
            return _nse_prices(rows, d)
        except PriceFetchError as exc:
            last_error = exc
    raise PriceFetchError(f"no bhavcopy in the last {NSE_LOOKBACK_DAYS} days: {last_error}")


async def symbol_maps(today: date) -> parsing.SymbolMaps:
    """Symbol lists for a holdings upload: today's cache, else the two free downloads. A failed
    download leaves that list empty and flagged; nothing raises."""
    maps = parsing.SymbolMaps()
    jobs = []
    if _nse_symbols is None or _nse_symbols[0] != today:
        jobs.append(fetch_nse(today))
    if _amfi_names is None or _amfi_names[0] != today:
        jobs.append(fetch_amfi(today))
    if jobs:
        try:
            async with asyncio.timeout(SYMBOL_FETCH_TIMEOUT):
                for outcome in await asyncio.gather(*jobs, return_exceptions=True):
                    if isinstance(outcome, Exception):
                        logger.warning("symbol list unavailable: %s", outcome.__class__.__name__)
        except TimeoutError:
            logger.warning("symbol lists timed out")
    if _nse_symbols is not None and _nse_symbols[0] == today:
        maps.nse = _nse_symbols[1]
    else:
        maps.nse_ok = False
    if _amfi_names is not None and _amfi_names[0] == today:
        maps.amfi = _amfi_names[1]
    else:
        maps.amfi_ok = False
    return maps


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
            ("amfi", lambda: fetch_amfi(today), AMFI_TIMEOUT),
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
