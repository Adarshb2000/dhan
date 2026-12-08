"""Phase 11: usernames, bootstrap admin, forced password change, admin API."""

import re
import importlib.util
import pathlib
import uuid

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.auth import bootstrap, ratelimit
from app.auth import service as auth_service
from app.auth.usernames import assign_usernames, normalize_username, slugify_username
from app.config import settings
from app.models import Account, AITask, Category, Receipt, Transaction, User

ADMIN_PW = "adminpass1"
USER_PW = "userpass12"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def login(client, username, password):
    resp = await client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def make_user(session, username, *, password=USER_PW, is_admin=False, must_change=False, email=None):
    return await auth_service.create_user(
        session,
        username=username,
        password=password,
        name=username.title(),
        email=email,
        is_admin=is_admin,
        must_change_password=must_change,
    )


@pytest.fixture
async def admin(client, session):
    user = await make_user(session, "boss", password=ADMIN_PW, is_admin=True)
    data = await login(client, "boss", ADMIN_PW)
    return {"id": str(user.id), "headers": bearer(data["access_token"]), "token": data["access_token"]}


# --- username helpers and the migration backfill -------------------------------


def test_normalize_username():
    assert normalize_username("  Ada.L-1 ") == "ada.l-1"
    for bad in ["ab", "-abc", ".abc", "a" * 33, "has space", "a@b.com", ""]:
        with pytest.raises(ValueError):
            normalize_username(bad)


def test_slugify_and_dedupe():
    assert slugify_username("John.Doe+tag@example.com") == "john.doe-tag"
    assert slugify_username("a@example.com") == "a-user"
    assert slugify_username("--@example.com") == "user"
    assert assign_usernames(["bob@a.com", "bob@b.com", "bob@c.com", "x@y.com"]) == ["bob", "bob-2", "bob-3", "x-user"]
    long = "x" * 40 + "@a.com"
    first, second = assign_usernames([long, long])
    assert len(first) == 32 and len(second) == 32 and first != second and second.endswith("-2")


def _load_migration():
    path = next(pathlib.Path(__file__).parent.parent.joinpath("alembic", "versions").glob("f5a7b9c1d3e4_*.py"))
    spec = importlib.util.spec_from_file_location("mig_f5a7", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_helper_matches_app_helper():
    mod = _load_migration()
    emails = ["Bob@a.com", "bob@b.com", "x@y.com", "..@z.com", "a.b+c@d.com", "bob@c.com", "q" * 50 + "@e.com"]
    assert mod.assign_usernames(emails) == assign_usernames(emails)


async def test_migration_backfill(test_engine):
    mod = _load_migration()
    async with test_engine.begin() as conn:
        await conn.execute(text("ALTER TABLE users ALTER COLUMN username DROP NOT NULL"))
        for i, email in enumerate(["bob@a.com", "bob@b.com", "al@c.com"]):
            await conn.execute(
                text(
                    "INSERT INTO users (id, email, password_hash, name, default_currency, created_at) "
                    "VALUES (gen_random_uuid(), :e, 'x', 'N', 'INR', now() + make_interval(secs => :i))"
                ),
                {"e": email, "i": i},
            )
        await conn.run_sync(lambda sync_conn: mod.backfill(sync_conn))
        rows = (await conn.execute(text("SELECT email, username, is_admin FROM users ORDER BY created_at"))).all()
    assert [(r.email, r.username, r.is_admin) for r in rows] == [
        ("bob@a.com", "bob", True),
        ("bob@b.com", "bob-2", False),
        ("al@c.com", "al-user", False),
    ]


# --- bootstrap --------------------------------------------------------------------


async def test_bootstrap_creates_admin_once(test_engine, capsys):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    async with maker() as s:
        assert await bootstrap.bootstrap_admin(s, None) is True
    out = capsys.readouterr().out
    async with maker() as s:
        admin = (await s.execute(select(User))).scalar_one()
        assert (admin.username, admin.name, admin.is_admin, admin.must_change_password) == ("admin", "Admin", True, True)
        assert (await s.execute(select(func.count()).select_from(Category).where(Category.user_id == admin.id))).scalar_one() > 0
        assert (await s.execute(select(func.count()).select_from(Account).where(Account.user_id == admin.id))).scalar_one() == 1
    # The generated 20-character password appears in the banner, and works.
    pw_line = next(line for line in out.splitlines() if line.startswith("Password: "))
    password = pw_line.removeprefix("Password: ")
    assert len(password) == 20
    assert "admin" in out and "Change the username and password" in out
    async with maker() as s:
        user = await auth_service.authenticate_user(s, type("L", (), {"username": "admin", "password": password})())
        assert user.username == "admin"

    # Idempotent: a second run does nothing and prints nothing.
    async with maker() as s:
        assert await bootstrap.bootstrap_admin(s, None) is False
    assert capsys.readouterr().out == ""
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(User))).scalar_one() == 1


