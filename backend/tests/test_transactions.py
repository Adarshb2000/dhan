"""Tests for the transactions module — CRUD, validation, filters, pagination.

Contract under test (see NEXT_TASK.md §B, §C):
- POST creates transaction + components in one DB transaction.
- Account-leg semantics: expense → source only; income → destination only;
  transfer → both, and they must differ; casino_bet is rejected.
- expense/income: >= 1 component, sum(amounts) == total_amount (2dp, exact).
- transfer: no components.
- Categories must exist, belong to the caller, and be leaves.
- Accounts must belong to the caller and be active. Tags must belong to the caller.
- GET /transactions: envelope {items, page, per_page, total, total_pages}, all filters.
- PUT replaces components/tags when supplied; same validation as create.
- DELETE is a hard delete; components + tag links cascade.
"""

import uuid
from decimal import Decimal

from sqlalchemy import select

from app.models import TransactionComponent, TransactionTag

BASE_TXN = {
    "date": "2026-08-01T10:00:00Z",
    "description": "Groceries at BigBasket",
    "total_amount": "450.00",
    "currency": "INR",
    "type": "expense",
    "notes": "Paid via UPI",
}


async def register_second_user(client):
    resp = await client.post(
        "/auth/register",
        json={"email": f"other-{uuid.uuid4().hex[:10]}@example.com", "password": "password123", "name": "Other"},
    )
    assert resp.status_code == 201
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def get_categories(client, headers):
    resp = await client.get("/categories", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def get_tags(client, headers):
    resp = await client.get("/tags", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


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


async def setup_leaf_category_ids(client, headers, count=3):
    cats = await get_categories(client, headers)
    # /categories is path-ordered, so the head starts with education leaves;
    # tests assume the essentials ones (groceries first).
    leaves = [
        c for c in cats if c["is_leaf"] and c["path"].startswith("expenses/essentials/")
        and not c["path"].endswith(("/fuel", "/household-help", "/mobile-and-internet", "/society-maintenance"))  # Phase 20 additions
    ]
    return [c["id"] for c in leaves[:count]]


async def income_leaf_id(client, headers, path="income/salary"):
    return next(c["id"] for c in await get_categories(client, headers) if c["path"] == path)


async def create_expense(client, headers, *, source_account_id, total="450.00", components=None, **overrides):
    if components is None:
        leaf_ids = await setup_leaf_category_ids(client, headers, count=3)
        # Split the total 4:3:2; the last component absorbs rounding so the
        # sum is exact for any total (450 -> 200/150/100).
        total_dec = Decimal(total)
        amounts = [
            (total_dec * 4 / 9).quantize(Decimal("0.01")),
            (total_dec * 3 / 9).quantize(Decimal("0.01")),
        ]
        amounts.append(total_dec - amounts[0] - amounts[1])
        components = [
            {"category_id": leaf_ids[0], "amount": str(amounts[0]), "description": "Veggies"},
            {"category_id": leaf_ids[1], "amount": str(amounts[1]), "description": "Fruits"},
            {"category_id": leaf_ids[2], "amount": str(amounts[2]), "description": "Dairy"},
        ]
    payload = {
        **BASE_TXN,
        "total_amount": total,
        "source_account_id": source_account_id,
        "components": components,
        **overrides,
    }
    resp = await client.post("/transactions", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- Create -------------------------------------------------------------


async def test_create_expense_with_components(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    leaf_ids = await setup_leaf_category_ids(client, user_auth["headers"], count=3)
    tags = await get_tags(client, user_auth["headers"])

    payload = {
        **BASE_TXN,
        "source_account_id": account["id"],
        "components": [
            {"category_id": leaf_ids[0], "amount": "200.00", "description": "Veggies"},
            {"category_id": leaf_ids[1], "amount": "150.00", "description": "Fruits"},
            {"category_id": leaf_ids[2], "amount": "100.00", "description": "Dairy"},
        ],
        "tag_ids": [tags[0]["id"]],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 201, resp.text
    body = resp.json()

    assert body["description"] == "Groceries at BigBasket"
    assert body["total_amount"] == "450.00"
    assert body["type"] == "expense"
    assert body["source_account_id"] == account["id"]
    assert body["destination_account_id"] is None
    assert len(body["components"]) == 3
    assert sum(Decimal(c["amount"]) for c in body["components"]) == Decimal("450.00")
    assert body["tags"] == [tags[0]]

    # Components carry gross amount + category id/name/path.
    comp = body["components"][0]
    assert comp["description"] == "Veggies"
    assert comp["category_id"] == leaf_ids[0]
    assert comp["category_name"] == "Groceries"
    assert comp["category_path"] == "expenses/essentials/groceries"


async def test_create_expense_wrong_component_sum_rejected(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    leaf_ids = await setup_leaf_category_ids(client, user_auth["headers"], count=2)
    components = [
        {"category_id": leaf_ids[0], "amount": "200.00"},
        {"category_id": leaf_ids[1], "amount": "249.00"},  # sums to 449, not 450
    ]
    payload = {**BASE_TXN, "source_account_id": account["id"], "components": components}
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400
    assert "449" in resp.json()["detail"]


async def test_create_rejects_non_positive_total(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    leaf_id = (await setup_leaf_category_ids(client, user_auth["headers"], count=1))[0]
    payload = {
        **BASE_TXN,
        "total_amount": "0.00",
        "source_account_id": account["id"],
        "components": [{"category_id": leaf_id, "amount": "0.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 422


async def test_create_expense_requires_source_account(client, user_auth):
    leaf_id = (await setup_leaf_category_ids(client, user_auth["headers"], count=1))[0]
    payload = {
        **BASE_TXN,
        "components": [{"category_id": leaf_id, "amount": "450.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400
    assert "source" in resp.json()["detail"].lower()


async def test_create_expense_rejects_destination_account(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    leaf_id = (await setup_leaf_category_ids(client, user_auth["headers"], count=1))[0]
    payload = {
        **BASE_TXN,
        "source_account_id": account["id"],
        "destination_account_id": account["id"],
        "components": [{"category_id": leaf_id, "amount": "450.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400


async def test_create_income_requires_destination(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    leaf_id = (await setup_leaf_category_ids(client, user_auth["headers"], count=1))[0]
    payload = {
        **BASE_TXN,
        "type": "income",
        "total_amount": "5000.00",
        "source_account_id": account["id"],
        "components": [{"category_id": leaf_id, "amount": "5000.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400


async def test_create_transfer_requires_both_accounts_that_differ(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    base = {**BASE_TXN, "type": "transfer", "components": []}

    # Missing destination.
    resp = await client.post(
        "/transactions",
        json={**base, "source_account_id": account["id"]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 400

    # Same account on both legs.
    resp = await client.post(
        "/transactions",
        json={**base, "source_account_id": account["id"], "destination_account_id": account["id"]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 400
    assert "differ" in resp.json()["detail"].lower()


async def test_create_transfer_with_components_rejected(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    other = await setup_account(client, user_auth["headers"], name="ICICI", type="credit_card")
    leaf_id = (await setup_leaf_category_ids(client, user_auth["headers"], count=1))[0]
    payload = {
        **BASE_TXN,
        "type": "transfer",
        "source_account_id": account["id"],
        "destination_account_id": other["id"],
        "components": [{"category_id": leaf_id, "amount": "1000.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400


async def test_create_transfer_succeeds_without_components(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    other = await setup_account(client, user_auth["headers"], name="ICICI", type="credit_card")
    payload = {
        **BASE_TXN,
        "description": "Transfer to card",
        "type": "transfer",
        "total_amount": "1000.00",
        "source_account_id": account["id"],
        "destination_account_id": other["id"],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["components"] == []
    assert body["source_account_id"] == account["id"]
    assert body["destination_account_id"] == other["id"]


async def test_create_rejects_casino_bet(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    payload = {**BASE_TXN, "type": "casino_bet", "source_account_id": account["id"]}
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 422


async def test_create_expense_requires_at_least_one_component(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    payload = {**BASE_TXN, "source_account_id": account["id"], "components": []}
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400


async def test_create_rejects_non_leaf_category(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    root = next(c for c in cats if c["path"] == "expenses")  # level 0, not a leaf
    payload = {
        **BASE_TXN,
        "source_account_id": account["id"],
        "components": [{"category_id": root["id"], "amount": "450.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400
    assert "leaf" in resp.json()["detail"].lower()


async def test_create_rejects_other_users_category(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    headers_b = await register_second_user(client)
    leaf_b = (await setup_leaf_category_ids(client, headers_b, count=1))[0]

    payload = {
        **BASE_TXN,
        "source_account_id": account["id"],
        "components": [{"category_id": leaf_b, "amount": "450.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400
    assert "category" in resp.json()["detail"].lower()


async def test_create_rejects_other_users_account(client, user_auth):
    headers_b = await register_second_user(client)
    account_b = await setup_account(client, headers_b)
    leaf_id = (await setup_leaf_category_ids(client, user_auth["headers"], count=1))[0]
    payload = {
        **BASE_TXN,
        "source_account_id": account_b["id"],
        "components": [{"category_id": leaf_id, "amount": "450.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400
    assert "account" in resp.json()["detail"].lower()


async def test_create_rejects_inactive_account(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    await client.delete(f"/accounts/{account['id']}", headers=user_auth["headers"])
    leaf_id = (await setup_leaf_category_ids(client, user_auth["headers"], count=1))[0]
    payload = {
        **BASE_TXN,
        "source_account_id": account["id"],
        "components": [{"category_id": leaf_id, "amount": "450.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400
    assert "active" in resp.json()["detail"].lower()


async def test_create_rejects_other_users_tag(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    leaf_id = (await setup_leaf_category_ids(client, user_auth["headers"], count=1))[0]
    headers_b = await register_second_user(client)
    tag_b = (await get_tags(client, headers_b))[0]
    payload = {
        **BASE_TXN,
        "source_account_id": account["id"],
        "components": [{"category_id": leaf_id, "amount": "450.00"}],
        "tag_ids": [tag_b["id"]],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 400
    assert "tag" in resp.json()["detail"].lower()


async def test_create_transfer_balances_both_accounts(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    other = await setup_account(
        client, user_auth["headers"], name="ICICI", type="credit_card", opening_balance="0.00"
    )
    payload = {
        **BASE_TXN,
        "description": "Transfer",
        "type": "transfer",
        "total_amount": "1000.00",
        "source_account_id": account["id"],
        "destination_account_id": other["id"],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 201

    resp = await client.get("/accounts", headers=user_auth["headers"])
    by_name = {a["name"]: a for a in resp.json()}
    assert by_name["HDFC Savings"]["balance"] == "9000.00"
    assert by_name["ICICI"]["balance"] == "1000.00"


# --- Detail -------------------------------------------------------------


async def test_get_transaction_detail_includes_components_and_tags(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    tags = await get_tags(client, user_auth["headers"])
    created = await create_expense(
        client, user_auth["headers"], source_account_id=account["id"], tag_ids=[tags[0]["id"]]
    )

    resp = await client.get(f"/transactions/{created['id']}", headers=user_auth["headers"])
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_amount"] == "450.00"
    assert len(body["components"]) == 3
    assert "category_id" in body["components"][0]
    assert "category_name" in body["components"][0]
    assert "category_path" in body["components"][0]
    assert len(body["tags"]) == 1
    assert body["tags"][0]["name"] == "vacation"


# --- List, filters, pagination ------------------------------------------


async def test_list_transactions_paginated(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    for i in range(5):
        await create_expense(
            client,
            user_auth["headers"],
            source_account_id=account["id"],
            date=f"2026-08-0{i + 1}T10:00:00Z",
            description=f"Txn {i}",
        )

    resp = await client.get(
        "/transactions?page=1&per_page=2&sort_by=date&sort_dir=desc",
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["page"] == 1
    assert body["per_page"] == 2
    assert body["total"] == 5
    assert body["total_pages"] == 3
    assert len(body["items"]) == 2
    # Newest first.
    assert [t["description"] for t in body["items"]] == ["Txn 4", "Txn 3"]

    resp = await client.get("/transactions?page=3&per_page=2", headers=user_auth["headers"])
    assert len(resp.json()["items"]) == 1


async def test_list_rejects_invalid_pagination(client, user_auth):
    assert (
        await client.get("/transactions?page=0", headers=user_auth["headers"])
    ).status_code == 422
    assert (
        await client.get("/transactions?per_page=500", headers=user_auth["headers"])
    ).status_code == 422


async def test_filter_by_date_range(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    await create_expense(client, user_auth["headers"], source_account_id=account["id"],
                         date="2026-07-15T10:00:00Z", description="July txn")
    await create_expense(client, user_auth["headers"], source_account_id=account["id"],
                         date="2026-08-15T10:00:00Z", description="August txn")

    resp = await client.get(
        "/transactions?date_from=2026-08-01&date_to=2026-08-31", headers=user_auth["headers"]
    )
    assert [t["description"] for t in resp.json()["items"]] == ["August txn"]


async def test_filter_by_amount_range(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    await create_expense(client, user_auth["headers"], source_account_id=account["id"],
                         total="100.00", description="Cheap")
    await create_expense(client, user_auth["headers"], source_account_id=account["id"],
                         total="500.00", description="Pricey")

    resp = await client.get(
        "/transactions?amount_min=200&amount_max=600", headers=user_auth["headers"]
    )
    assert [t["description"] for t in resp.json()["items"]] == ["Pricey"]


async def test_filter_by_account_matches_either_leg(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    other = await setup_account(client, user_auth["headers"], name="ICICI", type="credit_card")
    await create_expense(client, user_auth["headers"], source_account_id=account["id"], description="From HDFC")
    await client.post(
        "/transactions",
        json={
            **BASE_TXN,
            "description": "Into ICICI",
            "type": "income",
            "total_amount": "5000.00",
            "destination_account_id": other["id"],
            "components": [{"category_id": await income_leaf_id(client, user_auth["headers"]), "amount": "5000.00"}],
        },
        headers=user_auth["headers"],
    )

    resp = await client.get(f"/transactions?account_id={other['id']}", headers=user_auth["headers"])
    assert [t["description"] for t in resp.json()["items"]] == ["Into ICICI"]


async def test_filter_by_parent_category_includes_children(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    essentials = next(c for c in cats if c["path"] == "expenses/essentials")  # non-leaf
    await create_expense(client, user_auth["headers"], source_account_id=account["id"])

    resp = await client.get(
        f"/transactions?category_id={essentials['id']}", headers=user_auth["headers"]
    )
    assert [t["description"] for t in resp.json()["items"]] == ["Groceries at BigBasket"]


async def test_filter_by_leaf_category(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    leaf_ids = await setup_leaf_category_ids(client, user_auth["headers"], count=3)
    # A transaction whose components avoid the filtered leaf.
    await client.post(
        "/transactions",
        json={
            **BASE_TXN,
            "description": "Mixed",
            "source_account_id": account["id"],
            "components": [
                {"category_id": leaf_ids[1], "amount": "250.00"},
                {"category_id": leaf_ids[2], "amount": "200.00"},
            ],
        },
        headers=user_auth["headers"],
    )
    # A second transaction that uses the filtered leaf.
    await client.post(
        "/transactions",
        json={
            **BASE_TXN,
            "description": "Only groceries",
            "source_account_id": account["id"],
            "components": [{"category_id": leaf_ids[0], "amount": "450.00"}],
        },
        headers=user_auth["headers"],
    )

    resp = await client.get(
        f"/transactions?category_id={leaf_ids[0]}", headers=user_auth["headers"]
    )
    assert [t["description"] for t in resp.json()["items"]] == ["Only groceries"]


async def test_filter_by_type_and_status(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    other = await setup_account(client, user_auth["headers"], name="ICICI", type="credit_card")
    await create_expense(client, user_auth["headers"], source_account_id=account["id"], description="Expense")
    await client.post(
        "/transactions",
        json={**BASE_TXN, "description": "Transfer", "type": "transfer", "total_amount": "1000.00",
              "source_account_id": account["id"], "destination_account_id": other["id"]},
        headers=user_auth["headers"],
    )

    resp = await client.get("/transactions?type=transfer", headers=user_auth["headers"])
    assert [t["description"] for t in resp.json()["items"]] == ["Transfer"]
    resp = await client.get("/transactions?status=confirmed", headers=user_auth["headers"])
    assert resp.json()["total"] == 2
    resp = await client.get("/transactions?status=pending_review", headers=user_auth["headers"])
    assert resp.json()["total"] == 0


async def test_search_matches_description_and_notes(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    await create_expense(client, user_auth["headers"], source_account_id=account["id"], description="Lunch at Cafe")
    await create_expense(client, user_auth["headers"], source_account_id=account["id"], description="Books", notes=None)

    # Case-insensitive match on description.
    resp = await client.get("/transactions?search=cafe", headers=user_auth["headers"])
    assert [t["description"] for t in resp.json()["items"]] == ["Lunch at Cafe"]
    # Match on notes.
    resp = await client.get("/transactions?search=upi", headers=user_auth["headers"])
    assert [t["description"] for t in resp.json()["items"]] == ["Lunch at Cafe"]


async def test_filter_by_tag_ids_any_match(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    tags = await get_tags(client, user_auth["headers"])
    await create_expense(client, user_auth["headers"], source_account_id=account["id"],
                         description="Vacation txn", tag_ids=[tags[0]["id"]])
    await create_expense(client, user_auth["headers"], source_account_id=account["id"],
                         description="Work txn", tag_ids=[tags[1]["id"]])
    await create_expense(client, user_auth["headers"], source_account_id=account["id"],
                         description="Untagged txn", tag_ids=[])

    resp = await client.get(
        f"/transactions?tag_ids={tags[0]['id']}", headers=user_auth["headers"]
    )
    assert [t["description"] for t in resp.json()["items"]] == ["Vacation txn"]

    resp = await client.get(
        f"/transactions?tag_ids={tags[0]['id']}%2C{tags[1]['id']}", headers=user_auth["headers"]
    )
    assert {t["description"] for t in resp.json()["items"]} == {"Vacation txn", "Work txn"}


async def test_sort_by_amount_asc(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    await create_expense(client, user_auth["headers"], source_account_id=account["id"], total="500.00", description="Big")
    await create_expense(client, user_auth["headers"], source_account_id=account["id"], total="100.00", description="Small")

    resp = await client.get(
        "/transactions?sort_by=amount&sort_dir=asc", headers=user_auth["headers"]
    )
    assert [t["description"] for t in resp.json()["items"]] == ["Small", "Big"]


async def test_list_items_carry_category_and_account_names(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    created = await create_expense(client, user_auth["headers"], source_account_id=account["id"])

    resp = await client.get("/transactions", headers=user_auth["headers"])
    item = next(t for t in resp.json()["items"] if t["id"] == created["id"])
    assert item["category_name"] == "Groceries"
    assert item["source_account_name"] == "HDFC Savings"
    assert item["destination_account_name"] is None


# --- Update -------------------------------------------------------------


async def test_update_replaces_components_when_supplied(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    created = await create_expense(client, user_auth["headers"], source_account_id=account["id"])
    assert len(created["components"]) == 3

    leaf_id = (await setup_leaf_category_ids(client, user_auth["headers"], count=1))[0]
    resp = await client.put(
        f"/transactions/{created['id']}",
        json={
            "total_amount": "500.00",
            "components": [{"category_id": leaf_id, "amount": "500.00", "description": "Whole"}],
        },
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_amount"] == "500.00"
    assert len(body["components"]) == 1
    assert body["components"][0]["description"] == "Whole"


async def test_update_rejects_components_sum_mismatch(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    created = await create_expense(client, user_auth["headers"], source_account_id=account["id"])
    leaf_id = (await setup_leaf_category_ids(client, user_auth["headers"], count=1))[0]

    resp = await client.put(
        f"/transactions/{created['id']}",
        json={"components": [{"category_id": leaf_id, "amount": "100.00"}]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 400


async def test_update_without_components_keeps_them(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    created = await create_expense(client, user_auth["headers"], source_account_id=account["id"])

    resp = await client.put(
        f"/transactions/{created['id']}",
        json={"description": "Renamed"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["description"] == "Renamed"
    assert len(body["components"]) == 3


async def test_update_replaces_tags_when_supplied(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    tags = await get_tags(client, user_auth["headers"])
    created = await create_expense(client, user_auth["headers"], source_account_id=account["id"],
                                   tag_ids=[tags[0]["id"]])

    resp = await client.put(
        f"/transactions/{created['id']}",
        json={"tag_ids": [tags[1]["id"]]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200
    assert [t["id"] for t in resp.json()["tags"]] == [tags[1]["id"]]


# --- Delete -------------------------------------------------------------


async def test_delete_transaction_is_hard_delete(client, user_auth, session):
    account = await setup_account(client, user_auth["headers"])
    created = await create_expense(client, user_auth["headers"], source_account_id=account["id"])

    resp = await client.delete(f"/transactions/{created['id']}", headers=user_auth["headers"])
    assert resp.status_code == 204

    assert (
        await client.get(f"/transactions/{created['id']}", headers=user_auth["headers"])
    ).status_code == 404

    # Components and tag links are gone too (cascade).
    result = await session.execute(
        select(TransactionComponent).where(
            TransactionComponent.transaction_id == uuid.UUID(created["id"])
        )
    )
    assert result.scalar_one_or_none() is None
    result = await session.execute(
        select(TransactionTag).where(TransactionTag.transaction_id == uuid.UUID(created["id"]))
    )
    assert result.scalar_one_or_none() is None


# --- User scoping -------------------------------------------------------


async def test_other_users_transaction_is_404(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    created = await create_expense(client, user_auth["headers"], source_account_id=account["id"])

    headers_b = await register_second_user(client)
    assert (
        await client.get(f"/transactions/{created['id']}", headers=headers_b)
    ).status_code == 404
    assert (
        await client.put(f"/transactions/{created['id']}", json={"description": "Hijack"}, headers=headers_b)
    ).status_code == 404
    assert (
        await client.delete(f"/transactions/{created['id']}", headers=headers_b)
    ).status_code == 404

    resp = await client.get("/transactions", headers=headers_b)
    assert resp.json()["total"] == 0


async def test_unauthenticated_transactions_are_401(client):
    assert (await client.get("/transactions")).status_code == 401
    assert (await client.post("/transactions", json={})).status_code == 401


# ---- §27: currency validation + exchange_rate resolution ----


async def test_expense_currency_mismatch_against_account_is_422(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    leaf_ids = await setup_leaf_category_ids(client, user_auth["headers"], count=1)
    payload = {
        **BASE_TXN,
        "currency": "USD",
        "source_account_id": account["id"],
        "components": [{"category_id": leaf_ids[0], "amount": "450.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 422
    assert "USD" in resp.json()["detail"]
    assert "INR" in resp.json()["detail"]


async def test_income_currency_mismatch_against_account_is_422(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    payload = {
        **BASE_TXN,
        "currency": "USD",
        "type": "income",
        "destination_account_id": account["id"],
        "components": [{"category_id": await income_leaf_id(client, user_auth["headers"]), "amount": "450.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 422
    assert "USD" in resp.json()["detail"]


async def test_cross_currency_transfer_is_422(monkeypatch, client, user_auth):
    async def fake_rates(_base=None):
        return {"INR": Decimal("83.50")}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", fake_rates)
    inr_account = await setup_account(client, user_auth["headers"])
    usd_account = await setup_account(
        client, user_auth["headers"], name="Chase USD", currency="USD"
    )
    payload = {
        "date": "2026-08-01T10:00:00Z",
        "description": "USD transfer",
        "total_amount": "100.00",
        "currency": "INR",
        "type": "transfer",
        "source_account_id": inr_account["id"],
        "destination_account_id": usd_account["id"],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 422
    assert "INR" in resp.json()["detail"]
    assert "USD" in resp.json()["detail"]


async def test_transfer_currency_mismatch_is_422(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    other = await setup_account(client, user_auth["headers"], name="Other INR")
    payload = {
        "date": "2026-08-01T10:00:00Z",
        "description": "Wrong currency on same-currency transfer",
        "total_amount": "100.00",
        "currency": "USD",
        "type": "transfer",
        "source_account_id": account["id"],
        "destination_account_id": other["id"],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 422
    assert "USD" in resp.json()["detail"]
    assert "INR" in resp.json()["detail"]


async def test_expense_same_currency_rate_is_one(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    tx = await create_expense(client, user_auth["headers"], source_account_id=account["id"])
    assert Decimal(tx["exchange_rate"]) == Decimal("1")
    assert Decimal(tx["amount_in_default"]) == Decimal("450.00")


async def test_expense_foreign_currency_resolves_rate(monkeypatch, client, user_auth):
    async def fake_rates(_base=None):
        return {"INR": Decimal("83.50")}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", fake_rates)

    usd_account = await setup_account(
        client, user_auth["headers"], name="Chase USD", currency="USD"
    )
    leaf_ids = await setup_leaf_category_ids(client, user_auth["headers"], count=1)
    payload = {
        **BASE_TXN,
        "currency": "USD",
        "total_amount": "100.00",
        "source_account_id": usd_account["id"],
        "components": [{"category_id": leaf_ids[0], "amount": "100.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 201, resp.text
    tx = resp.json()
    assert Decimal(tx["exchange_rate"]) == Decimal("83.5")
    assert Decimal(tx["amount_in_default"]) == Decimal("8350.00")


async def test_explicit_exchange_rate_is_honoured(monkeypatch, client, user_auth):
    async def real_fake_rates(_base=None):
        return {"INR": Decimal("83.50")}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", real_fake_rates)

    usd_account = await setup_account(
        client, user_auth["headers"], name="Chase USD", currency="USD"
    )

    async def no_fetch(_base=None):
        raise AssertionError("should not be called when rate is explicit")

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", no_fetch)

    leaf_ids = await setup_leaf_category_ids(client, user_auth["headers"], count=1)
    payload = {
        **BASE_TXN,
        "currency": "USD",
        "total_amount": "100.00",
        "exchange_rate": "82.00",
        "source_account_id": usd_account["id"],
        "components": [{"category_id": leaf_ids[0], "amount": "100.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 201, resp.text
    tx = resp.json()
    assert Decimal(tx["exchange_rate"]) == Decimal("82")
    assert Decimal(tx["amount_in_default"]) == Decimal("8200.00")


async def test_rate_unavailable_returns_422_not_1(monkeypatch, client, user_auth):
    # API down from the start: account reads (which now cache rates they
    # fetch) cache nothing, so the transaction has no rate at all.
    async def boom(_base=None):
        from app.currency.service import RateFetchError
        raise RateFetchError("API down")

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", boom)

    usd_account = await setup_account(
        client, user_auth["headers"], name="Chase USD", currency="USD"
    )

    leaf_ids = await setup_leaf_category_ids(client, user_auth["headers"], count=1)
    payload = {
        **BASE_TXN,
        "currency": "USD",
        "total_amount": "100.00",
        "source_account_id": usd_account["id"],
        "components": [{"category_id": leaf_ids[0], "amount": "100.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 422
    assert "exchange_rate" in resp.json()["detail"]


async def test_rate_not_re_resolved_when_currency_unchanged(monkeypatch, client, user_auth):
    call_count = 0

    async def fake_rates(_base=None):
        nonlocal call_count
        call_count += 1
        return {"INR": Decimal("83.50")}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", fake_rates)

    usd_account = await setup_account(
        client, user_auth["headers"], name="Chase USD", currency="USD"
    )
    leaf_ids = await setup_leaf_category_ids(client, user_auth["headers"], count=1)
    payload = {
        **BASE_TXN,
        "currency": "USD",
        "total_amount": "100.00",
        "source_account_id": usd_account["id"],
        "components": [{"category_id": leaf_ids[0], "amount": "100.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 201, resp.text
    tx_id = resp.json()["id"]
    assert Decimal(resp.json()["exchange_rate"]) == Decimal("83.5")
    rate_fetches_after_create = call_count

    update_payload = {"description": "Updated desc — same currency"}
    resp = await client.put(
        f"/transactions/{tx_id}", json=update_payload, headers=user_auth["headers"]
    )
    assert resp.status_code == 200, resp.text
    assert Decimal(resp.json()["exchange_rate"]) == Decimal("83.5")
    assert call_count == rate_fetches_after_create, "rate should NOT be re-resolved when currency is unchanged"


async def test_rate_re_resolved_when_currency_changed(monkeypatch, client, user_auth):
    rates = {}

    async def fake_rates(base="INR"):
        return dict(rates.get(base, {}))

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", fake_rates)

    rates["USD"] = {"INR": Decimal("83.50")}
    usd_account = await setup_account(
        client, user_auth["headers"], name="Chase USD", currency="USD"
    )
    leaf_ids = await setup_leaf_category_ids(client, user_auth["headers"], count=1)

    payload = {
        **BASE_TXN,
        "currency": "USD",
        "total_amount": "100.00",
        "source_account_id": usd_account["id"],
        "components": [{"category_id": leaf_ids[0], "amount": "100.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 201, resp.text
    tx_id = resp.json()["id"]
    assert Decimal(resp.json()["exchange_rate"]) == Decimal("83.5")

    rates["EUR"] = {"INR": Decimal("90.25")}
    eur_account = await setup_account(
        client, user_auth["headers"], name="Wise EUR", currency="EUR"
    )
    update_payload = {
        "currency": "EUR",
        "source_account_id": eur_account["id"],
        "components": [{"category_id": leaf_ids[0], "amount": "100.00"}],
    }
    resp = await client.put(
        f"/transactions/{tx_id}", json=update_payload, headers=user_auth["headers"]
    )
    assert resp.status_code == 200, resp.text
    assert Decimal(resp.json()["exchange_rate"]) == Decimal("90.25")


async def test_update_with_explicit_rate_is_honoured(monkeypatch, client, user_auth):
    async def real_fake_rates(_base=None):
        return {"INR": Decimal("83.50")}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", real_fake_rates)

    usd_account = await setup_account(
        client, user_auth["headers"], name="Chase USD", currency="USD"
    )
    leaf_ids = await setup_leaf_category_ids(client, user_auth["headers"], count=1)
    payload = {
        **BASE_TXN,
        "currency": "USD",
        "total_amount": "100.00",
        "source_account_id": usd_account["id"],
        "components": [{"category_id": leaf_ids[0], "amount": "100.00"}],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 201, resp.text
    tx_id = resp.json()["id"]

    update_resp = await client.put(
        f"/transactions/{tx_id}",
        json={"exchange_rate": "79.00"},
        headers=user_auth["headers"],
    )
    assert update_resp.status_code == 200, update_resp.text
    assert Decimal(update_resp.json()["exchange_rate"]) == Decimal("79")
    assert Decimal(update_resp.json()["amount_in_default"]) == Decimal("7900.00")


async def test_transfer_between_same_currency_accounts_succeeds(client, user_auth):
    acc_a = await setup_account(client, user_auth["headers"], name="A")
    acc_b = await setup_account(client, user_auth["headers"], name="B")
    payload = {
        "date": "2026-08-01T10:00:00Z",
        "description": "Same currency transfer",
        "total_amount": "500.00",
        "currency": "INR",
        "type": "transfer",
        "source_account_id": acc_a["id"],
        "destination_account_id": acc_b["id"],
    }
    resp = await client.post("/transactions", json=payload, headers=user_auth["headers"])
    assert resp.status_code == 201, resp.text
    assert Decimal(resp.json()["exchange_rate"]) == Decimal("1")
    assert Decimal(resp.json()["amount_in_default"]) == Decimal("500.00")
