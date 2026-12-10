"""Phase 21.1: the look a user chose is saved on the user (users.theme_name, users.theme_mode)."""

import uuid

import pytest
from sqlalchemy import update

from app.models import User


async def test_new_user_has_no_saved_theme(client, user_auth):
    me = (await client.get("/auth/me", headers=user_auth["headers"])).json()
    assert me["theme_name"] is None and me["theme_mode"] is None
    assert user_auth["user"]["theme_name"] is None  # the register response carries the fields too


async def test_patch_theme_saves_and_returns_it(client, user_auth):
    h = user_auth["headers"]
    resp = await client.patch("/auth/me", json={"theme_name": "swiss", "theme_mode": "dark"}, headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["theme_name"] == "swiss" and resp.json()["theme_mode"] == "dark"
    me = (await client.get("/auth/me", headers=h)).json()
    assert me["theme_name"] == "swiss" and me["theme_mode"] == "dark"
    # one field at a time: the other stays
    resp = await client.patch("/auth/me", json={"theme_mode": "system"}, headers=h)
    assert resp.json()["theme_name"] == "swiss" and resp.json()["theme_mode"] == "system"
    # an unrelated PATCH leaves the choice alone
    resp = await client.patch("/auth/me", json={"name": "Someone"}, headers=h)
    assert resp.json()["theme_name"] == "swiss" and resp.json()["theme_mode"] == "system"


@pytest.mark.parametrize("name", ["ledger", "fintech", "swiss", "soft", "classic"])
@pytest.mark.parametrize("mode", ["light", "dark", "system"])
async def test_every_allowed_pair_is_accepted(client, user_auth, name, mode):
    resp = await client.patch("/auth/me", json={"theme_name": name, "theme_mode": mode}, headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    assert (resp.json()["theme_name"], resp.json()["theme_mode"]) == (name, mode)


@pytest.mark.parametrize(
    "body",
    [
        {"theme_name": "neon"},
        {"theme_name": "Ledger"},  # case matters: the client sends the exact token
        {"theme_name": ""},
        {"theme_mode": "auto"},
        {"theme_mode": "DARK"},
        {"theme_name": 3},
    ],
)
async def test_invalid_theme_values_are_rejected(client, user_auth, body):
    h = user_auth["headers"]
    resp = await client.patch("/auth/me", json=body, headers=h)
    assert resp.status_code == 422
    me = (await client.get("/auth/me", headers=h)).json()
    assert me["theme_name"] is None and me["theme_mode"] is None  # nothing was saved


async def test_null_clears_the_choice(client, user_auth):
    h = user_auth["headers"]
    await client.patch("/auth/me", json={"theme_name": "soft", "theme_mode": "light"}, headers=h)
    resp = await client.patch("/auth/me", json={"theme_name": None, "theme_mode": None}, headers=h)
    assert resp.status_code == 200
    assert resp.json()["theme_name"] is None and resp.json()["theme_mode"] is None
    # null on one field clears only that field
    await client.patch("/auth/me", json={"theme_name": "soft", "theme_mode": "light"}, headers=h)
    resp = await client.patch("/auth/me", json={"theme_name": None}, headers=h)
    assert resp.json()["theme_name"] is None and resp.json()["theme_mode"] == "light"


async def test_login_returns_the_saved_choice(client, user_auth):
    h = user_auth["headers"]
    await client.patch("/auth/me", json={"theme_name": "fintech", "theme_mode": "dark"}, headers=h)
    me = (await client.get("/auth/me", headers=h)).json()
    resp = await client.post("/auth/login", json={"username": me["username"], "password": "password123"})
    assert resp.status_code == 200, resp.text
    user = resp.json()["user"]
    assert user["theme_name"] == "fintech" and user["theme_mode"] == "dark"


async def test_choice_is_per_user(client, user_auth):
    h = user_auth["headers"]
    await client.patch("/auth/me", json={"theme_name": "swiss"}, headers=h)
    other = await client.post(
        "/auth/register",
        json={"email": f"u-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "Other"},
    )
    assert other.status_code in (200, 201), other.text
    token = other.json()["access_token"]
    me = (await client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})).json()
    assert me["theme_name"] is None


async def test_a_stored_value_no_longer_in_the_lists_does_not_break_me(client, user_auth, session):
    # A look removed from the app later must not turn GET /auth/me (and so every sign-in) into a 500.
    uid = uuid.UUID(user_auth["user"]["id"])
    await session.execute(update(User).where(User.id == uid).values(theme_name="retired", theme_mode="sepia"))
    await session.commit()
    resp = await client.get("/auth/me", headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["theme_name"] == "retired" and resp.json()["theme_mode"] == "sepia"
    # and the client can still replace it with a valid one
    resp = await client.patch("/auth/me", json={"theme_name": "ledger"}, headers=user_auth["headers"])
    assert resp.status_code == 200 and resp.json()["theme_name"] == "ledger"


async def test_migration_0014_adds_and_drops_the_columns_through_alembic(monkeypatch):
    from tests import test_release_prep as rp

    monkeypatch.setattr(rp, "SCRATCH_DB", "paisa_migration_scratch_21")
    db_url = await rp._scratch_db(create=True)
    try:
        assert rp._alembic(db_url, "upgrade", "0013").returncode == 0
        conn = await rp._admin_connect(rp.SCRATCH_DB)
        try:
            user = uuid.uuid4()
            await conn.execute(
                "INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1, 'x', 'n', 'INR', 'old21')",
                user,
            )
        finally:
            await conn.close()
        proc = rp._alembic(db_url, "upgrade", "head")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        conn = await rp._admin_connect(rp.SCRATCH_DB)
        try:
            row = await conn.fetchrow("SELECT theme_name, theme_mode FROM users WHERE id = $1", user)
            assert row["theme_name"] is None and row["theme_mode"] is None  # an existing user keeps "never chose"
            cols = {
                r["column_name"]: (r["is_nullable"], r["character_maximum_length"])
                for r in await conn.fetch(
                    "SELECT column_name, is_nullable, character_maximum_length FROM information_schema.columns "
                    "WHERE table_name = 'users' AND column_name IN ('theme_name', 'theme_mode')"
                )
            }
            assert cols == {"theme_name": ("YES", 16), "theme_mode": ("YES", 8)}
        finally:
            await conn.close()
        assert rp._alembic(db_url, "downgrade", "0013").returncode == 0
        conn = await rp._admin_connect(rp.SCRATCH_DB)
        try:
            n = await conn.fetchval(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = 'users' AND column_name LIKE 'theme_%'"
            )
            assert n == 0
        finally:
            await conn.close()
        assert rp._alembic(db_url, "upgrade", "head").returncode == 0
        assert rp._alembic(db_url, "check").returncode == 0  # models and migrations agree
    finally:
        await rp._scratch_db(create=False)
