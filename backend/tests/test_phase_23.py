"""Phase 23: public access and password requests, and how an admin handles them."""

import asyncio
import itertools
import logging
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from app.auth import ratelimit
from app.auth import requests as auth_requests
from app.auth import router as auth_router
from app.auth import schemas
from app.auth.usernames import USERNAME_RE, usernames_from_email
from app.config import settings
from app.models import AccessRequest, Account, User
from tests.test_phase_11 import ADMIN_PW, USER_PW, bearer, login, make_user

ACCESS = {"email": "Asha.Rao@Example.com", "name": "Asha Rao", "message": "Saw it at Ravi's"}


REAL_MIN_SECONDS = auth_router.REQUEST_MIN_SECONDS


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    """The even answer time is for real callers; the test that checks it puts it back."""
    monkeypatch.setattr(auth_router, "REQUEST_MIN_SECONDS", 0)


@pytest.fixture
async def admin(client, session):
    await make_user(session, "boss", password=ADMIN_PW, is_admin=True, email="boss@example.com")
    return bearer((await login(client, "boss", ADMIN_PW))["access_token"])


async def ask(client, **over):
    return await client.post("/auth/access-requests", json={**ACCESS, **over})


async def forgot(client, identifier):
    return await client.post("/auth/password-requests", json={"identifier": identifier})


