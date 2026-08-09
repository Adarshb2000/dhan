"""Tests for the accounts module — CRUD + compute-on-read balances.

Contract under test (see NEXT_TASK.md §A):
- POST /accounts rejects type="splits" (system-only).
- GET /accounts returns active accounts with a computed balance (no storage).
- GET /accounts?include_inactive=true also returns soft-deleted ones.
- GET /accounts/{id} returns account + balance + 20 most recent transactions.
- PUT /accounts/{id} partial update; type on the seeded Splits account is immutable.
- DELETE /accounts/{id} is a soft delete (is_active=False) only.
- Every query is scoped by user — other users' accounts are 404.
"""

import uuid
from decimal import Decimal
from datetime import datetime, timezone

from sqlalchemy import select

from app.accounts.service import get_balances
from app.models import Transaction

ACCOUNT_PAYLOAD = {
    "name": "HDFC Savings",
    "type": "bank",
    "currency": "INR",
    "last_four_digits": "1234",
    "bank_name": "HDFC",
    "opening_balance": "10000.00",
    "icon": "bank",
}


async def create_account(client, headers, **overrides):
    payload = {**ACCOUNT_PAYLOAD, **overrides}
    resp = await client.post("/accounts", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def get_splits_account_id(client, headers):
    resp = await client.get("/accounts", headers=headers)
    assert resp.status_code == 200, resp.text
    return next(a["id"] for a in resp.json() if a["type"] == "splits")


async def insert_transaction(session, user_id, *, source=None, destination=None, amount, status="confirmed"):
    """Insert a transaction row directly — keeps account tests independent of the API."""
    tx = Transaction(
        user_id=user_id,
        date=datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc),
        description="Direct insert",
        total_amount=Decimal(amount),
        type="expense" if source else "income",
        source_account_id=source,
        destination_account_id=destination,
        status=status,
    )
    session.add(tx)
    await session.commit()
    return tx.id


# --- Create -------------------------------------------------------------


async def test_create_account_returns_account_with_computed_balance(client, user_auth):
    data = await create_account(client, user_auth["headers"])

    assert data["name"] == "HDFC Savings"
    assert data["type"] == "bank"
    assert data["currency"] == "INR"
    assert data["last_four_digits"] == "1234"
    assert data["bank_name"] == "HDFC"
    assert data["is_active"] is True
    assert data["opening_balance"] == "10000.00"
    # Balance is computed on read — a fresh account shows its opening balance.
    assert data["balance"] == "10000.00"


async def test_create_account_rejects_splits_type(client, user_auth):
    resp = await client.post(
        "/accounts", json={**ACCOUNT_PAYLOAD, "type": "splits"}, headers=user_auth["headers"]
    )
    assert resp.status_code == 422


# --- List ---------------------------------------------------------------


async def test_list_accounts_includes_seeded_splits_and_balances(client, user_auth):
    await create_account(client, user_auth["headers"], name="HDFC Savings")
    await create_account(
        client,
        user_auth["headers"],
        name="ICICI Credit",
        type="credit_card",
        opening_balance="0.00",
    )

    resp = await client.get("/accounts", headers=user_auth["headers"])
    assert resp.status_code == 200
    accounts = resp.json()
    by_name = {a["name"]: a for a in accounts}

    # Seeded Splits account is present with a zero balance.
    splits = by_name["Splits"]
    assert splits["type"] == "splits"
    assert splits["balance"] == "0.00"
    assert by_name["HDFC Savings"]["balance"] == "10000.00"
    assert by_name["ICICI Credit"]["balance"] == "0.00"


async def test_list_accounts_excludes_inactive_by_default(client, user_auth):
    account = await create_account(client, user_auth["headers"], name="Old Wallet")
    await client.delete(f"/accounts/{account['id']}", headers=user_auth["headers"])

    resp = await client.get("/accounts", headers=user_auth["headers"])
    assert [a["name"] for a in resp.json()] == ["Splits"]

    resp = await client.get("/accounts?include_inactive=true", headers=user_auth["headers"])
    names = [a["name"] for a in resp.json()]
    assert "Old Wallet" in names


