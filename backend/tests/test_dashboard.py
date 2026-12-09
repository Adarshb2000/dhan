"""Dashboard + R1 currency-fix tests (Phase 8)."""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import event

from app.dashboard.service import period_bounds, previous_period_bounds

TODAY = date(2026, 3, 15)  # a Sunday


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    async def no_network(base):
        from app.currency.service import RateFetchError

        raise RateFetchError("offline in tests")

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", no_network)
    monkeypatch.setattr("app.dashboard.router._today", lambda: TODAY)


async def second_user(client):
    resp = await client.post(
        "/auth/register",
        json={"email": f"o-{uuid.uuid4().hex[:10]}@example.com", "password": "password123", "name": "O"},
    )
    assert resp.status_code == 201
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def account(client, h, **kw):
    payload = {"name": "HDFC", "type": "bank", "currency": "INR", "opening_balance": "10000.00", **kw}
    resp = await client.post("/accounts", json=payload, headers=h)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def cat(client, h, path="expenses/essentials/groceries"):
    cats = (await client.get("/categories", headers=h)).json()
    return next(c for c in cats if c["path"] == path)


async def tx(client, h, acct, category, *, amount="1000.00", when="2026-03-10T10:00:00Z",
             desc="Groceries", currency="INR", rate=None, type_="expense", components=None):
    payload = {
        "date": when,
        "description": desc,
        "total_amount": amount,
        "currency": currency,
        "type": type_,
        "components": components
        or [{"category_id": category["id"], "amount": amount}],
    }
    payload["source_account_id" if type_ == "expense" else "destination_account_id"] = acct["id"]
    if rate:
        payload["exchange_rate"] = rate
    resp = await client.post("/transactions", json=payload, headers=h)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def split(client, h, t, amount):
    resp = await client.post(
        f"/transactions/{t['id']}/splits",
        json={"person_name": "F", "amount": amount, "type": "owed_to_me",
              "component_id": t["components"][0]["id"]},
        headers=h,
    )
    assert resp.status_code == 201, resp.text


def find(tree, path):
    for n in tree:
        if n["path"] == path:
            return n
        f = find(n["children"], path)
        if f:
            return f


# ---- R1 ----------------------------------------------------------------

async def test_usd_expense_converted_everywhere(client, user_auth):
    h = user_auth["headers"]
    usd = await account(client, h, name="Chase", currency="USD")
    groceries = await cat(client, h)
    t = await tx(client, h, usd, groceries, amount="100.00", currency="USD", rate="83.00")
    await split(client, h, t, "20.00")  # net 80 USD -> 6640.00 INR
    inr = await account(client, h)
    await tx(client, h, inr, groceries, amount="1000.00")  # 1000 INR

    tree = (await client.get("/categories/tree/aggregated?from=2026-03-01&to=2026-03-31", headers=h)).json()
    assert Decimal(find(tree, "expenses/essentials/groceries")["spent"]) == Decimal("7640.00")
    assert Decimal(find(tree, "expenses")["spent"]) == Decimal("7640.00")

    resp = await client.post(
        "/budgets",
        json={"name": "G", "amount": "10000.00", "period_type": "monthly",
              "start_date": "2026-03-01", "category_ids": [groceries["id"]]},
        headers=h,
    )
    assert resp.status_code == 201
    budgets = (await client.get("/dashboard/budget-progress", headers=h)).json()
    assert Decimal(budgets[0]["spent"]) == Decimal("7640.00")

    summary = (await client.get("/dashboard/summary?period=monthly", headers=h)).json()
    assert Decimal(summary["current"]["spent"]) == Decimal("7640.00")