async def test_bootstrap_skips_when_users_exist(test_engine, session, capsys):
    await make_user(session, "someone")
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    async with maker() as s:
        assert await bootstrap.bootstrap_admin(s, "whatever-pw") is False
    assert capsys.readouterr().out == ""


async def test_bootstrap_uses_env_password_and_does_not_print_it(test_engine, capsys):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    async with maker() as s:
        assert await bootstrap.bootstrap_admin(s, "env-secret-pw") is True
    out = capsys.readouterr().out
    assert "env-secret-pw" not in out
    assert "from ADMIN_PASSWORD" in out
    async with maker() as s:
        admin = (await s.execute(select(User))).scalar_one()
        assert auth_service.verify_password("env-secret-pw", admin.password_hash)


async def test_bootstrap_rejects_short_env_password(test_engine, monkeypatch, caplog):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "admin_password", "short")
    assert await bootstrap.run(maker) == 1
    assert "ADMIN_PASSWORD" in caplog.text
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(User))).scalar_one() == 0
    monkeypatch.setattr(settings, "admin_password", "")
    assert await bootstrap.run(maker) == 0


# --- login, config, register ------------------------------------------------------


async def test_login_by_username_and_email(client, session):
    await make_user(session, "alice", email="Alice@Example.com")
    assert (await client.post("/auth/login", json={"username": "ALICE", "password": USER_PW})).status_code == 200
    resp = await client.post("/auth/login", json={"username": "alice@example.com", "password": USER_PW})
    assert resp.status_code == 200
    body = resp.json()
    assert body["user"]["username"] == "alice" and body["user"]["is_admin"] is False
    assert (await client.post("/auth/login", json={"username": "alice", "password": "wrongwrong"})).status_code == 401
    assert (await client.post("/auth/login", json={"username": "nobody", "password": USER_PW})).status_code == 401


async def test_disabled_user_cannot_login(client, session):
    user = await make_user(session, "dora")
    user.disabled_at = func.now()
    await session.commit()
    resp = await client.post("/auth/login", json={"username": "dora", "password": USER_PW})
    assert resp.status_code == 401
    wrong = await client.post("/auth/login", json={"username": "dora", "password": "wrongwrong"})
    assert resp.json() == wrong.json()


async def test_login_rate_limit(client, session):
    await make_user(session, "rita")
    for _ in range(ratelimit.MAX_FAILURES):
        assert (await client.post("/auth/login", json={"username": "rita", "password": "bad-password"})).status_code == 401
    blocked = await client.post("/auth/login", json={"username": "Rita", "password": USER_PW})
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0
    # Another identifier from the same IP is not blocked.
    await make_user(session, "other")
    assert (await client.post("/auth/login", json={"username": "other", "password": USER_PW})).status_code == 200


async def test_login_success_clears_failures(client, session):
    await make_user(session, "sam")
    for _ in range(ratelimit.MAX_FAILURES - 1):
        await client.post("/auth/login", json={"username": "sam", "password": "bad-password"})
    assert (await client.post("/auth/login", json={"username": "sam", "password": USER_PW})).status_code == 200
    for _ in range(ratelimit.MAX_FAILURES - 1):
        assert (await client.post("/auth/login", json={"username": "sam", "password": "bad-password"})).status_code == 401


async def test_register_disabled_returns_403(client, monkeypatch):
    monkeypatch.setattr(settings, "allow_signup", False)
    assert (await client.get("/auth/config")).json() == {"allow_signup": False, "mail_enabled": False}
    resp = await client.post(
        "/auth/register", json={"username": "newbie", "password": "password123", "name": "N"}
    )
    assert resp.status_code == 403 and resp.json()["detail"] == "Sign-up is disabled"
    monkeypatch.setattr(settings, "allow_signup", True)
    assert (await client.get("/auth/config")).json() == {"allow_signup": True, "mail_enabled": False}


