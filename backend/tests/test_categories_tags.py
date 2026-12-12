"""Tests for the read-only categories + tags endpoints (NEXT_TASK.md §D)."""

import uuid


async def test_get_categories_returns_flat_tree_ordered_by_path(client, user_auth):
    resp = await client.get("/categories", headers=user_auth["headers"])
    assert resp.status_code == 200
    cats = resp.json()

    # Registration seeds 1 root + 11 parents + 53 leaves + 5 income (see auth/seed.py; Phase 20 added a group and 15 leaves).
    assert len(cats) == 71

    paths = [c["path"] for c in cats]
    assert paths == sorted(paths)

    root = cats[0]
    assert root["path"] == "expenses"
    assert root["level"] == 0
    assert root["parent_id"] is None
    assert root["is_leaf"] is False

    for cat in cats:
        assert set(cat.keys()) == {
            "id",
            "name",
            "parent_id",
            "path",
            "level",
            "sort_order",
            "is_leaf",
            "icon",
        }

    assert any(c["is_leaf"] for c in cats)
    # A known leaf.
    groceries = next(c for c in cats if c["path"] == "expenses/essentials/groceries")
    assert groceries["is_leaf"] is True
    assert groceries["level"] == 2


async def test_get_tags_returns_seeded_tags(client, user_auth):
    resp = await client.get("/tags", headers=user_auth["headers"])
    assert resp.status_code == 200
    tags = resp.json()
    assert len(tags) == 17
    assert {t["name"] for t in tags} == {
        "vacation",
        "work",
        "birthday",
        "emergency",
        "recurring",
        "reimbursable",
        "impulse",
        "family", "friends", "office", "festival", "medical",
        "online", "cash", "trip", "subscription", "weekend",
    }
    for tag in tags:
        assert set(tag.keys()) == {"id", "name", "color", "icon"}
        assert tag["color"].startswith("#")


async def test_categories_and_tags_are_scoped_per_user(client, user_auth):
    resp_a = await client.get("/categories", headers=user_auth["headers"])
    categories_a = resp_a.json()

    email_b = f"other-{uuid.uuid4().hex[:10]}@example.com"
    resp_b = await client.post(
        "/auth/register",
        json={"email": email_b, "password": "password123", "name": "Other"},
    )
    headers_b = {"Authorization": f"Bearer {resp_b.json()['access_token']}"}
    categories_b = (await client.get("/categories", headers=headers_b)).json()
    tags_b = (await client.get("/tags", headers=headers_b)).json()

    # Same seed data, different row ids.
    ids_a = {c["id"] for c in categories_a}
    ids_b = {c["id"] for c in categories_b}
    assert not ids_a & ids_b
    assert len(ids_a) == len(ids_b) == 71

    tag_ids_a = {t["id"] for t in (await client.get("/tags", headers=user_auth["headers"])).json()}
    tag_ids_b = {t["id"] for t in tags_b}
    assert not tag_ids_a & tag_ids_b