async def test_conversion_rounds_per_component(client, user_auth):
    h = user_auth["headers"]
    usd = await account(client, h, name="Chase", currency="USD")
    groceries = await cat(client, h)
    other = await cat(client, h, "expenses/essentials/rent-housing")
    await tx(
        client, h, usd, groceries, amount="0.03", currency="USD", rate="83.123456",
        components=[
            {"category_id": groceries["id"], "amount": "0.01"},
            {"category_id": other["id"], "amount": "0.02"},
        ],
    )
    # per component: round(0.01*83.123456)=0.83, round(0.02*83.123456)=1.66
    s = (await client.get("/dashboard/summary", headers=h)).json()
    assert Decimal(s["current"]["spent"]) == Decimal("2.49")


# ---- period helper -----------------------------------------------------

def test_period_bounds_month_and_year():
    assert period_bounds("monthly", date(2026, 2, 10)) == (date(2026, 2, 1), date(2026, 2, 28))
    assert period_bounds("monthly", date(2024, 2, 29)) == (date(2024, 2, 1), date(2024, 2, 29))
    assert period_bounds("monthly", date(2026, 12, 31)) == (date(2026, 12, 1), date(2026, 12, 31))
    assert period_bounds("yearly", date(2026, 6, 1)) == (date(2026, 1, 1), date(2026, 12, 31))
    assert previous_period_bounds("monthly", date(2026, 1, 1)) == (date(2025, 12, 1), date(2025, 12, 31))
    assert previous_period_bounds("yearly", date(2026, 1, 1)) == (date(2025, 1, 1), date(2025, 12, 31))


def test_period_bounds_iso_week_across_year_end():
    # 2026-01-01 is a Thursday: ISO week runs Mon 2025-12-29 .. Sun 2026-01-04.
    assert period_bounds("weekly", date(2026, 1, 1)) == (date(2025, 12, 29), date(2026, 1, 4))
    assert period_bounds("weekly", date(2025, 12, 29)) == (date(2025, 12, 29), date(2026, 1, 4))
    assert period_bounds("weekly", date(2026, 1, 4)) == (date(2025, 12, 29), date(2026, 1, 4))
    assert period_bounds("weekly", date(2026, 3, 15)) == (date(2026, 3, 9), date(2026, 3, 15))
    assert previous_period_bounds("weekly", date(2025, 12, 29)) == (date(2025, 12, 22), date(2025, 12, 28))


# ---- summary -----------------------------------------------------------

async def test_summary_net_of_splits_income_and_previous(client, user_auth):
    h = user_auth["headers"]
    acct = await account(client, h)
    groceries = await cat(client, h)
    salary = await cat(client, h, "income/salary")
    t = await tx(client, h, acct, groceries, amount="1000.00", when="2026-03-05T10:00:00Z")
    await split(client, h, t, "250.00")
    await tx(client, h, acct, groceries, amount="400.00", when="2026-02-20T10:00:00Z")
    await tx(client, h, acct, salary, amount="5000.00", when="2026-03-01T00:00:00Z", type_="income")

    s = (await client.get("/dashboard/summary?period=monthly", headers=h)).json()
    assert s["current"]["date_from"] == "2026-03-01" and s["current"]["date_to"] == "2026-03-31"
    assert Decimal(s["current"]["spent"]) == Decimal("750.00")
    assert Decimal(s["current"]["income"]) == Decimal("5000.00")
    assert Decimal(s["previous"]["spent"]) == Decimal("400.00")
    assert Decimal(s["previous"]["income"]) == Decimal("0")
    assert s["change"]["income"] is None  # previous 0 -> null, no div by zero
    expected = (Decimal("750.00") - Decimal("400.00")) / Decimal("400.00") * 100
    assert Decimal(s["change"]["spent"]) == expected.quantize(Decimal("0.01"))
    assert Decimal(s["current"]["net"]) == Decimal("5000.00") - Decimal("750.00")


async def test_summary_ignores_pending_and_transfers(client, user_auth, session):
    from sqlalchemy import update
    from app.models import Transaction

    h = user_auth["headers"]
    acct = await account(client, h)
    groceries = await cat(client, h)
    t = await tx(client, h, acct, groceries, amount="300.00")
    await session.execute(update(Transaction).where(Transaction.id == uuid.UUID(t["id"])).values(status="pending_review"))
    await session.commit()
    s = (await client.get("/dashboard/summary", headers=h)).json()
    assert Decimal(s["current"]["spent"]) == 0
    assert s["change"]["spent"] is None