# --- Balance computation -------------------------------------------------


async def test_balance_reflects_confirmed_outgoing_and_incoming(client, user_auth, session):
    account = await create_account(client, user_auth["headers"])  # opening 10000
    other = await create_account(
        client, user_auth["headers"], name="ICICI", type="credit_card", opening_balance="0.00"
    )
    user_id = uuid.UUID(user_auth["user"]["id"])

    # ₹450 confirmed expense out of the account, ₹200 confirmed income into it.
    await insert_transaction(session, user_id, source=uuid.UUID(account["id"]), amount="450.00")
    await insert_transaction(
        session, user_id, destination=uuid.UUID(account["id"]), amount="200.00"
    )

    resp = await client.get(f"/accounts/{account['id']}", headers=user_auth["headers"])
    assert resp.status_code == 200
    # 10000 - 450 + 200 = 9750 — computed on read, nothing written to accounts.
    assert resp.json()["balance"] == "9750.00"

    # The other account is untouched by those transactions.
    resp = await client.get(f"/accounts/{other['id']}", headers=user_auth["headers"])
    assert resp.json()["balance"] == "0.00"


async def test_balance_counts_transfer_on_both_legs(client, user_auth, session):
    from_account = await create_account(client, user_auth["headers"])  # 10000
    to_account = await create_account(
        client, user_auth["headers"], name="ICICI Credit", type="credit_card", opening_balance="0.00"
    )
    user_id = uuid.UUID(user_auth["user"]["id"])

    await insert_transaction(
        session,
        user_id,
        source=uuid.UUID(from_account["id"]),
        destination=uuid.UUID(to_account["id"]),
        amount="1000.00",
    )

    resp = await client.get("/accounts", headers=user_auth["headers"])
    by_name = {a["name"]: a for a in resp.json()}
    assert by_name["HDFC Savings"]["balance"] == "9000.00"
    assert by_name["ICICI Credit"]["balance"] == "1000.00"


async def test_balance_ignores_non_confirmed_transactions(client, user_auth, session):
    account = await create_account(client, user_auth["headers"])
    user_id = uuid.UUID(user_auth["user"]["id"])

    await insert_transaction(session, user_id, source=uuid.UUID(account["id"]), amount="450.00")
    await insert_transaction(
        session,
        user_id,
        source=uuid.UUID(account["id"]),
        amount="999.00",
        status="pending_review",
    )

    resp = await client.get(f"/accounts/{account['id']}", headers=user_auth["headers"])
    assert resp.json()["balance"] == "9550.00"


async def test_get_balances_returns_dict_for_many_accounts(client, user_auth, session):
    account = await create_account(client, user_auth["headers"])
    other = await create_account(
        client, user_auth["headers"], name="ICICI", type="credit_card", opening_balance="0.00"
    )
    user_id = uuid.UUID(user_auth["user"]["id"])
    await insert_transaction(
        session, user_id, source=uuid.UUID(account["id"]), amount="450.00"
    )

    balances = await get_balances(
        session, [uuid.UUID(account["id"]), uuid.UUID(other["id"])]
    )
    assert balances[uuid.UUID(account["id"])] == Decimal("9550.00")
    assert balances[uuid.UUID(other["id"])] == Decimal("0.00")


# --- Detail -------------------------------------------------------------


async def test_account_detail_includes_recent_transactions(client, user_auth, session):
    account = await create_account(client, user_auth["headers"])
    user_id = uuid.UUID(user_auth["user"]["id"])
    await insert_transaction(session, user_id, source=uuid.UUID(account["id"]), amount="450.00")

    resp = await client.get(f"/accounts/{account['id']}", headers=user_auth["headers"])
    assert resp.status_code == 200
    body = resp.json()
    assert body["balance"] == "9550.00"
    assert len(body["recent_transactions"]) == 1
    tx = body["recent_transactions"][0]
    assert tx["total_amount"] == "450.00"
    assert tx["source_account_id"] == account["id"]
    assert tx["destination_account_id"] is None