async def pending(client, headers):
    resp = await client.get("/admin/users/requests", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def act(client, headers, req_id, action):
    return await client.post(f"/admin/users/requests/{req_id}/{action}", headers=headers)


async def rows(session):
    session.expire_all()
    return list((await session.execute(select(AccessRequest).order_by(AccessRequest.created_at))).scalars())


# --- public endpoints ----------------------------------------------------------------------


async def test_access_request_same_answer_for_new_repeated_and_existing_account(client, session):
    await make_user(session, "meera", email="meera@example.com")
    first = await ask(client)
    again = await ask(client, email="asha.rao@example.com", name="Other")
    has_account = await ask(client, email="meera@example.com")
    assert [r.status_code for r in (first, again, has_account)] == [202, 202, 202]
    assert first.json() == again.json() == has_account.json()
    stored = await rows(session)
    assert [(r.email, r.name, r.kind, r.status) for r in stored] == [
        ("asha.rao@example.com", "Asha Rao", "access", "pending"),
        ("meera@example.com", "Asha Rao", "access", "pending"),
    ]


async def test_password_request_same_answer_for_known_and_unknown(client, session):
    user_id = (await make_user(session, "meera", email="meera@example.com")).id
    gone = await make_user(session, "gone", email="gone@example.com")
    gone.disabled_at = func.now()
    await session.commit()
    answers = [await forgot(client, who) for who in ("MEERA", "Meera@Example.com", "nobody", "no@example.com", "gone")]
    assert {r.status_code for r in answers} == {202}
    assert len({r.text for r in answers}) == 1
    stored = await rows(session)  # the second way to name the same account adds nothing; unknown and disabled are not kept
    assert [(r.identifier, r.user_id, r.email) for r in stored] == [("MEERA", user_id, None)]


@pytest.mark.parametrize(
    "body",
    [
        {"email": "nope"},
        {"email": "a@example.com\r\nBcc: x@example.com"},
        {"name": "   "},
        {"name": "x" * 101},
        {"message": "x" * 501},
    ],
)
async def test_access_request_validation(client, session, body):
    assert (await ask(client, **body)).status_code == 422
    assert await rows(session) == []


async def test_required_fields_and_identifier_length(client):
    assert (await client.post("/auth/access-requests", json={"email": "a@example.com"})).status_code == 422
    assert (await client.post("/auth/access-requests", json={"name": "A"})).status_code == 422
    assert (await forgot(client, "  ")).status_code == 422
    assert (await forgot(client, "x" * 256)).status_code == 422


async def test_control_characters_are_dropped_not_a_server_error(client, session):
    assert (await ask(client, name="As\x00ha\r\nRao", message="one\x00\ntwo")).status_code == 202
    assert (await forgot(client, "no\x00body")).status_code == 202
    (row,) = await rows(session)
    assert (row.name, row.message) == ("Asha Rao", "one\ntwo")


async def test_bidi_controls_are_dropped_and_joiners_kept(client, session):
    assert (await ask(client, name="As\u202eha \u2066Rao", message="a\u202eb")).status_code == 202
    assert (await ask(client, email="sri@example.com", name="\u0dc1\u0dca\u200d\u0dbb\u0dd3")).status_code == 202
    assert [(r.name, r.message) for r in await rows(session)] == [
        ("Asha Rao", "ab"), ("\u0dc1\u0dca\u200d\u0dbb\u0dd3", "Saw it at Ravi's"),
    ]
    for blank in ("\u200b", "\u202e", " \u200d\u2060 "):
        assert (await ask(client, email="x@example.com", name=blank)).status_code == 422


def test_oversized_text_is_refused_without_being_walked(monkeypatch):
    """The cleaning runs before the length check, on the event loop, for anyone."""
    seen = []
    real = unicodedata.category
    monkeypatch.setattr(schemas.unicodedata, "category", lambda c: seen.append(c) or real(c))
    huge = "x" * 100_000
    for model, body in (
        (schemas.AccessRequestIn, {"email": "a@example.com", "name": "A", "message": huge}),
        (schemas.AccessRequestIn, {"email": "a@example.com", "name": huge}),
        (schemas.PasswordRequestIn, {"identifier": huge}),
    ):
        with pytest.raises(ValidationError):
            model(**body)
    assert len(seen) < 100


async def test_answer_time_does_not_depend_on_the_account(client, session, monkeypatch):
    """Both wait for the same minimum, and nobody holds a database connection while waiting."""
    await make_user(session, "meera", email="meera@example.com")
    monkeypatch.setattr(auth_router, "REQUEST_MIN_SECONDS", REAL_MIN_SECONDS)
    handler_sessions, in_transaction = [], []
    real_even_out, real_sleep = auth_router._even_out, asyncio.sleep

    async def even_out(handler_session, started):
        handler_sessions.append(handler_session)
        await real_even_out(handler_session, started)

    async def sleep(delay):
        in_transaction.append(handler_sessions[-1].in_transaction())
        await real_sleep(delay)

    monkeypatch.setattr(auth_router, "_even_out", even_out)
    monkeypatch.setattr(auth_router.asyncio, "sleep", sleep)
    for send in (lambda: forgot(client, "meera"), lambda: forgot(client, "nobody"), lambda: ask(client), lambda: ask(client)):
        started = time.monotonic()
        assert (await send()).status_code == 202
        assert time.monotonic() - started >= REAL_MIN_SECONDS
    assert in_transaction == [False] * 4


async def test_ip_limit_is_per_kind_and_never_touches_logins(client, session):
    await make_user(session, "meera", email="meera@example.com")
    for i in range(ratelimit.MAX_FAILURES):
        assert (await forgot(client, "meera" if i % 2 else "nobody")).status_code == 202
    known, unknown = await forgot(client, "meera"), await forgot(client, "nobody")
    assert (known.status_code, known.text) == (unknown.status_code, unknown.text) and known.status_code == 429
    assert int(known.headers["Retry-After"]) > 0
    assert (await ask(client)).status_code == 202
    await login(client, "meera", USER_PW)
    # a login does not clear the request limit either
    assert (await forgot(client, "meera")).status_code == 429


async def test_pending_cap_holds_when_the_ip_limit_is_skipped(client, session, admin, monkeypatch):
    await make_user(session, "meera", email="meera@example.com")
    monkeypatch.setattr(auth_requests, "MAX_PENDING", 3)
    monkeypatch.setattr(settings, "proxy_mode", "none")
    monkeypatch.setattr(settings, "docker_gateway_ip", "127.0.0.1")
    codes = [(await ask(client, email=f"p{i}@example.com")).status_code for i in range(ratelimit.MAX_FAILURES + 2)]
    assert codes[:3] == [202] * 3 and set(codes[3:]) == {429}
    assert len(await rows(session)) == 3
    assert (await forgot(client, "meera")).status_code == 202  # junk access requests do not block password requests
    # handling one makes room
    assert (await act(client, admin, (await pending(client, admin))[0]["id"], "dismiss")).status_code == 204
    assert (await ask(client, email="late@example.com")).status_code == 202


async def test_at_most_ten_of_a_kind_wait(client, session, monkeypatch):
    monkeypatch.setattr(auth_router.ratelimit, "should_limit", lambda ip: False)
    codes = [(await ask(client, email=f"p{i}@example.com")).status_code for i in range(11)]
    assert codes == [202] * 10 + [429]


async def test_requests_are_deleted_after_a_week_handled_or_not(client, session, admin):
    for name in ("old-waiting", "old-done", "new-waiting", "new-done"):
        assert (await ask(client, email=f"{name}@example.com")).status_code == 202
    now = datetime.now(timezone.utc)
    for row in await rows(session):
        age = timedelta(days=7, minutes=1) if row.email.startswith("old") else timedelta(days=6, hours=23)
        row.created_at = now - age
        if "done" in row.email:
            row.status, row.handled_at = "done", now
    await session.commit()
    assert await auth_requests.delete_old(session) == 2
    assert {r.email for r in await rows(session)} == {"new-waiting@example.com", "new-done@example.com"}
    assert await auth_requests.delete_old(session) == 0


async def test_concurrent_requests_keep_one_row(client, session):
    answers = await asyncio.gather(*(ask(client) for _ in range(5)))
    assert {r.status_code for r in answers} == {202}
    assert len(await rows(session)) == 1


# --- admin endpoints -----------------------------------------------------------------------


async def test_only_admins_reach_the_request_endpoints(client, session, user_auth):
    await ask(client)
    req_id = (await rows(session))[0].id
    for headers, code in ((user_auth["headers"], 403), ({}, 401)):
        assert (await client.get("/admin/users/requests", headers=headers)).status_code == code
        for action in ("create-account", "reset-password", "dismiss"):
            assert (await act(client, headers, req_id, action)).status_code == code
    assert (await rows(session))[0].status == "pending"


async def test_create_account_signs_in_and_forces_a_change(client, session, admin, caplog):
    caplog.set_level(logging.DEBUG)
    await ask(client)
    (req,) = await pending(client, admin)
    assert (req["kind"], req["email"], req["name"], req["message"]) == (
        "access", "asha.rao@example.com", "Asha Rao", "Saw it at Ravi's",
    )
    resp = await act(client, admin, req["id"], "create-account")
    assert resp.status_code == 200, resp.text
    assert resp.headers["Cache-Control"] == "no-store"
    out = resp.json()
    assert (out["username"], out["name"], out["email"]) == ("asha.rao", "Asha Rao", "asha.rao@example.com")
    assert len(out["password"]) == 16 and out["password"] not in caplog.text

    signed_in = await login(client, "asha.rao", out["password"])
    assert signed_in["user"]["must_change_password"] is True and signed_in["user"]["is_admin"] is False
    assert (await client.get("/accounts", headers=bearer(signed_in["access_token"]))).status_code == 403

    assert await pending(client, admin) == []
    (row,) = await rows(session)
    boss = (await session.execute(select(User).where(User.username == "boss"))).scalar_one()
    assert (row.status, row.handled_by) == ("done", boss.id) and row.handled_at is not None
    assert out["password"] not in str({c.name: getattr(row, c.name) for c in row.__table__.columns})
    user = (await session.execute(select(User).where(User.username == "asha.rao"))).scalar_one()
    assert user.password_hash != out["password"]
    # seeded like any other account
    assert (await session.execute(select(func.count()).select_from(Account).where(Account.user_id == user.id))).scalar_one() > 0


@pytest.mark.parametrize(
    "email, expected",
    [
        ("asha@x.com", ["asha", "asha-2", "asha-3"]),
        ("asha+paisa@x.com", ["asha"]),
        ("José.Núñez@x.com", ["jose.nunez"]),
        ("a!b#c@x.com", ["a-b-c"]),
        ("_ab_@x.com", ["user-ab"]),
        ("आशा@x.com", ["user", "user-2"]),
        ("x" * 60 + "@x.com", ["x" * 32, "x" * 30 + "-2"]),
    ],
)
def test_usernames_from_email(email, expected):
    names = list(itertools.islice(usernames_from_email(email), len(expected)))
    assert names == expected and all(USERNAME_RE.match(n) for n in names)


async def test_create_account_avoids_taken_and_reserved_usernames(client, session, admin):
    await make_user(session, "asha")
    await make_user(session, "asha-2")
    await ask(client, email="asha@one.example.com")
    await ask(client, email="admin@one.example.com")
    names = [(await act(client, admin, r["id"], "create-account")).json()["username"] for r in await pending(client, admin)]
    assert names == ["asha-3", "admin-2"]


async def test_create_account_refuses_an_email_that_has_an_account(client, session, admin):
    await make_user(session, "meera", email="meera@example.com")
    await ask(client, email="Meera@example.com")
    (req,) = await pending(client, admin)
    resp = await act(client, admin, req["id"], "create-account")
    assert resp.status_code == 409 and resp.json()["detail"] == "An account with this email already exists: meera"
    assert [r["id"] for r in await pending(client, admin)] == [req["id"]]  # still there, to dismiss


async def test_reset_uses_the_stored_address_and_forces_a_change(client, session, admin):
    await make_user(session, "meera", email="meera@example.com")
    old = bearer((await login(client, "meera", USER_PW))["access_token"])
    await forgot(client, "meera")
    (req,) = await pending(client, admin)
    assert (req["kind"], req["username"], req["identifier"], req["email"]) == ("password_reset", "meera", "meera", None)
    out = (await act(client, admin, req["id"], "reset-password")).json()
    assert (out["username"], out["email"]) == ("meera", "meera@example.com")
    assert (await client.get("/auth/me", headers=old)).status_code == 401
    assert (await client.post("/auth/login", json={"username": "meera", "password": USER_PW})).status_code == 401
    assert (await login(client, "meera", out["password"]))["user"]["must_change_password"] is True
    assert await pending(client, admin) == []


async def test_reset_result_follows_the_account_not_what_was_typed(client, session, admin):
    user = await make_user(session, "meera", email="old@example.com")
    await forgot(client, "old@example.com")
    user.email = "new@example.com"
    await session.commit()
    (req,) = await pending(client, admin)
    assert req["identifier"] == "old@example.com"
    assert (await act(client, admin, req["id"], "reset-password")).json()["email"] == "new@example.com"


async def test_reset_without_a_stored_address_returns_none(client, session, admin):
    await make_user(session, "meera")
    await forgot(client, "meera")
    (req,) = await pending(client, admin)
    assert (await act(client, admin, req["id"], "reset-password")).json()["email"] is None


async def test_an_admin_cannot_reset_their_own_account_from_a_request(client, admin):
    await forgot(client, "boss")  # anyone can send this
    (req,) = await pending(client, admin)
    resp = await act(client, admin, req["id"], "reset-password")
    assert resp.status_code == 409 and "your own account" in resp.json()["detail"]
    await login(client, "boss", ADMIN_PW)
    assert len(await pending(client, admin)) == 1


async def test_dismiss_does_nothing_else_and_allows_a_new_request(client, session, admin):
    await ask(client)
    (req,) = await pending(client, admin)
    assert (await act(client, admin, req["id"], "dismiss")).status_code == 204
    assert await pending(client, admin) == []
    assert (await session.execute(select(func.count()).select_from(User))).scalar_one() == 1
    again = await act(client, admin, req["id"], "create-account")
    assert again.status_code == 409 and again.json()["detail"] == "This request was already handled"
    await ask(client)
    assert len(await pending(client, admin)) == 1


async def test_wrong_kind_or_unknown_request_is_404(client, session, admin, user_auth):
    await ask(client)
    (req,) = await pending(client, admin)
    assert (await act(client, admin, req["id"], "reset-password")).status_code == 404
    assert (await act(client, admin, user_auth["user"]["id"], "create-account")).status_code == 404
    assert len(await pending(client, admin)) == 1


async def test_two_admins_creating_at_once_make_one_account(client, session, admin):
    await make_user(session, "second", password=ADMIN_PW, is_admin=True)
    other = bearer((await login(client, "second", ADMIN_PW))["access_token"])
    await ask(client)
    (req,) = await pending(client, admin)
    answers = await asyncio.gather(*(act(client, h, req["id"], "create-account") for h in (admin, other)))
    assert sorted(r.status_code for r in answers) == [200, 409]
    count = select(func.count()).select_from(User).where(User.email == "asha.rao@example.com")
    assert (await session.execute(count)).scalar_one() == 1


async def test_deleting_the_account_or_the_admin(client, session, admin):
    await make_user(session, "meera", email="meera@example.com")
    await make_user(session, "second", password=ADMIN_PW, is_admin=True)
    other = bearer((await login(client, "second", ADMIN_PW))["access_token"])
    await ask(client)
    await act(client, other, (await pending(client, admin))[0]["id"], "dismiss")
    await forgot(client, "meera")
    users = {u["username"]: u["id"] for u in (await client.get("/admin/users", headers=admin)).json()}
    for name in ("meera", "second"):
        resp = await client.request("DELETE", f"/admin/users/{users[name]}", json={"confirm_username": name}, headers=admin)
        assert resp.status_code == 204, resp.text
    (row,) = await rows(session)  # the reset request went with its account; the handled one outlives its admin
    assert (row.kind, row.status, row.handled_by) == ("access", "dismissed", None)