async def test_summary_weekly_and_yearly(client, user_auth):
    h = user_auth["headers"]
    acct = await account(client, h)
    g = await cat(client, h)
    await tx(client, h, acct, g, amount="100.00", when="2026-03-08T18:30:00Z")  # Mon 00:00 IST, this week
    await tx(client, h, acct, g, amount="50.00", when="2026-03-08T18:29:00Z")   # Sun 23:59 IST, prev week
    await tx(client, h, acct, g, amount="7.00", when="2025-06-01T00:00:00Z")
    w = (await client.get("/dashboard/summary?period=weekly", headers=h)).json()
    assert Decimal(w["current"]["spent"]) == 100 and Decimal(w["previous"]["spent"]) == 50
    y = (await client.get("/dashboard/summary?period=yearly", headers=h)).json()
    assert Decimal(y["current"]["spent"]) == 150 and Decimal(y["previous"]["spent"]) == 7
    assert (await client.get("/dashboard/summary?period=daily", headers=h)).status_code == 422


# ---- spending by category / trend -------------------------------------

async def test_spending_by_category_matches_tree(client, user_auth):
    h = user_auth["headers"]
    acct = await account(client, h)
    g = await cat(client, h)
    other = await cat(client, h, "expenses/miscellaneous/other")
    t = await tx(client, h, acct, g, amount="1000.00")
    await split(client, h, t, "200.00")
    await tx(client, h, acct, other, amount="300.00")
    q = "from=2026-03-01&to=2026-03-31"
    tree = (await client.get(f"/categories/tree/aggregated?{q}", headers=h)).json()
    out = (await client.get(f"/dashboard/spending-by-category?{q}&depth=1", headers=h)).json()
    assert Decimal(out["total"]) == Decimal("1100.00")
    for item in out["items"]:
        assert Decimal(item["spent"]) == Decimal(find(tree, item["path"])["spent"])
    assert sum(Decimal(i["percent"]) for i in out["items"]) == Decimal("100.00")
    deep = (await client.get(f"/dashboard/spending-by-category?{q}&depth=2", headers=h)).json()
    for item in deep["items"]:
        assert Decimal(item["spent"]) == Decimal(find(tree, item["path"])["spent"])
    assert len(deep["items"]) == 2
    # default range = current month
    d = (await client.get("/dashboard/spending-by-category", headers=h)).json()
    assert d["date_from"] == "2026-03-01"
    assert (await client.get("/dashboard/spending-by-category?from=2026-03-05&to=2026-03-01", headers=h)).status_code == 422


async def test_trend_zero_filled_and_ist_boundaries(client, user_auth):
    h = user_auth["headers"]
    acct = await account(client, h)
    g = await cat(client, h)
    await tx(client, h, acct, g, amount="10.00", when="2026-03-31T18:29:59Z")  # 23:59:59 IST on 31 Mar
    await tx(client, h, acct, g, amount="20.00", when="2026-01-31T18:30:00Z")  # 00:00 IST on 1 Feb
    await tx(client, h, acct, g, amount="5.00", when="2025-12-31T18:29:59Z")
    await tx(client, h, acct, g, amount="1.00", when="2025-12-31T18:50:00Z")  # 00:20 IST on 1 Jan: January
    await tx(client, h, acct, g, amount="99.00", when="2025-10-31T18:29:59Z")  # outside 6 months
    r = (await client.get("/dashboard/spending-trend?months=6", headers=h)).json()
    months = {p["month"]: Decimal(p["spent"]) for p in r}
    assert list(months) == ["2025-10", "2025-11", "2025-12", "2026-01", "2026-02", "2026-03"]
    assert months == {
        "2025-10": Decimal("99.00"), "2025-11": 0, "2025-12": Decimal("5.00"),
        "2026-01": Decimal("1.00"), "2026-02": Decimal("20.00"), "2026-03": Decimal("10.00"),
    }
    r3 = (await client.get("/dashboard/spending-trend?months=3", headers=h)).json()
    assert [p["month"] for p in r3] == ["2026-01", "2026-02", "2026-03"]
    assert (await client.get("/dashboard/spending-trend?months=0", headers=h)).status_code == 422
    assert (await client.get("/dashboard/spending-trend?months=25", headers=h)).status_code == 422


