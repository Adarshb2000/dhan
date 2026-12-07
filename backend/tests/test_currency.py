"""Currency module tests (NEXT_TASK.md §26).

Every test monkeypatches ``fetch_latest_rates`` — no test may touch the
network. Rates are Decimals end to end; nothing here goes through float.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import event, select

from app.currency.service import RateFetchError, convert, get_rate
from app.models import CurrencyRate

UTC_MIDNIGHT = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def utc_midnight():
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


async def cache_rate(session, base, target, rate, *, fetched_at=UTC_MIDNIGHT):
    session.add(
        CurrencyRate(
            base_currency=base, target_currency=target, rate=rate, fetched_at=fetched_at
        )
    )
    await session.commit()


# ---------------------------------------------------------------------------
# get_rate — caching behaviour
# ---------------------------------------------------------------------------


async def test_cache_miss_populates_and_does_not_refetch_same_day(session, monkeypatch):
    calls = []

    async def fake_fetch(base):
        calls.append(base)
        return {"USD": Decimal("0.012000"), "EUR": Decimal("0.011000"), "GBP": Decimal("0.009500")}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", fake_fetch)

    rate = await get_rate(session, "INR", "USD")
    assert rate == Decimal("0.012000")
    assert calls == ["INR"]

    rows = (await session.execute(select(CurrencyRate))).scalars().all()
    assert len(rows) == 3
    for row in rows:
        assert row.base_currency == "INR"
        # Stamped at UTC midnight, not now() — that is what makes the unique
        # constraint mean "one row per pair per day".
        assert row.fetched_at == UTC_MIDNIGHT

    rate_again = await get_rate(session, "INR", "USD")
    assert rate_again == Decimal("0.012000")
    assert calls == ["INR"]  # same day → no second fetch


async def test_same_currency_is_identity_zero_queries(session, test_engine, monkeypatch):
    async def boom(base):
        raise AssertionError("fetch must not be called for base == target")

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", boom)
    statements = []

    def _count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", _count)
    try:
        rate = await get_rate(session, "INR", "INR")
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", _count)

    assert rate == Decimal("1")
    assert statements == []


async def test_inverse_rate_fallback(session, monkeypatch):
    await cache_rate(session, "USD", "INR", Decimal("83.500000"))

    async def fake_fetch(base):
        # The API has no INR -> USD row — but the inverse pair is cached.
        return {"EUR": Decimal("0.011000")}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", fake_fetch)

    rate = await get_rate(session, "INR", "USD")
    assert rate == (Decimal("1") / Decimal("83.5")).quantize(Decimal("0.000001"))


async def test_stale_cached_row_served_when_fetch_fails(client, user_auth, session, monkeypatch):
    yesterday = UTC_MIDNIGHT - timedelta(days=1)
    await cache_rate(session, "INR", "USD", Decimal("0.012000"), fetched_at=yesterday)
    await cache_rate(session, "INR", "EUR", Decimal("0.011000"), fetched_at=yesterday)

    async def boom(base):
        raise RateFetchError("rate API unreachable")

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", boom)

    resp = await client.get("/currency/rates", params={"base": "INR"}, headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["base"] == "INR"
    assert body["stale"] is True
    assert body["date"] == yesterday.date().isoformat()
    assert body["rates"] == {"USD": "0.012000", "EUR": "0.011000"}


async def test_no_cache_and_fetch_fails_is_503(client, user_auth, monkeypatch):
    async def boom(base):
        raise RateFetchError("rate API unreachable")

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", boom)

    resp = await client.get("/currency/rates", params={"base": "INR"}, headers=user_auth["headers"])
    assert resp.status_code == 503

    resp = await client.get(
        "/currency/convert",
        params={"amount": "100", "from": "INR", "to": "USD"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 503


# ---------------------------------------------------------------------------
# convert — quantization
# ---------------------------------------------------------------------------


async def test_convert_quantizes_to_2dp_half_up(session, monkeypatch):
    await cache_rate(session, "USD", "INR", Decimal("83.500000"))

    async def boom(base):
        raise AssertionError("cache hit expected — fetch must not run")

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", boom)

    result = await convert(session, Decimal("100.00"), "USD", "INR")
    assert result == Decimal("8350.00")

    # 1.005 → ROUND_HALF_UP → 1.01 (ROUND_HALF_EVEN would give 1.00).
    await cache_rate(session, "AAA", "BBB", Decimal("1.005000"))
    assert await convert(session, Decimal("1.00"), "AAA", "BBB") == Decimal("1.01")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


async def test_rates_defaults_to_caller_default_currency(client, user_auth, monkeypatch):
    async def fake_fetch(base):
        return {"USD": Decimal("0.012000")}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", fake_fetch)

    resp = await client.get("/currency/rates", headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["base"] == "INR"  # user_auth registers with default_currency INR


async def test_convert_endpoint(client, user_auth, session, monkeypatch):
    await cache_rate(session, "USD", "INR", Decimal("83.500000"))

    async def boom(base):
        raise AssertionError("cache hit expected — fetch must not run")

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", boom)

    resp = await client.get(
        "/currency/convert",
        params={"amount": "100", "from": "USD", "to": "INR"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["amount"] == "100"
    assert body["from"] == "USD"
    assert body["to"] == "INR"
    assert body["rate"] == "83.500000"
    assert body["converted"] == "8350.00"


async def test_currency_endpoints_require_auth(client):
    resp = await client.get("/currency/rates", params={"base": "INR"})
    assert resp.status_code == 401

    resp = await client.get(
        "/currency/convert", params={"amount": "1", "from": "INR", "to": "USD"}
    )
    assert resp.status_code == 401


async def test_stale_fallback_uses_inverse_pair(session, monkeypatch):
    await cache_rate(
        session, "USD", "INR", Decimal("80.000000"), fetched_at=utc_midnight() - timedelta(days=3)
    )

    async def boom(base):
        raise RateFetchError("down")

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", boom)
    rate = await get_rate(session, "INR", "USD")
    assert rate == Decimal("0.012500")


async def test_empty_rates_payload_does_not_break_insert(session, monkeypatch):
    from app.currency.service import RateUnavailable

    async def empty(base):
        return {}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", empty)
    try:
        await get_rate(session, "USD", "INR")
    except RateUnavailable:
        pass
    else:
        raise AssertionError("expected RateUnavailable")