async def test_account_detail_recent_transactions_capped_at_20(client, user_auth, session):
    account = await create_account(client, user_auth["headers"])
    user_id = uuid.UUID(user_auth["user"]["id"])
    for i in range(25):
        await insert_transaction(session, user_id, source=uuid.UUID(account["id"]), amount="10.00")

    resp = await client.get(f"/accounts/{account['id']}", headers=user_auth["headers"])
    assert len(resp.json()["recent_transactions"]) == 20


# --- Update -------------------------------------------------------------


async def test_update_account_is_partial(client, user_auth):
    account = await create_account(client, user_auth["headers"])

    resp = await client.put(
        f"/accounts/{account['id']}",
        json={"bank_name": "HDFC Bank Ltd"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["bank_name"] == "HDFC Bank Ltd"
    assert body["name"] == "HDFC Savings"  # untouched
    assert body["balance"] == "10000.00"


async def test_update_splits_account_type_is_immutable(client, user_auth):
    splits_id = await get_splits_account_id(client, user_auth["headers"])

    resp = await client.put(
        f"/accounts/{splits_id}", json={"type": "bank"}, headers=user_auth["headers"]
    )
    assert resp.status_code == 400
    assert "immutable" in resp.json()["detail"].lower()


async def test_update_account_cannot_change_type_to_splits(client, user_auth):
    account = await create_account(client, user_auth["headers"])
    resp = await client.put(
        f"/accounts/{account['id']}", json={"type": "splits"}, headers=user_auth["headers"]
    )
    assert resp.status_code == 422


# --- Soft delete --------------------------------------------------------


async def test_delete_account_is_soft_delete(client, user_auth, session):
    account = await create_account(client, user_auth["headers"])

    resp = await client.delete(f"/accounts/{account['id']}", headers=user_auth["headers"])
    assert resp.status_code == 204

    # Row still exists in the DB with is_active=False.
    from app.models import Account

    result = await session.execute(select(Account).where(Account.id == uuid.UUID(account["id"])))
    row = result.scalar_one()
    assert row.is_active is False


async def test_delete_splits_account_is_refused(client, user_auth):
    splits_id = await get_splits_account_id(client, user_auth["headers"])
    resp = await client.delete(f"/accounts/{splits_id}", headers=user_auth["headers"])
    assert resp.status_code == 400
    assert "splits" in resp.json()["detail"].lower()


async def test_deleted_account_disappears_from_list_but_detail_returns_it(client, user_auth):
    account = await create_account(client, user_auth["headers"])
    await client.delete(f"/accounts/{account['id']}", headers=user_auth["headers"])

    resp = await client.get(f"/accounts/{account['id']}", headers=user_auth["headers"])
    assert resp.status_code == 200
    assert resp.json()["is_active"] is False


# --- User scoping -------------------------------------------------------


async def test_other_users_account_is_404(client, user_auth):
    # user_b registers and creates an account; user_a must not see it.
    email_b = f"other-{uuid.uuid4().hex[:10]}@example.com"
    resp_b = await client.post(
        "/auth/register",
        json={"email": email_b, "password": "password123", "name": "Other"},
    )
    headers_b = {"Authorization": f"Bearer {resp_b.json()['access_token']}"}
    account_b = await create_account(client, headers_b)

    headers_a = user_auth["headers"]
    account_id = account_b["id"]
    assert (await client.get(f"/accounts/{account_id}", headers=headers_a)).status_code == 404
    assert (
        await client.put(
            f"/accounts/{account_id}", json={"name": "Hijack"}, headers=headers_a
        )
    ).status_code == 404
    assert (await client.delete(f"/accounts/{account_id}", headers=headers_a)).status_code == 404
    # And B's account does not appear in A's list.
    resp = await client.get("/accounts", headers=headers_a)
    assert account_id not in [a["id"] for a in resp.json()]


async def test_unauthenticated_requests_are_401(client):
    resp = await client.get("/accounts")
    assert resp.status_code == 401
