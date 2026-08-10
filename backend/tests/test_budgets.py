"""Budget tests (NEXT_TASK.md §C, F29).

compute_period_bounds is a pure function — unit-tested directly with
hand-computed cases. The API tests anchor budgets at *today* so the
computed period always contains the test expense dates, whatever day
the suite runs on.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import event

from app.models import Split

BASE_TXN = {
    "date": None,  # set per test
    "description": "Groceries at BigBasket",
    "total_amount": "1000.00",
    "currency": "INR",
    "type": "expense",
    "notes": None,
}


def today_iso_time():
    return f"{date.today().isoformat()}T10:00:00Z"


async def register_second_user(client):
    resp = await client.post(
        "/auth/register",
        json={"email": f"other-{uuid.uuid4().hex[:10]}@example.com", "password": "password123", "name": "Other"},
    )
    assert resp.status_code == 201
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def setup_account(client, headers, **overrides):
    payload = {
        "name": "HDFC Savings",
        "type": "bank",
        "currency": "INR",
        "opening_balance": "10000.00",
        **overrides,
    }
    resp = await client.post("/accounts", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def get_categories(client, headers):
    resp = await client.get("/categories", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def cat_by_path(cats, path):
    return next(c for c in cats if c["path"] == path)


async def create_expense(client, headers, account_id, category_id, amount="1000.00"):
    payload = {
        **BASE_TXN,
        "date": today_iso_time(),
        "source_account_id": account_id,
        "components": [{"category_id": category_id, "amount": amount, "description": "Groceries"}],
    }
    resp = await client.post("/transactions", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def create_budget(client, headers, **payload):
    resp = await client.post("/budgets", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# compute_period_bounds — pure unit cases (NEXT_TASK.md §C11, F29)
# ---------------------------------------------------------------------------

from app.budgets.service import compute_period_bounds


async def test_period_bounds_fixed_strides():
    start = date(2026, 8, 1)
    assert compute_period_bounds("daily", start, date(2026, 8, 10)) == (date(2026, 8, 10), date(2026, 8, 10))
    assert compute_period_bounds("weekly", start, date(2026, 8, 10)) == (date(2026, 8, 8), date(2026, 8, 14))
    assert compute_period_bounds("biweekly", start, date(2026, 8, 10)) == (date(2026, 8, 1), date(2026, 8, 14))
    # Exact boundary: today == next period start belongs to the next period.
    assert compute_period_bounds("weekly", start, date(2026, 8, 8)) == (date(2026, 8, 8), date(2026, 8, 14))


async def test_period_bounds_calendar_strides():
    start = date(2026, 1, 15)
    # Anchor-day aligned: today Aug 10 is still inside the period that
    # started Jul 15 (the next period starts Aug 15).
    assert compute_period_bounds("monthly", start, date(2026, 8, 10)) == (date(2026, 7, 15), date(2026, 8, 14))
    assert compute_period_bounds("quarterly", start, date(2026, 8, 10)) == (date(2026, 7, 15), date(2026, 10, 14))
    assert compute_period_bounds("half_yearly", start, date(2026, 8, 10)) == (date(2026, 7, 15), date(2027, 1, 14))
    assert compute_period_bounds("yearly", start, date(2026, 8, 10)) == (date(2026, 1, 15), date(2027, 1, 14))
    assert compute_period_bounds("yearly", start, date(2027, 8, 10)) == (date(2027, 1, 15), date(2028, 1, 14))


async def test_period_bounds_jan31_clamp():
    # Anchor on the 31st: the February period clamps to the 28th (2026 is not
    # a leap year). Feb 15 still falls in the period that started Jan 31.
    start = date(2026, 1, 31)
    assert compute_period_bounds("monthly", start, date(2026, 2, 15)) == (date(2026, 1, 31), date(2026, 2, 27))
    assert compute_period_bounds("monthly", start, date(2026, 2, 28)) == (date(2026, 2, 28), date(2026, 3, 30))

    # Leap year: February has 29 days.
    start = date(2024, 1, 31)
    assert compute_period_bounds("monthly", start, date(2024, 2, 29)) == (date(2024, 2, 29), date(2024, 3, 30))


async def test_period_bounds_future_anchor_returns_first_period():
    start = date(2026, 12, 1)
    assert compute_period_bounds("monthly", start, date(2026, 8, 10)) == (date(2026, 12, 1), date(2026, 12, 31))
    assert compute_period_bounds("daily", start, date(2026, 8, 10)) == (date(2026, 12, 1), date(2026, 12, 1))


# ---------------------------------------------------------------------------
# CRUD + progress through the API
# ---------------------------------------------------------------------------


async def test_create_and_list_budget(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    created = await create_budget(
        client, user_auth["headers"],
        name="Monthly Groceries", amount="5000.00", period_type="monthly",
        start_date=date.today().isoformat(), category_ids=[groceries["id"]],
    )
    assert created["name"] == "Monthly Groceries"
    assert created["amount"] == "5000.00"
    assert created["is_active"] is True
    assert created["category_ids"] == [groceries["id"]]

    resp = await client.get("/budgets", headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body) == 1
    assert body[0]["id"] == created["id"]
    assert body[0]["period_start"] == date.today().isoformat()
    assert body[0]["spent"] == "0.00"
    assert body[0]["remaining"] == "5000.00"
    assert body[0]["status"] == "ok"


async def test_budget_progress_net_of_splits(client, user_auth, session):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    tx = await create_expense(client, user_auth["headers"], account["id"], groceries["id"])
    component_id = tx["components"][0]["id"]
    session.add(
        Split(
            transaction_id=uuid.UUID(tx["id"]),
            component_id=uuid.UUID(component_id),
            person_name="Friend",
            amount=Decimal("250.00"),
            type="owed_to_me",
            is_settled=False,
        )
    )
    await session.commit()

    budget = await create_budget(
        client, user_auth["headers"],
        name="Monthly Groceries", amount="1000.00", period_type="monthly",
        start_date=date.today().isoformat(), category_ids=[groceries["id"]],
    )

    resp = await client.get(f"/budgets/{budget['id']}", headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert detail["spent"] == "750.00"
    assert detail["remaining"] == "250.00"
    assert detail["percent_used"] == 75.0
    assert detail["status"] == "warning"
    breakdown = detail["categories"]
    assert breakdown[0]["category_id"] == groceries["id"]
    assert breakdown[0]["path"] == "expenses/essentials/groceries"
    assert breakdown[0]["spent"] == "750.00"


async def test_budget_status_bands(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    await create_expense(client, user_auth["headers"], account["id"], groceries["id"])  # 1000 spent

    for amount, expected in [("5000.00", "ok"), ("1000.00", "warning"), ("500.00", "over")]:
        budget = await create_budget(
            client, user_auth["headers"],
            name=f"Budget {amount}", amount=amount, period_type="monthly",
            start_date=date.today().isoformat(), category_ids=[groceries["id"]],
        )
        resp = await client.get(f"/budgets/{budget['id']}", headers=user_auth["headers"])
        assert resp.json()["status"] == expected, amount


async def test_budget_rejects_non_leaf_categories(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    essentials = cat_by_path(cats, "expenses/essentials")

    resp = await client.post(
        "/budgets",
        json={
            "name": "Bad", "amount": "1000.00", "period_type": "monthly",
            "start_date": date.today().isoformat(), "category_ids": [essentials["id"]],
        },
        headers=user_auth["headers"],
    )
    assert resp.status_code == 422

    resp = await client.post(
        "/budgets",
        json={
            "name": "Bad", "amount": "1000.00", "period_type": "monthly",
            "start_date": date.today().isoformat(), "category_ids": [],
        },
        headers=user_auth["headers"],
    )
    assert resp.status_code == 422

    resp = await client.post(
        "/budgets",
        json={
            "name": "Bad", "amount": "0.00", "period_type": "monthly",
            "start_date": date.today().isoformat(), "category_ids": [cat_by_path(cats, "expenses/essentials/groceries")["id"]],
        },
        headers=user_auth["headers"],
    )
    assert resp.status_code == 422


async def test_budget_update_replaces_categories(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    utilities = cat_by_path(cats, "expenses/essentials/utilities")

    budget = await create_budget(
        client, user_auth["headers"],
        name="Groceries", amount="1000.00", period_type="weekly",
        start_date=(date.today() - timedelta(days=3)).isoformat(), category_ids=[groceries["id"]],
    )

    resp = await client.put(
        f"/budgets/{budget['id']}",
        json={"name": "Home", "category_ids": [groceries["id"], utilities["id"]]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert updated["name"] == "Home"
    assert sorted(updated["category_ids"]) == sorted([groceries["id"], utilities["id"]])


async def test_budget_delete_and_inactive_filter(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    budget = await create_budget(
        client, user_auth["headers"],
        name="Temp", amount="1000.00", period_type="monthly",
        start_date=date.today().isoformat(), category_ids=[groceries["id"]],
    )

    resp = await client.put(f"/budgets/{budget['id']}", json={"is_active": False}, headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text

    resp = await client.get("/budgets", headers=user_auth["headers"])
    assert resp.json() == []
    resp = await client.get("/budgets", params={"include_inactive": True}, headers=user_auth["headers"])
    assert len(resp.json()) == 1

    resp = await client.delete(f"/budgets/{budget['id']}", headers=user_auth["headers"])
    assert resp.status_code == 204
    resp = await client.get("/budgets", params={"include_inactive": True}, headers=user_auth["headers"])
    assert resp.json() == []


async def test_budget_scoped_to_caller(client, user_auth):
    headers_b = await register_second_user(client)
    cats_b = await get_categories(client, headers_b)
    groceries_b = cat_by_path(cats_b, "expenses/essentials/groceries")

    other_budget = await create_budget(
        client, headers_b,
        name="Other's", amount="1000.00", period_type="monthly",
        start_date=date.today().isoformat(), category_ids=[groceries_b["id"]],
    )

    resp = await client.get(f"/budgets/{other_budget['id']}", headers=user_auth["headers"])
    assert resp.status_code == 404
    resp = await client.put(f"/budgets/{other_budget['id']}", json={"name": "Hacked"}, headers=user_auth["headers"])
    assert resp.status_code == 404
    resp = await client.delete(f"/budgets/{other_budget['id']}", headers=user_auth["headers"])
    assert resp.status_code == 404


async def test_budgets_list_single_aggregation_query(client, user_auth, test_engine):
    """Budgets sharing a (period_start, period_end) window must cost exactly
    one component_net_amounts query for the whole list (NEXT_TASK.md §C13)."""
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    utilities = cat_by_path(cats, "expenses/essentials/utilities")
    await create_expense(client, user_auth["headers"], account["id"], groceries["id"])

    for name, category_id in [("A", groceries["id"]), ("B", utilities["id"])]:
        await create_budget(
            client, user_auth["headers"],
            name=name, amount="1000.00", period_type="monthly",
            start_date=date.today().isoformat(), category_ids=[category_id],
        )

    aggregation_queries = []

    def _count(conn, cursor, statement, parameters, context, executemany):
        if "component_net_amounts" in statement:
            aggregation_queries.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", _count)
    try:
        resp = await client.get("/budgets", headers=user_auth["headers"])
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", _count)

    assert resp.status_code == 200, resp.text
    assert len(resp.json()) == 2
    assert len(aggregation_queries) == 1
