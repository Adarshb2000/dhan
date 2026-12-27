"""Phase 24.1: server email. Emailed set-password links, and the new sign-in alert. SMTP is a stub that replaces
smtplib.SMTP: no test opens a socket."""

import logging
import re
import smtplib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, update

from app.auth import devices, links, ratelimit
from app.auth import router as auth_router
from app.config import settings
from app.models import KnownDevice, PasswordLink, User
from tests.test_phase_11 import ADMIN_PW, USER_PW, bearer, login, make_user
from tests.test_phase_23 import ACCESS, act, ask, forgot, pending

SMTP_SECRET = "S3cretSmtpPassw0rd"
SENT: list = []
CALLS: list = []
FAIL: dict = {"with": None}


class FakeSMTP:
    def __init__(self, host, port, timeout=None, **kw):
        CALLS.append(("connect", host, port, timeout))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        CALLS.append(("starttls",))

    def login(self, user, password):
        CALLS.append(("login", user))
        if password != SMTP_SECRET:
            raise smtplib.SMTPAuthenticationError(535, b"bad")

    def send_message(self, msg):
        if FAIL["with"]:
            raise FAIL["with"]
        SENT.append(msg)


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(auth_router, "REQUEST_MIN_SECONDS", 0)


@pytest.fixture
def mail_on(monkeypatch):
    SENT.clear()
    CALLS.clear()
    FAIL["with"] = None
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    for name, value in dict(
        public_url="https://paisa.test", smtp_host="smtp.test", smtp_from="Paisa <paisa@paisa.test>",
        smtp_user="relay", smtp_password=SMTP_SECRET,
    ).items():
        monkeypatch.setattr(settings, name, value)


@pytest.fixture
async def admin(client, session):
    await make_user(session, "boss", password=ADMIN_PW, is_admin=True, email="boss@example.com")
    return bearer((await login(client, "boss", ADMIN_PW))["access_token"])


def text_of(msg) -> str:
    return msg.get_body(preferencelist=("plain",)).get_content()


def token_of(msg) -> str:
    (url,) = re.findall(r"https://paisa\.test/set-password#(\S+)", text_of(msg))
    return url


async def approve(client, admin, **over):
    await ask(client, **over)
    email = {**ACCESS, **over}["email"].lower()
    (req,) = [r for r in await pending(client, admin) if r["email"] == email]
    return await client.post(
        f"/admin/users/requests/{req['id']}/create-account", headers=admin, json={"send_email": True}
    )


async def use_link(client, token, password="brand-new-pw1", **extra):
    return await client.post("/auth/password-links/use", json={"token": token, "new_password": password, **extra})


# --- configuration ---------------------------------------------------------------


async def test_email_off_changes_nothing(client, session, admin):
    cfg = (await client.get("/auth/config")).json()
    assert cfg["email_enabled"] is False and cfg["passkeys_enabled"] is False
    await ask(client)
    (req,) = await pending(client, admin)
    assert req["can_email"] is False
    refused = await client.post(f"/admin/users/requests/{req['id']}/create-account", headers=admin, json={"send_email": True})
    assert refused.status_code == 409
    assert len(await pending(client, admin)) == 1  # nothing was handled
    ok = await client.post(f"/admin/users/requests/{req['id']}/create-account", headers=admin)
    assert ok.status_code == 200 and len(ok.json()["password"]) == 16 and ok.json()["emailed"] is False
    # a new device signs in: nothing is recorded or sent
    await login(client, "boss", ADMIN_PW)
    resp = await client.post("/auth/login", json={"username": "boss", "password": ADMIN_PW, "device_id": "d1"})
    assert resp.status_code == 200
    assert (await session.execute(select(func.count()).select_from(KnownDevice))).scalar_one() == 0