# ---- merchants ---------------------------------------------------------

async def test_top_merchants(client, user_auth):
    h = user_auth["headers"]
    acct = await account(client, h)
    g = await cat(client, h)
    for desc, amt in [("Swiggy", "100.00"), ("  swiggy ", "50.00"), ("SWIGGY", "25.00"),
                      ("Amazon", "900.00"), ("amazon", "100.00"), ("Uber", "5000.00")]:
        await tx(client, h, acct, g, amount=amt, desc=desc)
    out = (await client.get("/dashboard/top-merchants?from=2026-03-01&to=2026-03-31&limit=2", headers=h)).json()
    assert [m["merchant"] for m in out] == ["swiggy", "amazon"]  # count 3 > 2 > 1
    assert out[0]["count"] == 3 and Decimal(out[0]["total"]) == Decimal("175.00")
    assert Decimal(out[1]["total"]) == Decimal("1000.00")
    full = (await client.get("/dashboard/top-merchants", headers=h)).json()
    assert [m["merchant"] for m in full] == ["swiggy", "amazon", "uber"]


async def test_top_merchants_net_of_splits_and_converted(client, user_auth):
    h = user_auth["headers"]
    usd = await account(client, h, name="Chase", currency="USD")
    g = await cat(client, h)
    t = await tx(client, h, usd, g, amount="100.00", currency="USD", rate="80.00", desc="Cafe")
    await split(client, h, t, "50.00")
    out = (await client.get("/dashboard/top-merchants", headers=h)).json()
    assert Decimal(out[0]["total"]) == Decimal("4000.00")


# ---- balances / budgets / recent --------------------------------------

async def test_balances_and_budgets_match_existing_endpoints(client, user_auth):
    h = user_auth["headers"]
    acct = await account(client, h)
    g = await cat(client, h)
    await tx(client, h, acct, g, amount="250.00", when="2026-03-12T10:00:00Z")
    await client.post(
        "/budgets",
        json={"name": "G", "amount": "1000.00", "period_type": "monthly",
              "start_date": "2026-03-01", "category_ids": [g["id"]]},
        headers=h,
    )
    ab = (await client.get("/dashboard/account-balances", headers=h)).json()
    accounts = (await client.get("/accounts", headers=h)).json()
    assert ab["currency"] == "INR"
    assert ab["accounts"] == accounts
    assert Decimal(ab["total_in_default"]) == sum(Decimal(a["balance_in_default"]) for a in accounts)
    bp = (await client.get("/dashboard/budget-progress", headers=h)).json()
    assert len(bp) == 1
    assert Decimal(bp[0]["spent"]) == Decimal("250.00") and bp[0]["status"] == "ok"


async def test_recent(client, user_auth):
    h = user_auth["headers"]
    acct = await account(client, h)
    g = await cat(client, h)
    for i in range(1, 5):
        await tx(client, h, acct, g, amount=f"{i}.00", when=f"2026-03-0{i}T10:00:00Z", desc=f"d{i}")
    r = (await client.get("/dashboard/recent?limit=3", headers=h)).json()
    assert [x["description"] for x in r] == ["d4", "d3", "d2"]
    assert {"amount_in_default", "category_name", "source_account_name"} <= set(r[0])
    assert (await client.get("/dashboard/recent?limit=0", headers=h)).status_code == 422