async def test_register_with_username_and_optional_email(client):
    resp = await client.post("/auth/register", json={"username": "NoMail", "password": "password123", "name": "N"})
    assert resp.status_code == 201
    assert resp.json()["user"]["username"] == "nomail" and resp.json()["user"]["email"] is None
    dup = await client.post("/auth/register", json={"username": "nomail", "password": "password123", "name": "N"})
    assert dup.status_code == 400
    bad = await client.post("/auth/register", json={"username": "x", "password": "password123", "name": "N"})
    assert bad.status_code == 422


# --- tokens and forced change ------------------------------------------------------


async def test_token_without_version_is_rejected(client, session):
    from jose import jwt

    user = await make_user(session, "oldtok")
    legacy = jwt.encode({"sub": str(user.id), "exp": 4102444800}, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    assert (await client.get("/auth/me", headers=bearer(legacy))).status_code == 401
    token = (await login(client, "oldtok", USER_PW))["access_token"]
    assert (await client.get("/auth/me", headers=bearer(token))).status_code == 200


async def test_forced_change_blocks_other_routers(client, session):
    await make_user(session, "temp", must_change=True)
    data = await login(client, "temp", USER_PW)
    h = bearer(data["access_token"])
    assert data["user"]["must_change_password"] is True

    for path in ["/accounts", "/transactions", "/categories", "/dashboard/summary", "/secrets", "/review/count"]:
        resp = await client.get(path, headers=h)
        assert resp.status_code == 403, path
        assert resp.json() == {"detail": "password_change_required"}
    assert (await client.patch("/auth/me", json={"name": "x"}, headers=h)).status_code == 403
    assert (await client.get("/admin/users", headers=h)).status_code == 403
    me = await client.get("/auth/me", headers=h)
    assert me.status_code == 200 and me.json()["must_change_password"] is True
    assert (await client.get("/auth/config")).status_code == 200


async def test_change_credentials_flow(client, session):
    await make_user(session, "temp", must_change=True)
    old = (await login(client, "temp", USER_PW))["access_token"]
    h = bearer(old)

    wrong = await client.post("/auth/change-credentials", json={"current_password": "nope-nope", "new_password": "freshpass1"}, headers=h)
    assert wrong.status_code == 400
    same = await client.post("/auth/change-credentials", json={"current_password": USER_PW, "new_password": USER_PW}, headers=h)
    assert same.status_code == 422
    short = await client.post("/auth/change-credentials", json={"current_password": USER_PW, "new_password": "short"}, headers=h)
    assert short.status_code == 422

    resp = await client.post("/auth/change-credentials", json={"current_password": USER_PW, "new_password": "freshpass1"}, headers=h)
    assert resp.status_code == 200
    body = resp.json()
    assert body["user"]["must_change_password"] is False
    new = bearer(body["access_token"])
    assert (await client.get("/accounts", headers=new)).status_code == 200
    assert (await client.get("/auth/me", headers=h)).status_code == 401  # old token revoked
    assert (await client.post("/auth/login", json={"username": "temp", "password": USER_PW})).status_code == 401
    assert (await client.post("/auth/login", json={"username": "temp", "password": "freshpass1"})).status_code == 200


async def test_change_credentials_username_taken(client, session):
    await make_user(session, "taken")
    await make_user(session, "mover")
    h = bearer((await login(client, "mover", USER_PW))["access_token"])
    resp = await client.post(
        "/auth/change-credentials",
        json={"current_password": USER_PW, "new_password": "freshpass1", "new_username": "Taken"},
        headers=h,
    )
    assert resp.status_code == 409
    ok = await client.post(
        "/auth/change-credentials",
        json={"current_password": USER_PW, "new_password": "freshpass1", "new_username": "Moved"},
        headers=h,
    )
    assert ok.status_code == 200 and ok.json()["user"]["username"] == "moved"


async def test_bootstrap_admin_must_change_username(client, test_engine, capsys):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    async with maker() as s:
        await bootstrap.bootstrap_admin(s, "bootstrap-pw")
    h = bearer((await login(client, "admin", "bootstrap-pw"))["access_token"])
    body = {"current_password": "bootstrap-pw", "new_password": "freshpass1"}
    assert (await client.post("/auth/change-credentials", json=body, headers=h)).status_code == 422
    resp = await client.post("/auth/change-credentials", json={**body, "new_username": "admin"}, headers=h)
    assert resp.status_code == 422
    resp = await client.post("/auth/change-credentials", json={**body, "new_username": "ADMIN"}, headers=h)
    assert resp.status_code == 422
    resp = await client.post("/auth/change-credentials", json={**body, "new_username": "owner"}, headers=h)
    assert resp.status_code == 200
    assert resp.json()["user"]["username"] == "owner" and resp.json()["user"]["is_admin"] is True
    new = bearer(resp.json()["access_token"])
    assert (await client.get("/admin/users", headers=new)).status_code == 200
    assert (await client.get("/auth/me", headers=h)).status_code == 401
    assert (await client.post("/auth/login", json={"username": "admin", "password": "freshpass1"})).status_code == 401


async def test_change_password_alias_still_works(client, user_auth):
    resp = await client.post(
        "/auth/change-password",
        json={"current_password": "password123", "new_password": "newpassword1"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 200 and resp.json()["access_token"]


# --- admin API ---------------------------------------------------------------------


async def test_non_admin_gets_403(client, user_auth):
    h = user_auth["headers"]
    assert (await client.get("/admin/users", headers=h)).status_code == 403
    assert (await client.post("/admin/users", json={"username": "abc", "name": "A", "password": "password123"}, headers=h)).status_code == 403
    assert (await client.get("/admin/users")).status_code == 401


async def test_admin_create_and_list(client, admin):
    resp = await client.post(
        "/admin/users",
        json={"username": "Carol", "name": "Carol", "password": "temp-pass-1", "email": "carol@example.com"},
        headers=admin["headers"],
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["username"] == "carol" and created["must_change_password"] is True
    assert created["is_admin"] is False and created["disabled"] is False

    # Seeded like registration, and the new user is held at the forced-change gate.
    token = (await login(client, "carol", "temp-pass-1"))["access_token"]
    assert (await client.get("/accounts", headers=bearer(token))).status_code == 403

    listing = (await client.get("/admin/users", headers=admin["headers"])).json()
    assert [u["username"] for u in listing] == ["boss", "carol"]
    assert set(listing[0]) == {"id", "username", "name", "email", "is_admin", "disabled", "must_change_password", "created_at"}

    dup_name = await client.post("/admin/users", json={"username": "carol", "name": "C", "password": "temp-pass-1"}, headers=admin["headers"])
    dup_mail = await client.post("/admin/users", json={"username": "carol2", "name": "C", "password": "temp-pass-1", "email": "CAROL@example.com"}, headers=admin["headers"])
    assert dup_name.status_code == 409 and dup_mail.status_code == 409


async def test_admin_reset_password(client, session, admin):
    user = await make_user(session, "erin")
    old = (await login(client, "erin", USER_PW))["access_token"]
    resp = await client.post(f"/admin/users/{user.id}/reset-password", json={"password": "reset-pass-1"}, headers=admin["headers"])
    assert resp.status_code == 200 and resp.json()["must_change_password"] is True
    assert (await client.get("/auth/me", headers=bearer(old))).status_code == 401
    assert (await client.post("/auth/login", json={"username": "erin", "password": USER_PW})).status_code == 401
    data = await login(client, "erin", "reset-pass-1")
    assert data["user"]["must_change_password"] is True
    assert (await client.get("/accounts", headers=bearer(data["access_token"]))).status_code == 403
    short = await client.post(f"/admin/users/{user.id}/reset-password", json={"password": "short"}, headers=admin["headers"])
    assert short.status_code == 422
    missing = await client.post(f"/admin/users/{uuid.uuid4()}/reset-password", json={"password": "reset-pass-1"}, headers=admin["headers"])
    assert missing.status_code == 404


async def test_admin_disable_and_enable(client, session, admin):
    user = await make_user(session, "fred")
    token = (await login(client, "fred", USER_PW))["access_token"]
    resp = await client.patch(f"/admin/users/{user.id}", json={"disabled": True}, headers=admin["headers"])
    assert resp.status_code == 200 and resp.json()["disabled"] is True
    assert (await client.get("/auth/me", headers=bearer(token))).status_code == 401
    assert (await client.post("/auth/login", json={"username": "fred", "password": USER_PW})).status_code == 401

    resp = await client.patch(f"/admin/users/{user.id}", json={"disabled": False}, headers=admin["headers"])
    assert resp.json()["disabled"] is False
    assert (await client.post("/auth/login", json={"username": "fred", "password": USER_PW})).status_code == 200
    # The earlier token stays dead: disabling bumped the version.
    assert (await client.get("/auth/me", headers=bearer(token))).status_code == 401


async def test_admin_promote_demote_rename(client, session, admin):
    user = await make_user(session, "gina")
    resp = await client.patch(f"/admin/users/{user.id}", json={"is_admin": True, "name": "Gina G"}, headers=admin["headers"])
    assert resp.json()["is_admin"] is True and resp.json()["name"] == "Gina G"
    gina = bearer((await login(client, "gina", USER_PW))["access_token"])
    assert (await client.get("/admin/users", headers=gina)).status_code == 200
    resp = await client.patch(f"/admin/users/{user.id}", json={"is_admin": False}, headers=admin["headers"])
    assert resp.json()["is_admin"] is False
    assert (await client.get("/admin/users", headers=gina)).status_code == 403


async def test_admin_delete_with_confirm_and_cascade(client, session, admin, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path / "data"))
    user = await make_user(session, "hank")
    uid = user.id
    # Files the user left behind: an email task directory, a per-user upload directory,
    # and a stored receipt. A path outside DATA_DIR must never be touched.
    root = tmp_path / "data" / "receipts"
    task = AITask(user_id=uid, type="email", status="completed", raw_input="{}")
    session.add(task)
    await session.flush()
    task_dir, user_dir = root / str(task.id), root / str(uid)
    task_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)
    (task_dir / "statement.pdf").write_bytes(b"x")
    (user_dir / "r.jpg").write_bytes(b"x")
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"x")
    session.add(Receipt(ai_task_id=task.id, file_path=str(outside), file_type="image", original_filename="o.jpg"))
    await session.commit()
    h = bearer((await login(client, "hank", USER_PW))["access_token"])
    acc = await client.post("/accounts", json={"name": "Cash", "type": "cash", "currency": "INR", "opening_balance": "10"}, headers=h)
    assert acc.status_code == 201, acc.text
    cat = (await session.execute(select(Category).where(Category.user_id == user.id, Category.is_leaf.is_(True)).limit(1))).scalar_one()
    tx = await client.post(
        "/transactions",
        json={
            "type": "expense",
            "total_amount": "5.00",
            "description": "Tea",
            "currency": "INR",
            "date": "2026-01-02",
            "source_account_id": acc.json()["id"],
            "components": [{"category_id": str(cat.id), "amount": "5.00"}],
        },
        headers=h,
    )
    assert tx.status_code == 201, tx.text

    bad = await client.request("DELETE", f"/admin/users/{user.id}", json={"confirm_username": "nope"}, headers=admin["headers"])
    assert bad.status_code == 422
    assert (await client.request("DELETE", f"/admin/users/{user.id}", headers=admin["headers"])).status_code == 422
    ok = await client.request("DELETE", f"/admin/users/{user.id}", json={"confirm_username": "HANK"}, headers=admin["headers"])
    assert ok.status_code == 204

    session.expire_all()
    for model in (User, Account, Category, Transaction):
        col = model.id if model is User else model.user_id
        assert (await session.execute(select(func.count()).select_from(model).where(col == uid))).scalar_one() == 0
    assert not task_dir.exists() and not user_dir.exists()
    assert outside.exists()
    assert (await client.get("/auth/me", headers=h)).status_code == 401
    assert (await client.request("DELETE", f"/admin/users/{uid}", json={"confirm_username": "hank"}, headers=admin["headers"])).status_code == 404


async def test_admin_guards(client, session, admin):
    me = admin["id"]
    h = admin["headers"]
    # Last active admin: cannot demote, disable or delete (self guards apply too).
    assert (await client.patch(f"/admin/users/{me}", json={"is_admin": False}, headers=h)).status_code == 409
    assert (await client.patch(f"/admin/users/{me}", json={"disabled": True}, headers=h)).status_code == 409
    assert (await client.request("DELETE", f"/admin/users/{me}", json={"confirm_username": "boss"}, headers=h)).status_code == 409

    # With a second admin, self-disable and self-delete stay forbidden, self-demote is allowed.
    other = await make_user(session, "second", is_admin=True)
    assert (await client.patch(f"/admin/users/{me}", json={"disabled": True}, headers=h)).status_code == 409
    assert (await client.request("DELETE", f"/admin/users/{me}", json={"confirm_username": "boss"}, headers=h)).status_code == 409

    # Disabling the other admin leaves boss as the only active admin, so boss is protected again.
    assert (await client.patch(f"/admin/users/{other.id}", json={"disabled": True}, headers=h)).status_code == 200
    assert (await client.patch(f"/admin/users/{me}", json={"is_admin": False}, headers=h)).status_code == 409
    # Re-enabling needs no guard; with two active admins boss may demote itself.
    assert (await client.patch(f"/admin/users/{other.id}", json={"disabled": False}, headers=h)).status_code == 200
    assert (await client.patch(f"/admin/users/{me}", json={"is_admin": False}, headers=h)).status_code == 200


async def test_admin_delete_other_admin_then_last_is_protected(client, session, admin):
    other = await make_user(session, "second", is_admin=True)
    h = admin["headers"]
    # Two active admins: boss may delete the other one.
    ok = await client.request("DELETE", f"/admin/users/{other.id}", json={"confirm_username": "second"}, headers=h)
    assert ok.status_code == 204
    # Demoting a regular user is harmless; demoting the only remaining admin is not.
    only = await client.patch(f"/admin/users/{admin['id']}", json={"is_admin": False}, headers=h)
    assert only.status_code == 409


# --- proxy headers and limiter bounds ----------------------------------------------


async def _client_seen_by(peer, forwarded):
    """Run uvicorn's proxy-headers middleware as the compose command configures it."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    seen = {}

    async def inner(scope, receive, send):
        seen["client"] = scope["client"]

    app = ProxyHeadersMiddleware(inner, trusted_hosts="172.28.0.0/16")
    scope = {
        "type": "http",
        "client": (peer, 1234),
        "headers": [(b"x-forwarded-for", forwarded.encode())],
    }
    await app(scope, None, None)
    return seen["client"][0]


async def test_forwarded_for_only_trusted_from_the_compose_subnet():
    # A client reaching the backend directly cannot choose the limiter key...
    assert await _client_seen_by("8.8.8.8", "1.2.3.4") == "8.8.8.8"
    # ...but nginx (inside the paisa-network subnet) can pass the real client address.
    assert await _client_seen_by("172.28.0.5", "203.0.113.9") == "203.0.113.9"


def test_compose_trusts_proxy_headers_from_a_fixed_subnet():
    root = pathlib.Path(__file__).parent.parent.parent
    compose = (root / "docker-compose.yml").read_text()
    assert "subnet: 172.28.0.0/16" in compose
    assert "--proxy-headers --forwarded-allow-ips" in compose
    assert '"8000:8000"' not in compose and "5432:5432" not in compose
    assert "PAISA_BIND:-0.0.0.0}:3000:3000" in compose
    dev = (root / "docker-compose.dev.yml").read_text()
    assert "--proxy-headers --forwarded-allow-ips" in dev and "8000:8000" in dev and "}:5432" in dev
    nginx = (root / "nginx.conf").read_text()
    assert "real_ip_header X-Forwarded-For" in nginx
    # The trusted hops are generated from the environment at container start (see
    # tests/test_phase_11_1.py); nginx.conf itself never hardcodes any.
    assert "include /etc/nginx/snippets/real-ip.conf;" in nginx
    assert not re.findall(r"^\s*set_real_ip_from\s+", nginx, re.M)


def test_ratelimit_table_is_bounded(monkeypatch):
    monkeypatch.setattr(ratelimit, "SWEEP_AT", 5)
    monkeypatch.setattr(ratelimit, "MAX_KEYS", 8)
    for i in range(4):
        ratelimit.record_failure("1.1.1.1", f"old{i}", now=0)
    for i in range(20):
        ratelimit.record_failure("1.1.1.1", f"new{i}", now=ratelimit.WINDOW_SECONDS + 1)
    # The expired entries were swept; the table never exceeds the hard cap.
    assert not any(k[1].startswith("old") for k in ratelimit._failures)
    assert len(ratelimit._failures) <= 8
