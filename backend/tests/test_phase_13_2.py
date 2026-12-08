"""Phase 13.2: server-side first sign-in setup flag."""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.auth import bootstrap
from app.models import User
from sqlalchemy import select

from tests.test_phase_11 import ADMIN_PW, USER_PW, bearer, login, make_user


async def test_register_starts_not_completed(client):
    resp = await client.post(
        "/auth/register",
        json={"username": "newbie", "password": "password123", "name": "New"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["user"]["setup_completed"] is False


async def test_me_has_flag_and_setup_complete_is_idempotent(client, session):
    user = await make_user(session, "zed")
    h = bearer((await login(client, "zed", USER_PW))["access_token"])
    me = await client.get("/auth/me", headers=h)
    assert me.json()["setup_completed"] is False

    first = await client.post("/auth/me/setup-complete", headers=h)
    assert first.status_code == 200 and first.json()["setup_completed"] is True
    await session.refresh(user)
    stamp = user.setup_completed_at
    assert stamp is not None

    second = await client.post("/auth/me/setup-complete", headers=h)
    assert second.status_code == 200 and second.json()["setup_completed"] is True
    await session.refresh(user)
    assert user.setup_completed_at == stamp
    assert (await client.get("/auth/me", headers=h)).json()["setup_completed"] is True


async def test_setup_complete_needs_auth_and_blocks_forced_change(client, session):
    assert (await client.post("/auth/me/setup-complete")).status_code == 401
    await make_user(session, "temp2", must_change=True)
    h = bearer((await login(client, "temp2", USER_PW))["access_token"])
    resp = await client.post("/auth/me/setup-complete", headers=h)
    assert resp.status_code == 403 and resp.json() == {"detail": "password_change_required"}


async def test_admin_created_user_starts_not_completed(client, session):
    await make_user(session, "boss2", password=ADMIN_PW, is_admin=True)
    h = bearer((await login(client, "boss2", ADMIN_PW))["access_token"])
    resp = await client.post(
        "/admin/users", json={"username": "dave", "name": "Dave", "password": "temp-pass-1"}, headers=h
    )
    assert resp.status_code == 201
    data = await login(client, "dave", "temp-pass-1")
    assert data["user"]["setup_completed"] is False


async def test_bootstrap_admin_starts_not_completed(test_engine, capsys):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    async with maker() as s:
        assert await bootstrap.bootstrap_admin(s, None) is True
    async with maker() as s:
        admin = (await s.execute(select(User))).scalar_one()
        assert admin.setup_completed_at is None and admin.setup_completed is False


async def test_change_credentials_response_not_completed(client, session):
    await make_user(session, "temp3", must_change=True)
    h = bearer((await login(client, "temp3", USER_PW))["access_token"])
    resp = await client.post(
        "/auth/change-credentials", json={"current_password": USER_PW, "new_password": "brandnew-pass1"}, headers=h
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["user"]["setup_completed"] is False