async def test_config_flags(client, monkeypatch):
    monkeypatch.setattr(settings, "public_url", "https://paisa.test")
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    cfg = (await client.get("/auth/config")).json()
    assert cfg["email_enabled"] is False  # SMTP_FROM missing
    monkeypatch.setattr(settings, "smtp_from", "paisa@paisa.test")
    monkeypatch.setattr(settings, "smtp_password", SMTP_SECRET)
    cfg = (await client.get("/auth/config")).json()
    assert cfg["email_enabled"] is True and cfg["passkeys_enabled"] is True
    assert SMTP_SECRET not in str(cfg)
    monkeypatch.setattr(settings, "public_url", "http://paisa.test")
    assert (await client.get("/auth/config")).json()["passkeys_enabled"] is False
    monkeypatch.setattr(settings, "public_url", "http://localhost:3426")
    assert (await client.get("/auth/config")).json()["passkeys_enabled"] is True


# --- approval with email ---------------------------------------------------------


async def test_approval_with_email_sends_one_link_and_no_password(client, session, admin, mail_on, caplog):
    caplog.set_level(logging.DEBUG)
    await ask(client, email="probe@example.com")
    assert (await pending(client, admin))[0]["can_email"] is True
    resp = await approve(client, admin, email="new.person@example.com", name="New Person")
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert (out["password"], out["emailed"], out["link"], out["purpose"]) == (None, True, None, "welcome")
    assert out["link_until"] is not None
    (msg,) = SENT
    assert msg["To"] == "new.person@example.com" and msg["Auto-Submitted"] == "auto-generated"
    assert msg["Message-ID"].endswith("@paisa.test>")
    body = text_of(msg)
    assert "Hello New Person" in body and "Boss" in body and "new.person" in body and "once, for 24 hours" in body
    assert "emporary" not in body and "₹" not in body
    assert len(re.findall(r"\S{16,}", body.replace(f"https://paisa.test/set-password#{token_of(msg)}", ""))) == 0  # nothing password-like but the link
    assert [c[0] for c in CALLS] == ["connect", "starttls", "login"] and CALLS[0][3] == 20
    assert SMTP_SECRET not in caplog.text and SMTP_SECRET not in resp.text and SMTP_SECRET not in str(msg)

    # only the hash is stored
    token = token_of(msg)
    (row,) = (await session.execute(select(PasswordLink))).scalars().all()
    assert row.token_hash != token and len(row.token_hash) == 64 and row.purpose == "welcome"
    assert token not in str({c.name: getattr(row, c.name) for c in row.__table__.columns})
    assert (row.expires_at - row.created_at) == timedelta(hours=24) or abs(
        (row.expires_at - row.created_at) - timedelta(hours=24)
    ) < timedelta(seconds=5)

    info = await client.post("/auth/password-links/check", json={"token": token})
    assert info.json() == {"purpose": "welcome", "username": "new.person", "name": "New Person"}
    # the unknown password cannot be used: nobody knows it
    assert (await client.post("/auth/login", json={"username": "new.person", "password": "anything12"})).status_code == 401

    signed = await use_link(client, token)
    assert signed.status_code == 200, signed.text
    data = signed.json()
    assert data["user"]["must_change_password"] is False and data["mail_key"] is not None
    assert (await client.get("/accounts", headers=bearer(data["access_token"]))).status_code == 200
    assert (await login(client, "new.person", "brand-new-pw1"))["user"]["username"] == "new.person"


