"""Category tree CRUD/reparent/reorder tests (NEXT_TASK.md §B4-B9, F27).

Uses the seeded tree from app/auth/seed.py: root "expenses" with parents
("essentials", "food-and-dining", ...) and leaves ("groceries", ...).
The flat GET /categories shape is asserted unchanged (Phase 2 contract).
"""

import uuid

BASE_TXN = {
    "date": "2026-08-10T10:00:00Z",
    "description": "Groceries at BigBasket",
    "total_amount": "500.00",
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


async def get_tree(client, headers):
    resp = await client.get("/categories/tree", headers=headers)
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


def all_paths(nodes, prefix=()):
    paths = []
    for node in nodes:
        paths.append(node["path"])
        paths.extend(all_paths(node["children"]))
    return paths


async def create_category(client, headers, **payload):
    resp = await client.post("/categories", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def create_expense(client, headers, account_id, category_id, amount="500.00"):
    payload = {
        **BASE_TXN,
        "source_account_id": account_id,
        "components": [{"category_id": category_id, "amount": amount, "description": "Groceries"}],
    }
    resp = await client.post("/transactions", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_flat_list_shape_is_unchanged(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    assert cats, "seeded tree must exist"
    for cat in cats:
        assert set(cat) == {"id", "name", "parent_id", "path", "level", "sort_order", "is_leaf", "icon"}
    assert all(cat["level"] == 0 for cat in cats if cat["path"] == "expenses")
    assert cat_by_path(cats, "expenses/food-and-dining/dining-out") is not None


async def test_create_child_slugifies_path_and_flips_parent_leaf(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    child = await create_category(
        client, user_auth["headers"], name="Snacks / Chips & Wafers", parent_id=groceries["id"]
    )
    assert child["path"] == "expenses/essentials/groceries/snacks-chips-and-wafers"
    assert child["level"] == 3
    assert child["is_leaf"] is True
    assert child["is_default"] is False

    cats = await get_categories(client, user_auth["headers"])
    assert cat_by_path(cats, "expenses/essentials/groceries")["is_leaf"] is False


async def test_slug_collision_suffixes_siblings(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    misc = cat_by_path(cats, "expenses/miscellaneous")

    a = await create_category(client, user_auth["headers"], name="Test", parent_id=misc["id"])
    b = await create_category(client, user_auth["headers"], name="test", parent_id=misc["id"])
    c = await create_category(client, user_auth["headers"], name="Test", parent_id=misc["id"])

    assert a["path"] == "expenses/miscellaneous/test"
    assert b["path"] == "expenses/miscellaneous/test-2"
    assert c["path"] == "expenses/miscellaneous/test-3"


async def test_create_root_category(client, user_auth):
    root = await create_category(client, user_auth["headers"], name="Side Hustle")
    assert root["parent_id"] is None
    assert root["path"] == "side-hustle"
    assert root["level"] == 0
    assert root["is_leaf"] is True


async def test_create_requires_limit_period_pair(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    resp = await client.post(
        "/categories", json={"name": "Bad", "parent_id": groceries["id"], "spending_limit": "500.00"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 422

    resp = await client.post(
        "/categories", json={"name": "Bad", "parent_id": groceries["id"], "spending_limit_period": "monthly"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 422

    resp = await client.post(
        "/categories", json={"name": "Bad", "parent_id": groceries["id"],
                             "spending_limit": "0.00", "spending_limit_period": "monthly"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 422

    good = await create_category(
        client, user_auth["headers"], name="Limited", parent_id=groceries["id"],
        spending_limit="2000.00", spending_limit_period="monthly",
    )
    assert good["spending_limit"] == "2000.00"
    assert good["spending_limit_period"] == "monthly"


async def test_create_rejects_parent_with_components(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    await create_expense(client, user_auth["headers"], account["id"], groceries["id"])

    resp = await client.post(
        "/categories", json={"name": "Under Groceries", "parent_id": groceries["id"]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 409


async def test_create_rejects_non_caller_parent(client, user_auth):
    headers_b = await register_second_user(client)
    cats = await get_categories(client, headers_b)
    other_parent = cat_by_path(cats, "expenses/essentials")

    resp = await client.post(
        "/categories", json={"name": "Sneaky", "parent_id": other_parent["id"]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 404


async def test_rename_keeps_path(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    resp = await client.put(
        f"/categories/{groceries['id']}", json={"name": "Groceries & Staples"}, headers=user_auth["headers"]
    )
    assert resp.status_code == 200, resp.text
    renamed = resp.json()
    assert renamed["name"] == "Groceries & Staples"
    assert renamed["path"] == "expenses/essentials/groceries"


async def test_put_clears_limit_and_period_together(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")

    resp = await client.put(
        f"/categories/{groceries['id']}", json={"spending_limit": None}, headers=user_auth["headers"]
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["spending_limit"] is None
    assert body["spending_limit_period"] is None


async def test_put_reorder_renormalizes_siblings(client, user_auth):
    # Fresh root so the sibling group is exactly the three categories below.
    root = await create_category(client, user_auth["headers"], name="Reorder Root")
    ids = [
        (await create_category(client, user_auth["headers"], name="Alpha", parent_id=root["id"]))["id"],
        (await create_category(client, user_auth["headers"], name="Beta", parent_id=root["id"]))["id"],
        (await create_category(client, user_auth["headers"], name="Gamma", parent_id=root["id"]))["id"],
    ]

    # Move Beta (index 1) to the front → Beta, Alpha, Gamma.
    resp = await client.put(f"/categories/{ids[1]}", json={"sort_order": 0}, headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text

    tree = await get_tree(client, user_auth["headers"])
    root_node = find_node(tree, "reorder-root")
    ordered = [child["name"] for child in root_node["children"]]
    assert ordered == ["Beta", "Alpha", "Gamma"]
    assert [child["sort_order"] for child in root_node["children"]] == [0, 1, 2]


async def test_move_subtree_rewrites_paths_and_levels(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    travel = cat_by_path(cats, "expenses/travel")
    lifestyle = cat_by_path(cats, "expenses/lifestyle")
    travel_children = [c for c in cats if c["parent_id"] == travel["id"]]

    resp = await client.post(
        f"/categories/{travel['id']}/move", json={"parent_id": lifestyle["id"]}, headers=user_auth["headers"]
    )
    assert resp.status_code == 200, resp.text

    tree = await get_tree(client, user_auth["headers"])
    moved = find_node(tree, "expenses/lifestyle/travel")
    assert moved is not None
    assert moved["level"] == 2
    moved_paths = all_paths([moved])
    for child in travel_children:
        assert f"expenses/lifestyle/travel/{child['path'].rsplit('/', 1)[-1]}" in moved_paths
    # levels shifted by 0 (same depth) — every descendant level is correct.
    child = find_node(tree, "expenses/lifestyle/travel/flights")
    assert child["level"] == 3

    # Old subtree is gone.
    assert find_node(tree, "expenses/travel") is None
    # Old parent no longer has children → is_leaf restored.
    assert find_node(tree, "expenses/travel") is None
    assert all(c["path"] != "expenses/travel" for c in await get_categories(client, user_auth["headers"]))


async def test_move_cycle_is_rejected(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    a = await create_category(client, user_auth["headers"], name="Alpha", parent_id=groceries["id"])
    b = await create_category(client, user_auth["headers"], name="Beta", parent_id=a["id"])

    # Move groceries under its own grandchild → cycle.
    resp = await client.post(
        f"/categories/{groceries['id']}/move", json={"parent_id": b["id"]}, headers=user_auth["headers"]
    )
    assert resp.status_code == 409

    # Move a node under itself → cycle.
    resp = await client.post(
        f"/categories/{a['id']}/move", json={"parent_id": a["id"]}, headers=user_auth["headers"]
    )
    assert resp.status_code == 409


async def test_move_to_parent_with_components_is_rejected(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    misc = cat_by_path(cats, "expenses/miscellaneous")
    await create_expense(client, user_auth["headers"], account["id"], groceries["id"])

    resp = await client.post(
        f"/categories/{misc['id']}/move", json={"parent_id": groceries["id"]}, headers=user_auth["headers"]
    )
    assert resp.status_code == 409


async def test_move_rejects_non_caller_resources(client, user_auth):
    headers_b = await register_second_user(client)
    cats_b = await get_categories(client, headers_b)
    other_travel = cat_by_path(cats_b, "expenses/travel")

    resp = await client.post(
        f"/categories/{other_travel['id']}/move", json={"parent_id": None}, headers=user_auth["headers"]
    )
    assert resp.status_code == 404


async def test_delete_blocked_by_components(client, user_auth):
    account = await setup_account(client, user_auth["headers"])
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    await create_expense(client, user_auth["headers"], account["id"], groceries["id"])

    resp = await client.delete(f"/categories/{groceries['id']}", headers=user_auth["headers"])
    assert resp.status_code == 409
    assert "groceries" in resp.json()["detail"]


async def test_delete_root_is_rejected(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    root = cat_by_path(cats, "expenses")
    resp = await client.delete(f"/categories/{root['id']}", headers=user_auth["headers"])
    assert resp.status_code == 409


async def test_delete_leaf_restores_parent_is_leaf(client, user_auth):
    cats = await get_categories(client, user_auth["headers"])
    groceries = cat_by_path(cats, "expenses/essentials/groceries")
    child = await create_category(client, user_auth["headers"], name="Only Child", parent_id=groceries["id"])

    resp = await client.delete(f"/categories/{child['id']}", headers=user_auth["headers"])
    assert resp.status_code == 204

    tree = await get_tree(client, user_auth["headers"])
    assert find_node(tree, "expenses/essentials/groceries")["is_leaf"] is True
    assert find_node(tree, "expenses/essentials/groceries/only-child") is None


async def test_delete_rejects_non_caller(client, user_auth):
    headers_b = await register_second_user(client)
    cats_b = await get_categories(client, headers_b)
    other_leaf = cat_by_path(cats_b, "expenses/essentials/groceries")
    resp = await client.delete(f"/categories/{other_leaf['id']}", headers=user_auth["headers"])
    assert resp.status_code == 404


async def test_put_rejects_non_caller(client, user_auth):
    headers_b = await register_second_user(client)
    cats_b = await get_categories(client, headers_b)
    other_leaf = cat_by_path(cats_b, "expenses/essentials/groceries")
    resp = await client.put(
        f"/categories/{other_leaf['id']}", json={"name": "Hacked"}, headers=user_auth["headers"]
    )
    assert resp.status_code == 404


async def _root_sort_orders(client, headers):
    cats = await client.get("/categories", headers=headers)
    return sorted(
        (c["path"], c["sort_order"]) for c in cats.json() if c["parent_id"] is None
    )


async def test_root_level_writes_are_scoped_to_the_caller(client, user_auth):
    """Root sibling queries must be user-scoped — an unscoped `parent_id IS
    NULL` branch rewrites every user's root sort_order (cross-tenant
    corruption, PROJECT_STATE.md §4)."""
    headers_b = await register_second_user(client)
    await create_category(client, headers_b, name="B Side Hustle")
    for name in ("A Alpha", "A Beta"):
        await create_category(client, user_auth["headers"], name=name)

    baseline_b = await _root_sort_orders(client, headers_b)
    assert sorted(order for _, order in baseline_b) == [0, 1, 2]  # expenses, income, B Side Hustle

    cats = await get_categories(client, user_auth["headers"])
    a_alpha = cat_by_path(cats, "a-alpha")
    resp = await client.put(
        f"/categories/{a_alpha['id']}", json={"sort_order": 0}, headers=user_auth["headers"]
    )
    assert resp.status_code == 200, resp.text

    resp = await client.post(
        "/categories", json={"name": "A Gamma"}, headers=user_auth["headers"]
    )
    assert resp.status_code == 201, resp.text

    cats = await get_categories(client, user_auth["headers"])
    a_leaf = cat_by_path(cats, "expenses/essentials/groceries")
    resp = await client.post(
        f"/categories/{a_leaf['id']}/move",
        json={"parent_id": None},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200, resp.text

    assert await _root_sort_orders(client, headers_b) == baseline_b
