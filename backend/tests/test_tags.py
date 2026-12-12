"""Tag CRUD + transaction tagging tests (NEXT_TASK.md §D15-D17, §30)."""

import uuid


async def register_second_user(client):
    email = f"other-{uuid.uuid4().hex[:10]}@example.com"
    resp = await client.post(
        "/auth/register",
        json={"email": email, "password": "password123", "name": "Other"},
    )
    assert resp.status_code == 201
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def setup_account(client, headers):
    resp = await client.post(
        "/accounts",
        json={"name": "HDFC", "type": "bank", "currency": "INR", "opening_balance": "10000.00"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def get_groceries_id(client, headers):
    cats = (await client.get("/categories", headers=headers)).json()
    return next(c["id"] for c in cats if c["path"] == "expenses/essentials/groceries")


async def create_expense(client, headers, account_id, category_id):
    resp = await client.post(
        "/transactions",
        json={
            "date": "2026-08-10T10:00:00Z",
            "description": "Groceries",
            "total_amount": "500.00",
            "currency": "INR",
            "type": "expense",
            "notes": None,
            "source_account_id": account_id,
            "components": [{"category_id": category_id, "amount": "500.00", "description": "Groceries"}],
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_create_rename_recolor_and_delete_tag(client, user_auth):
    resp = await client.post(
        "/tags", json={"name": "groceries", "color": "#1ABC9C"}, headers=user_auth["headers"]
    )
    assert resp.status_code == 201, resp.text
    tag = resp.json()
    assert tag["name"] == "groceries"
    assert tag["color"] == "#1ABC9C"
    assert set(tag.keys()) == {"id", "name", "color", "icon"}

    resp = await client.put(
        f"/tags/{tag['id']}", json={"name": "weekly-shop", "color": "#2ECC71"}, headers=user_auth["headers"]
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "weekly-shop"
    assert resp.json()["color"] == "#2ECC71"

    resp = await client.delete(f"/tags/{tag['id']}", headers=user_auth["headers"])
    assert resp.status_code == 204

    resp = await client.get("/tags", headers=user_auth["headers"])
    assert all(t["name"] != "weekly-shop" for t in resp.json())


async def test_tag_name_unique_per_user(client, user_auth):
    await client.post("/tags", json={"name": "groceries", "color": "#1ABC9C"}, headers=user_auth["headers"])
    resp = await client.post("/tags", json={"name": "groceries", "color": "#FF6B6B"}, headers=user_auth["headers"])
    assert resp.status_code == 409
    assert "uq_tags_user_name" not in resp.text

    # Same name is fine for a different user.
    headers_b = await register_second_user(client)
    resp = await client.post("/tags", json={"name": "groceries", "color": "#1ABC9C"}, headers=headers_b)
    assert resp.status_code == 201


async def test_tag_color_must_be_hex(client, user_auth):
    for bad in ["red", "#12345", "#GGGGGG", "123456"]:
        resp = await client.post("/tags", json={"name": "bad", "color": bad}, headers=user_auth["headers"])
        assert resp.status_code == 422, bad


async def test_another_users_tag_is_404(client, user_auth):
    headers_b = await register_second_user(client)
    tag_b = (await client.post("/tags", json={"name": "theirs", "color": "#1ABC9C"}, headers=headers_b)).json()

    resp = await client.put(f"/tags/{tag_b['id']}", json={"name": "hacked"}, headers=user_auth["headers"])
    assert resp.status_code == 404
    resp = await client.delete(f"/tags/{tag_b['id']}", headers=user_auth["headers"])
    assert resp.status_code == 404


async def test_attach_and_detach_tags_on_transaction(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    category_id = await get_groceries_id(client, user_auth["headers"])
    tx = await create_expense(client, user_auth["headers"], account["id"], category_id)

    tag_a = (await client.post("/tags", json={"name": "trip-2026", "color": "#4ECDC4"}, headers=user_auth["headers"])).json()
    tag_b = (await client.post("/tags", json={"name": "client-lunch", "color": "#2ECC71"}, headers=user_auth["headers"])).json()

    resp = await client.post(
        f"/transactions/{tx['id']}/tags",
        json={"tag_ids": [tag_a["id"], tag_b["id"]]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200, resp.text
    assert {t["id"] for t in resp.json()["tags"]} == {tag_a["id"], tag_b["id"]}

    # Idempotent: re-adding one existing id + one new id merges the set.
    tag_c = (await client.post("/tags", json={"name": "tax-deductible", "color": "#45B7D1"}, headers=user_auth["headers"])).json()
    resp = await client.post(
        f"/transactions/{tx['id']}/tags",
        json={"tag_ids": [tag_a["id"], tag_c["id"]]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200, resp.text
    assert {t["id"] for t in resp.json()["tags"]} == {tag_a["id"], tag_b["id"], tag_c["id"]}

    resp = await client.delete(f"/transactions/{tx['id']}/tags/{tag_a['id']}", headers=user_auth["headers"])
    assert resp.status_code == 204
    detail = (await client.get(f"/transactions/{tx['id']}", headers=user_auth["headers"])).json()
    assert {t["id"] for t in detail["tags"]} == {tag_b["id"], tag_c["id"]}

    resp = await client.delete(f"/transactions/{tx['id']}/tags/{tag_a['id']}", headers=user_auth["headers"])
    assert resp.status_code == 404


async def test_tagging_requires_callers_ownership(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    category_id = await get_groceries_id(client, user_auth["headers"])
    tx = await create_expense(client, user_auth["headers"], account["id"], category_id)

    headers_b = await register_second_user(client)
    tag_b = (await client.post("/tags", json={"name": "theirs", "color": "#1ABC9C"}, headers=headers_b)).json()

    resp = await client.post(
        f"/transactions/{tx['id']}/tags", json={"tag_ids": [tag_b["id"]]}, headers=user_auth["headers"]
    )
    assert resp.status_code == 404

    resp = await client.delete(f"/transactions/{tx['id']}/tags/{tag_b['id']}", headers=user_auth["headers"])
    assert resp.status_code == 404

    tx_b = await create_expense(client, headers_b, (await setup_account(client, headers_b))["id"], (await get_groceries_id(client, headers_b)))
    tag_a = (await client.post("/tags", json={"name": "mine", "color": "#FF6B6B"}, headers=user_auth["headers"])).json()
    resp = await client.post(
        f"/transactions/{tx_b['id']}/tags", json={"tag_ids": [tag_a["id"]]}, headers=user_auth["headers"]
    )
    assert resp.status_code == 404
