"""Split tests (NEXT_TASK.md §E25).

Every split here is created through the API — the Phase 3 aggregation test
inserted the row directly; this phase must prove the API path end to end.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import event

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


def find_node(tree, path):
    for node in tree:
        if node["path"] == path:
            return node
        found = find_node(node["children"], path)
        if found is not None:
            return found
    return None


async def create_expense(client, headers, account_id, category_id, *, amount="1000.00", when=None):
    payload = {
        **BASE_TXN,
        "date": when or today_iso_time(),
        "total_amount": amount,
        "source_account_id": account_id,
        "components": [{"category_id": category_id, "amount": amount, "description": "Groceries"}],
    }
    resp = await client.post("/transactions", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def create_split(client, headers, tx_id, **overrides):
    payload = {"person_name": "Friend", "amount": "250.00", "type": "owed_to_me", **overrides}
    return await client.post(f"/transactions/{tx_id}/splits", json=payload, headers=headers)


async def create_expense_with_split(client, headers, account, category_id, *, amount="1000.00", split_amount="250.00"):
    tx = await create_expense(client, headers, account["id"], category_id, amount=amount)
    resp = await create_split(
        client, headers, tx["id"],
        person_name="Friend", amount=split_amount, type="owed_to_me",
        component_id=tx["components"][0]["id"],
    )
    assert resp.status_code == 201, resp.text
    return tx, resp.json()


async def splits_account(client, headers):
    resp = await client.get("/accounts", headers=headers)
    assert resp.status_code == 200, resp.text
    return next(a for a in resp.json() if a["type"] == "splits")


async def aggregated(client, headers, **params):
    # The API query param is "from"; the helper keyword is from_ (reserved).
    query = {("from" if key == "from_" else key): value for key, value in params.items()}
    resp = await client.get("/categories/tree/aggregated", params=query, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_split_via_api_reduces_aggregation_and_detail(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    tx = await create_expense(client, user_auth["headers"], account["id"], groceries["id"])
    component_id = tx["components"][0]["id"]

    # person_name is stripped on write (B7).
    resp = await create_split(
        client, user_auth["headers"], tx["id"],
        person_name="  Friend  ", amount="250.00", type="owed_to_me", component_id=component_id,
    )
    assert resp.status_code == 201, resp.text
    split = resp.json()
    assert split["transaction_id"] == tx["id"]
    assert split["component_id"] == component_id
    assert split["person_name"] == "Friend"
    assert split["amount"] == "250.00"
    assert split["type"] == "owed_to_me"
    assert split["is_settled"] is False
    assert split["settled_date"] is None

    tree = await aggregated(
        client, user_auth["headers"],
        from_=date.today().isoformat(), to=date.today().isoformat(),
    )
    for path in ("expenses/essentials/groceries", "expenses/essentials", "expenses"):
        node = find_node(tree, path)
        assert node is not None, f"missing {path}"
        assert node["spent"] == "750.00", f"{path} spent {node['spent']}"

    resp = await client.get(f"/transactions/{tx['id']}", headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert detail["total_amount"] == "1000.00"
    assert detail["gross_amount"] == "1000.00"
    assert detail["net_amount"] == "750.00"
    assert detail["components"][0]["amount"] == "1000.00"
    assert detail["components"][0]["net_amount"] == "750.00"
    assert len(detail["splits"]) == 1
    assert detail["splits"][0]["person_name"] == "Friend"


async def test_splits_account_balance_delta(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    # owed_to_me ₹250 → Splits account +250.
    tx1 = await create_expense(client, user_auth["headers"], account["id"], groceries["id"])
    resp = await create_split(
        client, user_auth["headers"], tx1["id"],
        person_name="Friend", amount="250.00", type="owed_to_me",
        component_id=tx1["components"][0]["id"],
    )
    assert resp.status_code == 201, resp.text
    assert (await splits_account(client, user_auth["headers"]))["balance"] == "250.00"

    # i_owe ₹300 on another transaction → −50 overall.
    tx2 = await create_expense(client, user_auth["headers"], account["id"], groceries["id"])
    resp = await create_split(
        client, user_auth["headers"], tx2["id"],
        person_name="Me", amount="300.00", type="i_owe",
        component_id=tx2["components"][0]["id"],
    )
    assert resp.status_code == 201, resp.text
    assert (await splits_account(client, user_auth["headers"]))["balance"] == "-50.00"


async def test_settle_writes_transfer_and_keeps_category_totals(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    tx, split = await create_expense_with_split(client, user_auth["headers"], account, groceries["id"])
    splits = await splits_account(client, user_auth["headers"])
    assert splits["balance"] == "250.00"

    resp = await client.post(
        f"/splits/{split['id']}/settle",
        json={"account_id": account["id"], "settled_date": date.today().isoformat()},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["split"]["is_settled"] is True
    assert body["split"]["settled_date"] == date.today().isoformat()
    assert body["transaction_id"]

    # Splits balance returns to 0; the settlement account gained 250
    # (opening 10000 − expense 1000 + settled 250 = 9250).
    assert (await splits_account(client, user_auth["headers"]))["balance"] == "0.00"
    accounts = (await client.get("/accounts", headers=user_auth["headers"])).json()
    hdfc = next(a for a in accounts if a["id"] == account["id"])
    assert hdfc["balance"] == "9250.00"

    # A confirmed transfer transaction exists: Splits → settlement account.
    resp = await client.get("/transactions", params={"type": "transfer"}, headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    transfers = [t for t in resp.json()["items"] if t["description"].startswith("Split settlement —")]
    assert len(transfers) == 1
    transfer = transfers[0]
    assert transfer["source_account_id"] == splits["id"]
    assert transfer["destination_account_id"] == account["id"]
    assert transfer["total_amount"] == "250.00"
    assert transfer["status"] == "confirmed"

    # Category totals are unchanged by settlement.
    tree = await aggregated(
        client, user_auth["headers"],
        from_=date.today().isoformat(), to=date.today().isoformat(),
    )
    assert find_node(tree, "expenses/essentials/groceries")["spent"] == "750.00"

    # Settle twice → 409; delete a settled split → 409.
    resp = await client.post(
        f"/splits/{split['id']}/settle", json={"account_id": account["id"]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 409
    resp = await client.delete(f"/splits/{split['id']}", headers=user_auth["headers"])
    assert resp.status_code == 409

    # Delete an unsettled split → balance and aggregation both return to gross.
    tx2, split2 = await create_expense_with_split(client, user_auth["headers"], account, groceries["id"])
    resp = await client.delete(f"/splits/{split2['id']}", headers=user_auth["headers"])
    assert resp.status_code == 204
    assert (await splits_account(client, user_auth["headers"]))["balance"] == "0.00"
    tree = await aggregated(
        client, user_auth["headers"],
        from_=date.today().isoformat(), to=date.today().isoformat(),
    )
    # First expense still nets 750; the deleted split's expense is back to 1000.
    assert find_node(tree, "expenses/essentials/groceries")["spent"] == "1750.00"


async def test_oversplitting_a_component_is_rejected(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    tx = await create_expense(client, user_auth["headers"], account["id"], groceries["id"])
    component_id = tx["components"][0]["id"]

    resp = await create_split(
        client, user_auth["headers"], tx["id"],
        person_name="A", amount="250.00", type="owed_to_me", component_id=component_id,
    )
    assert resp.status_code == 201, resp.text
    resp = await create_split(
        client, user_auth["headers"], tx["id"],
        person_name="B", amount="800.00", type="owed_to_me", component_id=component_id,
    )
    assert resp.status_code == 422


async def test_component_id_resolution(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    utilities = cat_by_path(cats, "expenses/essentials/utilities")

    # Two components + omitted component_id → 422.
    payload = {
        **BASE_TXN,
        "date": today_iso_time(),
        "total_amount": "1000.00",
        "source_account_id": account["id"],
        "components": [
            {"category_id": groceries["id"], "amount": "600.00", "description": "Groceries"},
            {"category_id": utilities["id"], "amount": "400.00", "description": "Utilities"},
        ],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 201, resp.text
    two_component_tx = resp.json()
    resp = await create_split(
        client, user_auth["headers"], two_component_tx["id"],
        person_name="Friend", amount="100.00", type="owed_to_me",
    )
    assert resp.status_code == 422

    # One component + omitted → auto-attached to it.
    tx = await create_expense(client, user_auth["headers"], account["id"], groceries["id"])
    resp = await create_split(
        client, user_auth["headers"], tx["id"],
        person_name="Friend", amount="100.00", type="owed_to_me",
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["component_id"] == tx["components"][0]["id"]

    # Transfers carry no components and (R9) cannot carry splits at all → 422.
    wallet = await setup_account(client, user_auth["headers"], name="Wallet")
    resp = await client.post(
        "/transactions",
        json={
            **BASE_TXN,
            "date": today_iso_time(),
            "description": "Move money",
            "total_amount": "500.00",
            "type": "transfer",
            "source_account_id": account["id"],
            "destination_account_id": wallet["id"],
            "components": [],
        },
        headers=user_auth["headers"],
    )
    assert resp.status_code == 201, resp.text
    transfer_tx = resp.json()
    resp = await create_split(
        client, user_auth["headers"], transfer_tx["id"],
        person_name="Friend", amount="50.00", type="i_owe",
    )
    assert resp.status_code == 422, resp.text


async def test_summary_nets_per_person_in_one_query_and_excludes_settled(client, user_auth, test_engine):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    # Alice: owed 250 on a today expense, i_owe 100 on a yesterday expense.
    tx1 = await create_expense(client, user_auth["headers"], account["id"], groceries["id"], when=today_iso_time())
    resp = await create_split(
        client, user_auth["headers"], tx1["id"],
        person_name="Alice", amount="250.00", type="owed_to_me",
        component_id=tx1["components"][0]["id"],
    )
    assert resp.status_code == 201, resp.text
    tx2 = await create_expense(
        client, user_auth["headers"], account["id"], groceries["id"],
        when=(date.today() - timedelta(days=1)).isoformat() + "T10:00:00Z",
    )
    resp = await create_split(
        client, user_auth["headers"], tx2["id"],
        person_name="Alice", amount="100.00", type="i_owe",
        component_id=tx2["components"][0]["id"],
    )
    assert resp.status_code == 201, resp.text
    alice_i_owe = resp.json()
    # Bob: owed 300 on a two-days-ago expense.
    tx3 = await create_expense(
        client, user_auth["headers"], account["id"], groceries["id"],
        when=(date.today() - timedelta(days=2)).isoformat() + "T10:00:00Z",
    )
    resp = await create_split(
        client, user_auth["headers"], tx3["id"],
        person_name="Bob", amount="300.00", type="owed_to_me",
        component_id=tx3["components"][0]["id"],
    )
    assert resp.status_code == 201, resp.text

    # Settle Alice's i_owe split — it must drop out of the summary.
    resp = await client.post(
        f"/splits/{alice_i_owe['id']}/settle", json={"account_id": account["id"]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200, resp.text

    queries = []

    def _count(conn, cursor, statement, parameters, context, executemany):
        if "from splits" in statement.lower():
            queries.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", _count)
    try:
        resp = await client.get("/splits/summary", headers=user_auth["headers"])
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", _count)

    assert resp.status_code == 200, resp.text
    assert len(queries) == 1, "summary must issue exactly one aggregation query"
    body = resp.json()
    by_person = {p["person_name"]: p for p in body["people"]}
    alice = by_person["Alice"]
    assert alice["owed_to_me"] == "250.00"
    assert alice["i_owe"] == "0.00"
    assert alice["net"] == "250.00"
    assert alice["split_count"] == 1
    assert by_person["Bob"]["owed_to_me"] == "300.00"
    assert by_person["Bob"]["net"] == "300.00"
    assert body["total_owed_to_me"] == "550.00"
    assert body["total_i_owe"] == "0.00"
    assert body["net"] == "550.00"

    # Flat list: newest transaction first, joined with transaction fields.
    resp = await client.get("/splits", headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert len(rows) == 3
    assert rows[0]["transaction_date"].startswith(date.today().isoformat())
    assert {r["person_name"] for r in rows} == {"Alice", "Bob"}
    assert all("transaction_description" in r and "currency" in r for r in rows)


async def test_another_users_split_returns_404(client, user_auth):
    account_a = await setup_account(client, user_auth["headers"])
    cats_a = await get_categories(client, user_auth["headers"])
    groceries_a = cat_by_path(cats_a, "expenses/essentials/groceries")

    headers_b = await register_second_user(client)
    account_b = await setup_account(client, headers_b)
    cats_b = await get_categories(client, headers_b)
    groceries_b = cat_by_path(cats_b, "expenses/essentials/groceries")
    tx_b = await create_expense(client, headers_b, account_b["id"], groceries_b["id"])
    resp = await create_split(
        client, headers_b, tx_b["id"],
        person_name="Friend", amount="100.00", type="owed_to_me",
        component_id=tx_b["components"][0]["id"],
    )
    assert resp.status_code == 201, resp.text
    split_b = resp.json()

    # A's token sees none of B's rows — 404, never 403.
    resp = await client.post(
        f"/transactions/{tx_b['id']}/splits",
        json={"person_name": "Hacker", "amount": "1.00", "type": "i_owe"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 404
    resp = await client.get(f"/transactions/{tx_b['id']}/splits", headers=user_auth["headers"])
    assert resp.status_code == 404
    resp = await client.post(
        f"/splits/{split_b['id']}/settle", json={"account_id": account_a["id"]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 404
    resp = await client.delete(f"/splits/{split_b['id']}", headers=user_auth["headers"])
    assert resp.status_code == 404

    # A's summary and list never leak B's rows.
    resp = await client.get("/splits/summary", headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["people"] == []
    resp = await client.get("/splits", headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    assert resp.json() == []

    # B settling with a foreign account_id is a 404.
    resp = await client.post(
        f"/splits/{split_b['id']}/settle", json={"account_id": account_a["id"]},
        headers=headers_b,
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Round 2 review fixes
# ---------------------------------------------------------------------------


async def _groceries(client, headers):
    cats = await get_categories(client, headers)
    return cat_by_path(cats, "expenses/essentials/groceries")


async def test_update_with_components_rejected_when_transaction_has_splits(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    groceries = await _groceries(client, h)
    tx, _ = await create_expense_with_split(client, h, account, groceries["id"])

    comps = [
        {"category_id": groceries["id"], "amount": "600.00"},
        {"category_id": groceries["id"], "amount": "400.00"},
    ]
    resp = await client.put(f"/transactions/{tx['id']}", json={"components": comps}, headers=h)
    assert resp.status_code == 409
    # total_amount change requires components, so it is covered too.
    resp = await client.put(
        f"/transactions/{tx['id']}",
        json={"total_amount": "900.00", "components": [{"category_id": groceries["id"], "amount": "900.00"}]},
        headers=h,
    )
    assert resp.status_code == 409
    resp = await client.put(
        f"/transactions/{tx['id']}",
        json={"type": "transfer", "destination_account_id": account["id"]},
        headers=h,
    )
    assert resp.status_code == 409
    # Non-structural edits still work and net stays 750.
    resp = await client.put(f"/transactions/{tx['id']}", json={"description": "Renamed"}, headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["net_amount"] == "750.00"
    assert resp.json()["components"][0]["net_amount"] == "750.00"


async def test_delete_transaction_with_settled_split_is_409(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    groceries = await _groceries(client, h)
    tx, split = await create_expense_with_split(client, h, account, groceries["id"])
    resp = await client.post(f"/splits/{split['id']}/settle", json={"account_id": account["id"]}, headers=h)
    assert resp.status_code == 200
    resp = await client.delete(f"/transactions/{tx['id']}", headers=h)
    assert resp.status_code == 409
    assert (await splits_account(client, h))["balance"] == "0.00"


async def test_delete_transaction_with_unsettled_split_cascades(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    groceries = await _groceries(client, h)
    tx, _ = await create_expense_with_split(client, h, account, groceries["id"])
    assert (await splits_account(client, h))["balance"] == "250.00"
    resp = await client.delete(f"/transactions/{tx['id']}", headers=h)
    assert resp.status_code == 204
    assert (await splits_account(client, h))["balance"] == "0.00"


async def test_put_exchange_rate_null_is_not_a_500(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    groceries = await _groceries(client, h)
    tx = await create_expense(client, h, account["id"], groceries["id"])
    resp = await client.put(
        f"/transactions/{tx['id']}", json={"exchange_rate": None, "description": "x"}, headers=h
    )
    assert resp.status_code == 200, resp.text
    assert Decimal(resp.json()["exchange_rate"]) == Decimal("1")
    resp = await client.put(f"/transactions/{tx['id']}", json={"exchange_rate": None}, headers=h)
    assert resp.status_code == 200, resp.text


async def test_per_split_rounding_leaves_splits_balance_exactly_zero(client, user_auth):
    h = user_auth["headers"]
    inr = await setup_account(client, h)
    usd = await setup_account(client, h, name="Chase", currency="USD")
    groceries = await _groceries(client, h)
    payload = {
        **BASE_TXN,
        "date": today_iso_time(),
        "currency": "USD",
        "total_amount": "100.00",
        "exchange_rate": "83.123456",
        "source_account_id": usd["id"],
        "components": [{"category_id": groceries["id"], "amount": "100.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=h)
    assert resp.status_code == 201, resp.text
    tx = resp.json()
    ids = []
    for _ in range(2):
        resp = await create_split(client, h, tx["id"], amount="10.00", component_id=tx["components"][0]["id"])
        assert resp.status_code == 201, resp.text
        ids.append(resp.json()["id"])

    # 10 * 83.123456 = 831.23456 -> 831.23 per split (sum 1662.46, not 1662.47).
    assert (await splits_account(client, h))["balance"] == "1662.46"
    summary = (await client.get("/splits/summary", headers=h)).json()
    assert summary["people"][0]["owed_to_me"] == "1662.46"

    for split_id in ids:
        resp = await client.post(f"/splits/{split_id}/settle", json={"account_id": inr["id"]}, headers=h)
        assert resp.status_code == 200, resp.text
    assert (await splits_account(client, h))["balance"] == "0.00"


async def test_settle_and_delete_lock_the_split_row(client, user_auth, test_engine):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    groceries = await _groceries(client, h)
    _, split = await create_expense_with_split(client, h, account, groceries["id"])
    statements = []

    def capture(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", capture)
    try:
        await client.post(f"/splits/{split['id']}/settle", json={"account_id": account["id"]}, headers=h)
        await client.delete(f"/splits/{split['id']}", headers=h)  # 409, but still locks
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", capture)
    assert sum("FOR UPDATE" in s for s in statements) >= 2


async def test_settle_into_different_currency_account_is_422(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    usd = await setup_account(client, h, name="Chase", currency="USD")
    groceries = await _groceries(client, h)
    _, split = await create_expense_with_split(client, h, account, groceries["id"])
    resp = await client.post(f"/splits/{split['id']}/settle", json={"account_id": usd["id"]}, headers=h)
    assert resp.status_code == 422
    assert (await splits_account(client, h))["balance"] == "250.00"


async def test_settle_into_inactive_account_is_422_and_transfer_dated_settled_date(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    other = await setup_account(client, h, name="Other")
    groceries = await _groceries(client, h)
    _, split = await create_expense_with_split(client, h, account, groceries["id"])
    assert (await client.delete(f"/accounts/{other['id']}", headers=h)).status_code == 204
    resp = await client.post(f"/splits/{split['id']}/settle", json={"account_id": other["id"]}, headers=h)
    assert resp.status_code == 422

    when = (date.today() - timedelta(days=3)).isoformat()
    resp = await client.post(
        f"/splits/{split['id']}/settle",
        json={"account_id": account["id"], "settled_date": when},
        headers=h,
    )
    assert resp.status_code == 200, resp.text
    tx = (await client.get(f"/transactions/{resp.json()['transaction_id']}", headers=h)).json()
    assert tx["date"].startswith(when)


async def test_split_on_transfer_is_422_and_transfer_net_is_gross(client, user_auth):
    h = user_auth["headers"]
    a = await setup_account(client, h)
    b = await setup_account(client, h, name="Second")
    resp = await client.post(
        "/transactions",
        json={
            **BASE_TXN,
            "date": today_iso_time(),
            "type": "transfer",
            "description": "Move",
            "total_amount": "500.00",
            "source_account_id": a["id"],
            "destination_account_id": b["id"],
            "components": [],
        },
        headers=h,
    )
    assert resp.status_code == 201, resp.text
    tx = resp.json()
    assert tx["net_amount"] == "500.00" and tx["gross_amount"] == "500.00"
    resp = await create_split(client, h, tx["id"])
    assert resp.status_code == 422


async def test_account_currency_immutable_with_transactions_and_for_splits(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    empty = await setup_account(client, h, name="Empty")
    groceries = await _groceries(client, h)
    await create_expense(client, h, account["id"], groceries["id"])

    resp = await client.put(f"/accounts/{account['id']}", json={"currency": "USD"}, headers=h)
    assert resp.status_code == 422
    # Same value is not a change.
    resp = await client.put(f"/accounts/{account['id']}", json={"currency": "INR"}, headers=h)
    assert resp.status_code == 200
    resp = await client.put(f"/accounts/{empty['id']}", json={"currency": "USD"}, headers=h)
    assert resp.status_code == 200
    assert resp.json()["currency"] == "USD"
    sp = await splits_account(client, h)
    resp = await client.put(f"/accounts/{sp['id']}", json={"currency": "USD"}, headers=h)
    assert resp.status_code == 422


async def test_account_reads_commit_rates_and_tolerate_missing_rate(monkeypatch, client, user_auth, session):
    from sqlalchemy import func, select

    from app.currency.service import RateFetchError
    from app.models import CurrencyRate

    h = user_auth["headers"]
    # Patch BEFORE creating accounts: creation also resolves rates, and the real
    # API now answers (redirects are followed), which would cache a live rate.
    async def fake_fetch(base):
        if base == "EUR":
            raise RateFetchError("down")
        return {"INR": Decimal("80.00")}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", fake_fetch)
    await setup_account(client, h, name="Chase", currency="USD")
    await setup_account(client, h, name="Euro", currency="EUR")
    resp = await client.get("/accounts", headers=h)
    assert resp.status_code == 200, resp.text
    by_name = {a["name"]: a for a in resp.json()}
    assert by_name["Chase"]["balance_in_default"] == "800000.00"
    assert by_name["Euro"]["balance_in_default"] is None
    assert by_name["Euro"]["balance"] == "10000.00"
    # The fetched USD rate was committed by the read handler.
    count = (
        await session.execute(select(func.count()).select_from(CurrencyRate).where(CurrencyRate.base_currency == "USD"))
    ).scalar_one()
    assert count >= 1


async def _usd_tx_with_settled_split(client, h):
    inr = await setup_account(client, h)
    usd = await setup_account(client, h, name="Chase", currency="USD")
    groceries = await _groceries(client, h)
    payload = {
        **BASE_TXN,
        "date": today_iso_time(),
        "currency": "USD",
        "total_amount": "100.00",
        "exchange_rate": "83.123456",
        "source_account_id": usd["id"],
        "components": [{"category_id": groceries["id"], "amount": "100.00"}],
    }
    tx = (await client.post("/transactions", json=payload, headers=h)).json()
    split = (
        await create_split(client, h, tx["id"], amount="10.00", component_id=tx["components"][0]["id"])
    ).json()
    resp = await client.post(f"/splits/{split['id']}/settle", json={"account_id": inr["id"]}, headers=h)
    assert resp.status_code == 200, resp.text
    return tx, inr, usd, groceries


async def test_transaction_with_settled_split_is_ledger_locked(client, user_auth):
    h = user_auth["headers"]
    tx, inr, usd, groceries = await _usd_tx_with_settled_split(client, h)
    url = f"/transactions/{tx['id']}"
    assert (await splits_account(client, h))["balance"] == "0.00"

    for body in (
        {"exchange_rate": "90"},
        {"currency": "INR", "source_account_id": inr["id"]},
        {"source_account_id": inr["id"]},
        {"type": "income", "destination_account_id": usd["id"], "source_account_id": None},
        {"total_amount": "200.00", "components": [{"category_id": groceries["id"], "amount": "200.00"}]},
    ):
        resp = await client.put(url, json=body, headers=h)
        assert resp.status_code == 409, (body, resp.text)
    assert (await splits_account(client, h))["balance"] == "0.00"

    # Unchanged effective values and descriptive fields stay editable.
    resp = await client.put(
        url,
        json={"description": "Renamed", "notes": "n", "exchange_rate": "83.123456", "total_amount": "100.00",
              "currency": "USD", "type": "expense"},
        headers=h,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["description"] == "Renamed"


async def test_any_split_blocks_every_type_change(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    groceries = await _groceries(client, h)
    tx, _ = await create_expense_with_split(client, h, account, groceries["id"])
    resp = await client.put(
        f"/transactions/{tx['id']}",
        json={"type": "income", "destination_account_id": account["id"], "source_account_id": None},
        headers=h,
    )
    assert resp.status_code == 409


async def _full_resend(client, h, tx, **override):
    body = {
        "description": tx["description"],
        "total_amount": tx["total_amount"],
        "currency": tx["currency"],
        "type": tx["type"],
        "source_account_id": tx["source_account_id"],
        "components": [
            {"category_id": c["category_id"], "amount": c["amount"], "description": c["description"]}
            for c in tx["components"]
        ],
        **override,
    }
    return await client.put(f"/transactions/{tx['id']}", json=body, headers=h)


async def test_full_resend_with_unchanged_components_keeps_splits_attached(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    groceries = await _groceries(client, h)
    tx, split = await create_expense_with_split(client, h, account, groceries["id"])
    resp = await _full_resend(client, h, tx)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["net_amount"] == "750.00"
    assert body["splits"][0]["component_id"] == split["component_id"]
    assert body["components"][0]["id"] == tx["components"][0]["id"]


async def test_full_resend_with_unchanged_components_on_settled_split(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    groceries = await _groceries(client, h)
    tx, split = await create_expense_with_split(client, h, account, groceries["id"])
    resp = await client.post(f"/splits/{split['id']}/settle", json={"account_id": account["id"]}, headers=h)
    assert resp.status_code == 200
    resp = await _full_resend(client, h, tx)
    assert resp.status_code == 200, resp.text
    assert resp.json()["net_amount"] == "750.00"
    assert resp.json()["splits"][0]["component_id"] == split["component_id"]
    assert (await splits_account(client, h))["balance"] == "0.00"


async def test_component_description_change_is_409_when_split_exists(client, user_auth):
    h = user_auth["headers"]
    account = await setup_account(client, h)
    groceries = await _groceries(client, h)
    tx, _ = await create_expense_with_split(client, h, account, groceries["id"])
    resp = await client.get(f"/transactions/{tx['id']}", headers=h)
    tx = resp.json()
    comps = [
        {"category_id": c["category_id"], "amount": c["amount"], "description": "different"}
        for c in tx["components"]
    ]
    resp = await client.put(f"/transactions/{tx['id']}", json={"components": comps}, headers=h)
    assert resp.status_code == 409