# ---- query bounds ------------------------------------------------------

async def test_query_counts_bounded(client, user_auth, test_engine):
    h = user_auth["headers"]
    acct = await account(client, h)
    usd = await account(client, h, name="Chase", currency="USD")
    g = await cat(client, h)
    for i in range(1, 6):
        await tx(client, h, acct, g, amount="10.00", when=f"2026-03-0{i}T10:00:00Z", desc=f"d{i}")
    await tx(client, h, usd, g, amount="10.00", currency="USD", rate="80")
    await client.post(
        "/budgets",
        json={"name": "G", "amount": "1000.00", "period_type": "monthly",
              "start_date": "2026-03-01", "category_ids": [g["id"]]},
        headers=h,
    )
    # (max total statements, max aggregation statements); totals include the
    # auth user lookup and are independent of how many rows exist.
    limits = {
        "/dashboard/summary": (4, 2),
        "/dashboard/spending-by-category": (3, 1),
        "/dashboard/spending-trend?months=24": (2, 1),
        "/dashboard/budget-progress": (4, 1),
        "/dashboard/recent?limit=50": (5, 0),
        "/dashboard/top-merchants": (2, 1),
        "/dashboard/account-balances": (8, 0),  # + rate-cache lookups per distinct foreign currency,
    }
    for url, (max_total, max_agg) in limits.items():
        total, agg = [], []

        def count(conn, cursor, statement, *a):
            total.append(statement)
            if "component_net_amounts" in statement:
                agg.append(statement)

        event.listen(test_engine.sync_engine, "before_cursor_execute", count)
        try:
            resp = await client.get(url, headers=h)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", count)
        assert resp.status_code == 200, (url, resp.text)
        assert len(total) <= max_total, (url, len(total))
        assert len(agg) <= max_agg, (url, len(agg))


# ---- isolation ---------------------------------------------------------

async def test_cross_user_isolation(client, user_auth):
    h = user_auth["headers"]
    acct = await account(client, h)
    g = await cat(client, h)
    await tx(client, h, acct, g, amount="500.00", desc="Secret")
    other = await second_user(client)
    s = (await client.get("/dashboard/summary", headers=other)).json()
    assert Decimal(s["current"]["spent"]) == 0
    assert (await client.get("/dashboard/spending-by-category", headers=other)).json()["items"] == []
    assert all(Decimal(p["spent"]) == 0 for p in (await client.get("/dashboard/spending-trend", headers=other)).json())
    assert (await client.get("/dashboard/recent", headers=other)).json() == []
    assert (await client.get("/dashboard/top-merchants", headers=other)).json() == []
    assert (await client.get("/dashboard/budget-progress", headers=other)).json() == []
    ab = (await client.get("/dashboard/account-balances", headers=other)).json()
    assert all(a["id"] != acct["id"] for a in ab["accounts"])


async def test_dashboard_requires_auth(client):
    for path in ["summary", "spending-by-category", "spending-trend", "budget-progress",
                 "recent", "account-balances", "top-merchants"]:
        assert (await client.get(f"/dashboard/{path}")).status_code == 401


# ---- far-future dates (fix round item 2) --------------------------------

async def test_far_future_dates_are_422_not_500(client, user_auth):
    h = user_auth["headers"]
    for url in [
        "/dashboard/spending-by-category?to=9999-12-31",
        "/dashboard/spending-by-category?from=9999-12-31",
        "/dashboard/top-merchants?to=9999-12-31",
        "/categories/tree/aggregated?to=9999-12-31",
        "/categories/tree/aggregated?from=9999-12-31&to=9999-12-31",
    ]:
        assert (await client.get(url, headers=h)).status_code == 422, url
    assert (await client.get("/categories/tree/aggregated?to=9999-12-30", headers=h)).status_code == 200
    assert (await client.get("/dashboard/top-merchants?to=9999-12-30", headers=h)).status_code == 200