async def test_a_link_works_once_and_expired_gives_410(client, session, admin, mail_on):
    await approve(client, admin)
    token = token_of(SENT[-1])
    assert (await use_link(client, token)).status_code == 200
    again = await use_link(client, token, "another-pw12")
    assert again.status_code == 410 and again.json()["detail"] == "This link has expired or was already used"
    assert (await client.post("/auth/password-links/check", json={"token": token})).status_code == 410
    assert (await client.post("/auth/password-links/check", json={"token": "nope"})).status_code == 410

    await ask(client, email="late@example.com", name="Late One")
    (req,) = await pending(client, admin)
    await client.post(f"/admin/users/requests/{req['id']}/create-account", headers=admin, json={"send_email": True})
    late = token_of(SENT[-1])
    await session.execute(update(PasswordLink).where(PasswordLink.used_at.is_(None)).values(
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    await session.commit()
    assert (await client.post("/auth/password-links/check", json={"token": late})).status_code == 410
    assert (await use_link(client, late)).status_code == 410


async def test_password_rules_apply_to_the_link(client, admin, mail_on):
    await approve(client, admin)
    token = token_of(SENT[-1])
    assert (await use_link(client, token, "short")).status_code == 422
    assert (await use_link(client, token)).status_code == 200  # the refusal did not use it up


async def test_send_failure_keeps_the_account_and_offers_the_link(client, session, admin, mail_on, caplog):
    FAIL["with"] = smtplib.SMTPRecipientsRefused({"x@y": (550, b"no such user")})
    resp = await approve(client, admin)
    assert resp.status_code == 200
    out = resp.json()
    assert (out["emailed"], out["password"]) == (False, None)
    assert out["email_error"] == "The mail server refused the recipient"
    assert SMTP_SECRET not in resp.text and "no such user" not in resp.text
    assert out["link"].startswith("https://paisa.test/set-password#")
    assert (await session.execute(select(func.count()).select_from(User).where(User.username == "asha.rao"))).scalar_one() == 1
    assert await pending(client, admin) == []  # the request stays handled

    # the copied link works
    token = out["link"].split("#", 1)[1]
    assert (await client.post("/auth/password-links/check", json={"token": token})).status_code == 200

    # Try again: a new link, mailed; the copied one stops working
    FAIL["with"] = None
    uid = out["user_id"]
    retry = await client.post(f"/admin/users/{uid}/password-link", headers=admin, json={"purpose": "welcome"})
    assert retry.status_code == 200 and retry.json()["emailed"] is True and retry.json()["link"] is None
    assert (await client.post("/auth/password-links/check", json={"token": token})).status_code == 410
    assert (await client.post("/auth/password-links/check", json={"token": token_of(SENT[-1])})).status_code == 200


@pytest.mark.parametrize("error, reason", [
    (smtplib.SMTPAuthenticationError(535, b"x"), "The mail server refused the login"),
    (ConnectionRefusedError(), "Could not reach the mail server"),
    (TimeoutError(), "Could not reach the mail server"),
    (smtplib.SMTPDataError(554, b"spam"), "The mail server answered 554"),
])
async def test_failure_reasons_hold_no_server_text(client, admin, mail_on, error, reason):
    FAIL["with"] = error
    out = (await approve(client, admin)).json()
    assert out["email_error"] == reason


async def test_send_again_cancels_the_earlier_link(client, session, admin, mail_on):
    await approve(client, admin)
    first = token_of(SENT[-1])
    users = (await client.get("/admin/users", headers=admin)).json()
    asha = next(u for u in users if u["username"] == "asha.rao")
    (pending_link,) = (await client.get("/admin/users/links", headers=admin)).json()
    assert pending_link["user_id"] == asha["id"] and pending_link["purpose"] == "welcome"

    again = await client.post(f"/admin/users/{asha['id']}/password-link", headers=admin, json={})
    assert again.status_code == 200 and again.json()["purpose"] == "welcome"  # kept from the pending link
    assert len(SENT) == 2
    assert (await client.post("/auth/password-links/check", json={"token": first})).status_code == 410
    assert (await client.post("/auth/password-links/check", json={"token": token_of(SENT[-1])})).status_code == 200
    assert (await session.execute(select(func.count()).select_from(PasswordLink))).scalar_one() == 1


async def test_send_again_needs_an_address_and_an_enabled_account(client, session, admin, mail_on):
    plain = await make_user(session, "noaddr")
    r = await client.post(f"/admin/users/{plain.id}/password-link", headers=admin, json={})
    assert r.status_code == 409 and not SENT
    gone = await make_user(session, "gone", email="gone@example.com")
    await client.patch(f"/admin/users/{gone.id}", headers=admin, json={"disabled": True})
    assert (await client.post(f"/admin/users/{gone.id}/password-link", headers=admin, json={})).status_code == 409
    assert (await client.post("/admin/users/00000000-0000-4000-8000-000000000000/password-link", headers=admin, json={})).status_code == 404


async def test_reset_link_makes_a_new_mail_key(client, session, admin, mail_on):
    user = await make_user(session, "meera", email="meera@example.com")
    old_key = user.mail_key_id
    await forgot(client, "meera")
    (req,) = await pending(client, admin)
    assert req["can_email"] is True
    resp = await client.post(f"/admin/users/requests/{req['id']}/reset-password", headers=admin, json={"send_email": True})
    out = resp.json()
    assert (out["password"], out["emailed"], out["purpose"]) == (None, True, "reset")
    body = text_of(SENT[-1])
    assert "permanently locks" in body and SENT[-1]["Subject"] == "Reset your Paisa password"
    # the reset already ended the old sessions and the old password
    assert (await client.post("/auth/login", json={"username": "meera", "password": USER_PW})).status_code == 401
    signed = await use_link(client, token_of(SENT[-1]))
    assert signed.status_code == 200
    session.expire_all()
    fresh = (await session.execute(select(User).where(User.username == "meera"))).scalar_one()
    assert fresh.mail_key_id != old_key and str(fresh.mail_key_id) == signed.json()["mail_key"]["key_id"]
    assert fresh.must_change_password is False


async def test_admin_reset_on_a_user_by_email_or_password(client, session, admin, mail_on):
    user = await make_user(session, "ravi", email="ravi@example.com")
    r = await client.post(f"/admin/users/{user.id}/reset-password", headers=admin, json={"send_email": True})
    assert r.status_code == 200 and r.json()["emailed"] is True and r.json()["username"] == "ravi"
    assert len(SENT) == 1 and (await client.get("/admin/users", headers=admin)).status_code == 200
    # a password, as before
    r = await client.post(f"/admin/users/{user.id}/reset-password", headers=admin, json={"password": "temp-pass-12"})
    assert r.status_code == 200 and r.json()["emailed"] is False and len(SENT) == 1
    assert (await login(client, "ravi", "temp-pass-12"))["user"]["must_change_password"] is True
    for body in ({}, {"password": "temp-pass-12", "send_email": True}):
        assert (await client.post(f"/admin/users/{user.id}/reset-password", headers=admin, json=body)).status_code == 422
    plain = await make_user(session, "noaddr2")
    r = await client.post(f"/admin/users/{plain.id}/reset-password", headers=admin, json={"send_email": True})
    assert r.status_code == 409 and len(SENT) == 1
    # the password was not changed by the refused reset
    assert (await login(client, "noaddr2", USER_PW))["user"]["username"] == "noaddr2"


async def test_request_reset_without_an_address_is_refused_and_stays_pending(client, session, admin, mail_on):
    await make_user(session, "noaddr3")
    await forgot(client, "noaddr3")
    (req,) = await pending(client, admin)
    assert req["can_email"] is False
    r = await client.post(f"/admin/users/requests/{req['id']}/reset-password", headers=admin, json={"send_email": True})
    assert r.status_code == 409 and len(await pending(client, admin)) == 1
    assert (await login(client, "noaddr3", USER_PW))["user"]["username"] == "noaddr3"


async def test_messages_hold_nothing_but_name_link_and_what_happened(client, session, admin, mail_on):
    await approve(client, admin)
    user = await make_user(session, "amt", email="amt@example.com")
    await client.post(f"/admin/users/{user.id}/reset-password", headers=admin, json={"send_email": True})
    for msg in SENT:
        text = text_of(msg)
        html = msg.get_body(preferencelist=("html",)).get_content()
        for forbidden in ("₹", "Rs", "$", "balance", "UPI", "HDFC", USER_PW, ADMIN_PW):
            assert forbidden not in text and forbidden not in html


async def test_old_links_are_deleted_after_a_week(client, session, admin, mail_on):
    await approve(client, admin)
    row = (await session.execute(select(PasswordLink))).scalar_one()
    assert await links.delete_old(session) == 0
    await session.execute(update(PasswordLink).values(expires_at=datetime.now(timezone.utc) - timedelta(days=8)))
    await session.commit()
    assert await links.delete_old(session) == 1
    # a link used a week ago goes too; a recent used one stays
    token, link = await links.create(session, await session.get(User, row.user_id), "reset", None)
    link.used_at = datetime.now(timezone.utc) - timedelta(days=1)
    await session.commit()
    assert await links.delete_old(session) == 0
    link.used_at = datetime.now(timezone.utc) - timedelta(days=8)
    await session.commit()
    assert await links.delete_old(session) == 1


async def test_wrong_tokens_are_rate_limited_but_not_logins(client, admin, mail_on):
    for _ in range(ratelimit.MAX_FAILURES):
        assert (await client.post("/auth/password-links/check", json={"token": "wrong"})).status_code == 410
    blocked = await client.post("/auth/password-links/check", json={"token": "wrong"})
    assert blocked.status_code == 429 and "Retry-After" in blocked.headers
    assert (await client.post("/auth/login", json={"username": "boss", "password": ADMIN_PW})).status_code == 200


async def test_disabled_account_link_is_gone(client, session, admin, mail_on):
    resp = (await approve(client, admin)).json()
    token = token_of(SENT[-1])
    await client.patch(f"/admin/users/{resp['user_id']}", headers=admin, json={"disabled": True})
    assert (await use_link(client, token)).status_code == 410


# --- new sign-in alert -----------------------------------------------------------


SAFARI = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"


async def sign_in(client, device, username="dev", agent=SAFARI):
    return await client.post(
        "/auth/login", json={"username": username, "password": USER_PW, "device_id": device}, headers={"User-Agent": agent}
    )


async def test_new_device_alerts_after_the_first(client, session, mail_on):
    await make_user(session, "dev", email="dev@example.com")
    assert (await sign_in(client, "device-one")).status_code == 200
    assert SENT == []  # the first device never alerts
    assert (await sign_in(client, "device-one")).status_code == 200
    assert SENT == []  # the same device again
    assert (await sign_in(client, "device-two")).status_code == 200
    (msg,) = SENT
    assert msg["To"] == "dev@example.com" and msg["Subject"] == "New sign-in to Paisa"
    body = text_of(msg)
    assert "Safari on iPhone" in body and "(IST)" in body and "change your password in Settings" in body
    assert "127.0.0.1" not in body and "testclient" not in body
    # within 10 minutes a third device sends nothing more
    assert (await sign_in(client, "device-three")).status_code == 200
    assert len(SENT) == 1
    # after 10 minutes it does
    await session.execute(update(KnownDevice).values(alerted_at=datetime.now(timezone.utc) - timedelta(minutes=11)))
    await session.commit()
    assert (await sign_in(client, "device-four")).status_code == 200
    assert len(SENT) == 2


async def test_alert_needs_an_address_and_a_device_id(client, session, mail_on):
    await make_user(session, "dev")  # no address
    await sign_in(client, "a")
    await sign_in(client, "b")
    assert SENT == []
    assert (await session.execute(select(func.count()).select_from(KnownDevice))).scalar_one() == 2
    await make_user(session, "dev2", email="dev2@example.com")
    for _ in range(2):
        r = await client.post("/auth/login", json={"username": "dev2", "password": USER_PW})
        assert r.status_code == 200
    assert SENT == []  # no device id: nothing is recorded


async def test_devices_are_per_user_and_stored_hashed(client, session, mail_on):
    await make_user(session, "dev", email="dev@example.com")
    await make_user(session, "dev3", email="dev3@example.com")
    await sign_in(client, "shared-browser")
    await sign_in(client, "shared-browser", username="dev3")
    assert SENT == []  # a first device for each user
    rows = (await session.execute(select(KnownDevice))).scalars().all()
    assert len(rows) == 2 and rows[0].device_hash != rows[1].device_hash
    assert all("shared-browser" not in r.device_hash and len(r.device_hash) == 64 for r in rows)
    assert all(r.user_agent == SAFARI[:200] for r in rows)


async def test_user_agent_is_trimmed(client, session, mail_on):
    await make_user(session, "dev", email="dev@example.com")
    await sign_in(client, "x", agent="Safari/" + "a" * 500)
    (row,) = (await session.execute(select(KnownDevice))).scalars().all()
    assert len(row.user_agent) == 200


async def test_alert_failure_never_reaches_the_user(client, session, mail_on, caplog):
    await make_user(session, "dev", email="dev@example.com")
    await sign_in(client, "one")
    FAIL["with"] = ConnectionRefusedError()
    caplog.set_level(logging.WARNING)
    resp = await sign_in(client, "two")
    assert resp.status_code == 200 and "access_token" in resp.json()
    assert "new sign-in alert not sent" in caplog.text
    assert "dev@example.com" not in caplog.text and SMTP_SECRET not in caplog.text


async def test_set_password_link_sign_in_never_alerts_and_remembers_the_device(client, session, admin, mail_on):
    await approve(client, admin, email="fresh@example.com", name="Fresh One")
    token = token_of(SENT[-1])
    SENT.clear()
    assert (await use_link(client, token, device_id="phone")).status_code == 200
    assert SENT == []
    assert (await session.execute(select(func.count()).select_from(KnownDevice))).scalar_one() == 1
    login_body = {"username": "fresh", "password": "brand-new-pw1"}
    # the same browser is known; another one is new and alerts
    await client.post("/auth/login", json={**login_body, "device_id": "phone"})
    assert SENT == []
    await client.post("/auth/login", json={**login_body, "device_id": "laptop"})
    assert len(SENT) == 1


def test_describe_agent():
    d = devices.describe_agent
    assert d(SAFARI) == "Safari on iPhone"
    assert d("Mozilla/5.0 (Windows NT 10.0) Chrome/120.0 Safari/537.36 Edg/120.0") == "Edge on Windows"
    assert d("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/120.0 Safari/537.36") == "Chrome on Mac"
    assert d("Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0") == "Firefox on Linux"
    assert d("Mozilla/5.0 (Linux; Android 14) Chrome/120.0 Mobile Safari/537.36") == "Chrome on Android"
    assert d(None) == "A browser" and d("curl/8") == "A browser"


# --- review fixes ----------------------------------------------------------------


async def test_a_password_set_another_way_cancels_an_unused_link(client, session, admin, mail_on):
    out = (await approve(client, admin)).json()
    token = token_of(SENT[-1])
    r = await client.post(f"/admin/users/{out['user_id']}/reset-password", headers=admin, json={"password": "temp-pass-12"})
    assert r.status_code == 200
    assert (await client.post("/auth/password-links/check", json={"token": token})).status_code == 410

    # the user's own change does the same
    await approve(client, admin, email="second@example.com", name="Second One")
    token2 = token_of(SENT[-1])
    user = (await session.execute(select(User).where(User.email == "second@example.com"))).scalar_one()
    from app.auth import service as auth_service

    await auth_service.set_password(session, user, "own-new-pass1", must_change=False)
    await session.commit()
    assert (await client.post("/auth/password-links/check", json={"token": token2})).status_code == 410


async def test_concurrent_use_of_one_link_succeeds_once(client, admin, mail_on):
    import asyncio

    await approve(client, admin)
    token = token_of(SENT[-1])
    results = await asyncio.gather(*(use_link(client, token, f"racing-pass-{i}1") for i in range(4)))
    assert sorted(r.status_code for r in results) == [200, 410, 410, 410]


async def test_link_responses_are_not_cached(client, session, admin, mail_on):
    user = await make_user(session, "cachey", email="cachey@example.com")
    r = await client.post(f"/admin/users/{user.id}/reset-password", headers=admin, json={"send_email": True})
    assert r.headers["Cache-Control"] == "no-store"
    r = await client.post(f"/admin/users/{user.id}/password-link", headers=admin, json={})
    assert r.headers["Cache-Control"] == "no-store"


def test_unknown_smtp_security_is_refused_at_startup():
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError):
        Settings(JWT_SECRET="x", SMTP_SECURITY="starttsl")


async def test_unencodable_header_is_a_failed_email_not_a_500(client, admin, mail_on):
    FAIL["with"] = UnicodeEncodeError("ascii", "x", 0, 1, "bad")
    resp = await approve(client, admin)
    assert resp.status_code == 200 and resp.json()["emailed"] is False
