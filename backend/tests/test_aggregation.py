"""Net-of-split aggregation tests (NEXT_TASK.md §10, §28).

The invariant: every "how much was spent" figure reads component_net_amounts.
A ₹1000 grocery expense with a ₹250 owed_to_me split must aggregate to ₹750
at the leaf AND at every ancestor — while the transaction detail still shows
the ₹1000 gross amount.
"""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select

from app.models import Split, Transaction, TransactionComponent

BASE_TXN = {
    "date": "2026-08-10T10:00:00Z",
    "description": "Groceries at BigBasket",
    "total_amount": "1000.00",
    "currency": "INR",
    "type": "expense",
    "notes": None,
}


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


async def create_grocery_expense(client, headers, source_account_id, *, total="1000.00", date="2026-08-10T10:00:00Z"):
    cats = await get_categories(client, headers)
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    payload = {
        **BASE_TXN,
        "date": date,
        "total_amount": total,
        "source_account_id": source_account_id,
        "components": [{"category_id": groceries["id"], "amount": total, "description": "Groceries"}],
    }
    resp = await client.post("/transactions", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def insert_raw_expense(
    session,
    user_id,
    account_id,
    category_id,
    *,
    amount,
    date,
    status="confirmed",
    description="Raw expense",
):
    """Insert a transaction + component straight into the DB (bypasses the API,
    e.g. to create non-confirmed rows the API never produces)."""
    tx = Transaction(
        user_id=user_id,
        date=date,
        description=description,
        total_amount=Decimal(amount),
        currency="INR",
        type="expense",
        source_account_id=account_id,
        status=status,
        ai_source="manual",
    )
    session.add(tx)
    await session.flush()
    session.add(
        TransactionComponent(transaction_id=tx.id, category_id=category_id, amount=Decimal(amount))
    )
    await session.commit()
    return tx


async def aggregated(client, headers, **params):
    # The API query param is "from"; the helper keyword is from_ (reserved).
    query = {("from" if key == "from_" else key): value for key, value in params.items()}
    resp = await client.get("/categories/tree/aggregated", params=query, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_split_expense_aggregates_net_at_leaf_and_ancestors(client, user_auth, session):
    account = await setup_account(client, user_auth["headers"])
    created = await create_grocery_expense(client, user_auth["headers"], account["id"])
    component_id = created["components"][0]["id"]

    # The splits API is Phase 4 — insert the owed_to_me split directly.
    session.add(
        Split(
            transaction_id=uuid.UUID(created["id"]),
            component_id=uuid.UUID(component_id),
            person_name="Friend",
            amount=Decimal("250.00"),
            type="owed_to_me",
            is_settled=False,
        )
    )
    await session.commit()

    tree = await aggregated(client, user_auth["headers"], from_="2026-08-01", to="2026-08-31")
    for path in ("expenses/essentials/groceries", "expenses/essentials", "expenses"):
        node = find_node(tree, path)
        assert node is not None, f"missing {path}"
        assert node["spent"] == "750.00", f"{path} spent {node['spent']}"

    # The transaction itself still shows the gross amount.
    resp = await client.get(f"/transactions/{created['id']}", headers=user_auth["headers"])
    assert resp.json()["total_amount"] == "1000.00"


async def test_aggregation_date_range_is_inclusive_on_both_ends(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    # Exactly on the range boundaries + one day outside each side.
    await create_grocery_expense(client, user_auth["headers"], account["id"],
                                 total="100.00", date="2026-07-31T18:30:00Z")  # 00:00 IST on 1 Aug
    await create_grocery_expense(client, user_auth["headers"], account["id"],
                                 total="200.00", date="2026-08-31T18:29:59Z")  # 23:59:59 IST on 31 Aug
    await create_grocery_expense(client, user_auth["headers"], account["id"],
                                 total="400.00", date="2026-08-31T18:30:00Z")  # 00:00 IST on 1 Sep
    await create_grocery_expense(client, user_auth["headers"], account["id"],
                                 total="800.00", date="2026-07-31T18:29:59Z")  # 23:59:59 IST on 31 Jul

    tree = await aggregated(client, user_auth["headers"], from_="2026-08-01", to="2026-08-31")
    root = find_node(tree, "expenses")
    assert root["spent"] == "300.00"

    # Omitted bounds are unbounded on that side.
    tree = await aggregated(client, user_auth["headers"], from_="2026-08-01")
    assert find_node(tree, "expenses")["spent"] == "700.00"
    # No lower bound: Jul 31's ₹800 counts; Sep 1's ₹400 is still excluded.
    tree = await aggregated(client, user_auth["headers"], to="2026-08-31")
    assert find_node(tree, "expenses")["spent"] == "1100.00"
    tree = await aggregated(client, user_auth["headers"])
    assert find_node(tree, "expenses")["spent"] == "1500.00"


async def test_aggregation_excludes_non_confirmed_transactions(client, user_auth, session):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    user_id = uuid.UUID(user_auth["user"]["id"])

    await create_grocery_expense(client, user_auth["headers"], account["id"], total="1000.00")
    await insert_raw_expense(
        session, user_id, uuid.UUID(account["id"]), uuid.UUID(groceries["id"]),
        amount="500.00", date=datetime(2026, 8, 15, tzinfo=timezone.utc), status="pending_review",
        description="Pending review",
    )
    await insert_raw_expense(
        session, user_id, uuid.UUID(account["id"]), uuid.UUID(groceries["id"]),
        amount="500.00", date=datetime(2026, 8, 15, tzinfo=timezone.utc), status="discarded",
        description="Discarded",
    )

    tree = await aggregated(client, user_auth["headers"], from_="2026-08-01", to="2026-08-31")
    groceries_node = find_node(tree, "expenses/essentials/groceries")
    assert groceries_node["spent"] == "1000.00"


async def test_aggregation_is_scoped_per_user(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    await create_grocery_expense(client, user_auth["headers"], account["id"])

    headers_b = await register_second_user(client)
    tree_b = await aggregated(client, headers_b, from_="2026-08-01", to="2026-08-31")
    assert find_node(tree_b, "expenses")["spent"] == "0.00"
