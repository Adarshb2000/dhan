"""Profile / settings tests (Phase 8 R3)."""

from datetime import date, timedelta

from sqlalchemy import select

from app.models import Account


async def _splits_account(session, user_id):
    return (
        await session.execute(select(Account).where(Account.user_id == user_id, Account.type == "splits"))
    ).scalar_one()


async def test_patch_profile_name_and_dob(client, user_auth):
    h = user_auth["headers"]
    resp = await client.patch("/auth/me", json={"name": "  New Name ", "date_of_birth": "1990-05-17"}, headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "New Name" and resp.json()["date_of_birth"] == "1990-05-17"
    me = (await client.get("/auth/me", headers=h)).json()
    assert me["name"] == "New Name"
    # untouched fields stay; DOB can be cleared
    resp = await client.patch("/auth/me", json={"date_of_birth": None}, headers=h)
    assert resp.json()["date_of_birth"] is None and resp.json()["name"] == "New Name"


async def test_dob_validation(client, user_auth):
    h = user_auth["headers"]
    future = (date.today() + timedelta(days=1)).isoformat()
    for bad in [future, date.today().isoformat(), "1800-01-01", "2020-02-30", "not-a-date"]:
        resp = await client.patch("/auth/me", json={"date_of_birth": bad}, headers=h)
        assert resp.status_code == 422, bad
    assert (await client.patch("/auth/me", json={"name": ""}, headers=h)).status_code == 422
    assert (await client.patch("/auth/me", json={"name": None}, headers=h)).status_code == 422


async def test_currency_change_without_transactions_moves_splits_account(client, user_auth, session):
    h = user_auth["headers"]
    resp = await client.patch("/auth/me", json={"default_currency": "usd"}, headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["default_currency"] == "USD"
    import uuid

    splits = await _splits_account(session, uuid.UUID(user_auth["user"]["id"]))
    await session.refresh(splits)
    assert splits.currency == "USD"
    accts = (await client.get("/accounts", headers=h)).json()
    assert [a["currency"] for a in accts if a["type"] == "splits"] == ["USD"]


async def test_currency_change_blocked_with_transactions(client, user_auth, session):
    h = user_auth["headers"]
    acct = (
        await client.post(
            "/accounts",
            json={"name": "A", "type": "bank", "currency": "INR", "opening_balance": "100.00"},
            headers=h,
        )
    ).json()
    cats = (await client.get("/categories", headers=h)).json()
    c = next(x for x in cats if x["path"] == "expenses/essentials/groceries")
    resp = await client.post(
        "/transactions",
        json={"date": "2026-01-01T00:00:00Z", "description": "x", "total_amount": "10.00",
              "currency": "INR", "type": "expense", "source_account_id": acct["id"],
              "components": [{"category_id": c["id"], "amount": "10.00"}]},
        headers=h,
    )
    assert resp.status_code == 201
    resp = await client.patch("/auth/me", json={"default_currency": "USD", "name": "Changed"}, headers=h)
    assert resp.status_code == 422
    me = (await client.get("/auth/me", headers=h)).json()
    assert me["default_currency"] == "INR" and me["name"] == "Test User"  # nothing applied
    # same currency is a no-op, allowed
    assert (await client.patch("/auth/me", json={"default_currency": "INR"}, headers=h)).status_code == 200
    assert (await client.patch("/auth/me", json={"default_currency": "US1"}, headers=h)).status_code == 422


async def test_change_password(client, user_auth):
    h = user_auth["headers"]
    email = user_auth["user"]["email"]
    resp = await client.post("/auth/change-password", json={"current_password": "wrongwrong", "new_password": "newpassword1"}, headers=h)
    assert resp.status_code == 400
    resp = await client.post("/auth/change-password", json={"current_password": "password123", "new_password": "short"}, headers=h)
    assert resp.status_code == 422
    resp = await client.post("/auth/change-password", json={"current_password": "password123", "new_password": "newpassword1"}, headers=h)
    assert resp.status_code == 200  # the alias returns a fresh token, like /auth/change-credentials
    assert (await client.post("/auth/login", json={"username": email, "password": "password123"})).status_code == 401
    assert (await client.post("/auth/login", json={"username": email, "password": "newpassword1"})).status_code == 200


async def test_settings_endpoints_isolated_and_authenticated(client, user_auth):
    assert (await client.patch("/auth/me", json={"name": "x"})).status_code == 401
    assert (await client.post("/auth/change-password", json={"current_password": "a", "new_password": "b" * 8})).status_code == 401
    other = await client.post(
        "/auth/register", json={"email": "other-s@example.com", "password": "password123", "name": "Other"}
    )
    oh = {"Authorization": f"Bearer {other.json()['access_token']}"}
    await client.patch("/auth/me", json={"name": "Renamed", "default_currency": "EUR"}, headers=oh)
    me = (await client.get("/auth/me", headers=user_auth["headers"])).json()
    assert me["name"] == "Test User" and me["default_currency"] == "INR"


async def test_currency_change_locks_user_row(client, user_auth, test_engine):
    from sqlalchemy import event

    statements = []

    def capture(conn, cursor, statement, *a):
        statements.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", capture)
    try:
        resp = await client.patch("/auth/me", json={"default_currency": "EUR"}, headers=user_auth["headers"])
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", capture)
    assert resp.status_code == 200
    lock = next(i for i, s in enumerate(statements) if "FOR UPDATE" in s and "FROM users" in s)
    check = next(i for i, s in enumerate(statements) if "FROM transactions" in s)
    assert lock < check
