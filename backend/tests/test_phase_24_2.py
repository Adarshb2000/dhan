"""Phase 24.2: passkeys. A software authenticator (a P-256 key made here) builds the attestation and assertion objects
the browser would, so the real py_webauthn verification runs. No browser, no network."""

import base64
import hashlib
import json
import os
import struct
import uuid
from datetime import datetime, timedelta, timezone

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import func, select, update

from app.auth import service
from app.config import settings
from app.models import KnownDevice, Passkey, User, WebauthnChallenge
from tests.test_phase_11 import ADMIN_PW, USER_PW, bearer, login, make_user
from tests.test_phase_24_1 import SENT, mail_on, text_of  # noqa: F401 - mail_on is a fixture

ORIGIN = "https://paisa.test"
RP_ID = "paisa.test"


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Authenticator:
    """Just enough of a WebAuthn authenticator: none attestation, ES256, user verification on."""

    def __init__(self, rp_id=RP_ID, origin=ORIGIN):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.rp_id, self.origin = rp_id, origin
        self.user_handle = b""

    def _cose(self) -> bytes:
        nums = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})

    def _client(self, kind, options, origin=None) -> bytes:
        return json.dumps({"type": kind, "challenge": options["challenge"], "origin": origin or self.origin}).encode()

    def create(self, options: dict, origin=None) -> dict:
        self.user_handle = unb64u(options["user"]["id"])
        auth = (
            hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x45]) + struct.pack(">I", 0)
            + b"\x00" * 16 + struct.pack(">H", len(self.cred_id)) + self.cred_id + self._cose()
        )
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {
            "id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
            "response": {
                "clientDataJSON": b64u(self._client("webauthn.create", options, origin)),
                "attestationObject": b64u(attestation), "transports": ["internal"],
            },
            "clientExtensionResults": {},
        }

    def get(self, options: dict, counter=1, origin=None, flags=0x05, handle=True) -> dict:
        client = self._client("webauthn.get", options, origin)
        auth = hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + struct.pack(">I", counter)
        signature = self.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
            "response": {
                "clientDataJSON": b64u(client), "authenticatorData": b64u(auth), "signature": b64u(signature),
                "userHandle": b64u(self.user_handle) if handle else None,
            },
            "clientExtensionResults": {},
        }


@pytest.fixture(autouse=True)
def _site(monkeypatch):
    monkeypatch.setattr(settings, "public_url", ORIGIN)


@pytest.fixture
async def user(client, session):
    await make_user(session, "asha", password=USER_PW, email="asha@example.com")
    return bearer((await login(client, "asha", USER_PW))["access_token"])


async def options(client, auth, password=USER_PW):
    resp = await client.post("/auth/passkeys/register/options", headers=auth, json={"password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def enrol(client, auth, authenticator=None, **extra):
    authenticator = authenticator or Authenticator()
    opts = await options(client, auth)
    resp = await client.post(
        "/auth/passkeys/register/verify", headers=auth, json={"credential": authenticator.create(opts["options"]), **extra}
    )
    assert resp.status_code == 201, resp.text
    return authenticator, resp.json(), opts


async def sign_in(client, authenticator, counter=1, **kw):
    opts = (await client.post("/auth/passkeys/login/options")).json()
    body = {"credential": authenticator.get(opts, counter=counter, **kw)}
    return await client.post("/auth/passkeys/login/verify", json=body), body


async def mail_key(client, auth):
    return (await client.get("/mail/key", headers=auth)).json()


# --- configuration ---------------------------------------------------------------


async def test_rp_id_must_be_the_host_or_a_parent(client, monkeypatch):
    monkeypatch.setattr(settings, "public_url", "https://paisa.232774.xyz")
    assert settings.passkey_rp_id == "paisa.232774.xyz"
    monkeypatch.setattr(settings, "webauthn_rp_id", "232774.xyz")
    assert settings.passkey_rp_id == "232774.xyz" and settings.passkey_origin == "https://paisa.232774.xyz"
    assert (await client.get("/auth/config")).json()["passkeys_enabled"] is True
    monkeypatch.setattr(settings, "webauthn_rp_id", "other.example")
    assert (await client.get("/auth/config")).json()["passkeys_enabled"] is False
    monkeypatch.setattr(settings, "webauthn_rp_id", "xyz232774.xyz")  # a suffix of the text, not a parent domain
    assert settings.passkeys_enabled is False


async def test_off_when_not_set_up(client, user, monkeypatch):
    monkeypatch.setattr(settings, "public_url", "")
    assert (await client.post("/auth/passkeys/login/options")).status_code == 404
    assert (await client.post("/auth/passkeys/register/options", headers=user, json={"password": USER_PW})).status_code == 404


# --- registration and sign-in ---------------------------------------------------


async def test_register_needs_the_password(client, user):
    resp = await client.post("/auth/passkeys/register/options", headers=user, json={"password": "wrong-password"})
    assert resp.status_code == 403
    assert (await client.post("/auth/passkeys/register/options", json={"password": USER_PW})).status_code == 401


async def test_register_options_ask_for_a_resident_verified_key(client, user):
    opts = (await options(client, user))["options"]
    assert opts["rp"]["id"] == RP_ID
    assert opts["authenticatorSelection"]["residentKey"] == "required"
    assert opts["authenticatorSelection"]["userVerification"] == "required"


async def test_register_then_sign_in(client, session, user):
    authenticator, created, opts = await enrol(client, user, name="  My phone ")
    assert created["name"] == "My phone" and created["opens_inbox"] is False
    assert opts["prf_salt"] and len(base64.b64decode(opts["prf_salt"])) == 32
    listed = (await client.get("/auth/passkeys", headers=user)).json()
    assert [p["name"] for p in listed] == ["My phone"] and listed[0]["last_used_at"] is None
    resp, _ = await sign_in(client, authenticator)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["user"]["username"] == "asha" and body["passkey"]["id"] == created["id"]
    assert body["passkey"]["mail_key_wrapped"] is None and body["passkey"]["prf_salt"] == opts["prf_salt"]
    me = await client.get("/auth/me", headers=bearer(body["access_token"]))
    assert me.status_code == 200
    assert (await client.get("/auth/passkeys", headers=user)).json()[0]["last_used_at"] is not None


async def test_default_name_from_the_user_agent(client, user):
    opts = await options(client, user)
    a = Authenticator()
    resp = await client.post(
        "/auth/passkeys/register/verify",
        headers={**user, "user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit Safari/604.1"},
        json={"credential": a.create(opts["options"])},
    )
    assert resp.json()["name"] == "iPhone"


async def test_wrong_origin_or_rp_id_is_refused(client, session, user):
    opts = await options(client, user)
    bad = Authenticator(origin="https://evil.test")
    assert (await client.post("/auth/passkeys/register/verify", headers=user, json={"credential": bad.create(opts["options"])})).status_code == 400
    opts = await options(client, user)
    bad = Authenticator(rp_id="evil.test")
    assert (await client.post("/auth/passkeys/register/verify", headers=user, json={"credential": bad.create(opts["options"])})).status_code == 400
    assert (await session.execute(select(func.count()).select_from(Passkey))).scalar_one() == 0
    good, _, _ = await enrol(client, user)
    wrong_origin = Authenticator(origin="https://evil.test")
    wrong_origin.key, wrong_origin.cred_id = good.key, good.cred_id
    resp, _ = await sign_in(client, wrong_origin)
    assert resp.status_code == 401
    wrong_rp = Authenticator(rp_id="evil.test")
    wrong_rp.key, wrong_rp.cred_id = good.key, good.cred_id
    assert (await sign_in(client, wrong_rp))[0].status_code == 401
    assert (await sign_in(client, good))[0].status_code == 200


async def test_user_verification_is_required(client, user):
    a, _, _ = await enrol(client, user)
    resp, _ = await sign_in(client, a, flags=0x01)  # user present, not verified
    assert resp.status_code == 401


async def test_unknown_credential_and_garbage(client, user):
    stranger = Authenticator()
    assert (await sign_in(client, stranger))[0].status_code == 401
    opts = (await client.post("/auth/passkeys/login/options")).json()
    assert (await client.post("/auth/passkeys/login/verify", json={"credential": {"id": "x"}})).status_code == 401
    assert (await client.post("/auth/passkeys/login/verify", json={"credential": {"rawId": 5, "response": {}}})).status_code == 401
    assert opts["challenge"]


# --- challenges ----------------------------------------------------------------


async def test_a_challenge_works_once(client, session, user):
    a, _, _ = await enrol(client, user)
    resp, body = await sign_in(client, a, counter=1)
    assert resp.status_code == 200
    again = await client.post("/auth/passkeys/login/verify", json=body)  # the very same assertion
    assert again.status_code == 401
    assert (await session.execute(select(func.count()).select_from(WebauthnChallenge))).scalar_one() == 0


async def test_an_expired_challenge_is_refused(client, session, user):
    a, _, _ = await enrol(client, user)
    opts = (await client.post("/auth/passkeys/login/options")).json()
    await session.execute(update(WebauthnChallenge).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    await session.commit()
    assert (await client.post("/auth/passkeys/login/verify", json={"credential": a.get(opts)})).status_code == 401
    # registration too
    opts = await options(client, user)
    await session.execute(update(WebauthnChallenge).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    await session.commit()
    resp = await client.post("/auth/passkeys/register/verify", headers=user, json={"credential": Authenticator().create(opts["options"])})
    assert resp.status_code == 400
    # an expired row is swept when the next one is made
    await client.post("/auth/passkeys/login/options")
    assert (await session.execute(select(func.count()).select_from(WebauthnChallenge))).scalar_one() == 1


async def test_a_challenge_lasts_five_minutes(client, session, user):
    await client.post("/auth/passkeys/login/options")
    row = (await session.execute(select(WebauthnChallenge))).scalar_one()
    left = row.expires_at - datetime.now(timezone.utc)
    assert timedelta(minutes=4, seconds=50) < left <= timedelta(minutes=5)


async def test_a_registration_challenge_is_for_its_user_and_its_kind(client, session, user):
    await make_user(session, "other", password=USER_PW)
    other = bearer((await login(client, "other", USER_PW))["access_token"])
    opts = await options(client, user)
    stolen = await client.post("/auth/passkeys/register/verify", headers=other, json={"credential": Authenticator().create(opts["options"])})
    assert stolen.status_code == 400
    # a sign-in challenge cannot register, and a registration challenge cannot sign in
    login_opts = (await client.post("/auth/passkeys/login/options")).json()
    assert (await client.post("/auth/passkeys/register/verify", headers=user, json={"credential": Authenticator().create({**login_opts, "user": opts["options"]["user"]})})).status_code == 400
    a, _, _ = await enrol(client, user)
    reg = await options(client, user)
    assert (await client.post("/auth/passkeys/login/verify", json={"credential": a.get(reg["options"])})).status_code == 401


async def test_challenges_live_in_the_database(client, session, user):
    """Another worker (another session) finds the challenge this one made."""
    await client.post("/auth/passkeys/login/options")
    row = (await session.execute(select(WebauthnChallenge))).scalar_one()
    assert row.kind == "login" and len(bytes(row.challenge)) >= 16


# --- counter, disabled user ------------------------------------------------------


async def test_a_counter_that_goes_back_is_refused(client, session, user):
    a, _, _ = await enrol(client, user)
    assert (await sign_in(client, a, counter=5))[0].status_code == 200
    assert (await sign_in(client, a, counter=3))[0].status_code == 401  # backwards: a cloned authenticator
    assert (await sign_in(client, a, counter=5))[0].status_code == 401  # no change is a replay too
    count = (await session.execute(select(Passkey.sign_count))).scalar_one()
    assert count == 5
    assert (await sign_in(client, a, counter=6))[0].status_code == 200


async def test_a_counter_of_zero_is_fine(client, user):
    """Synced passkeys (iCloud, Google) always report 0."""
    a, _, _ = await enrol(client, user)
    assert (await sign_in(client, a, counter=0))[0].status_code == 200
    assert (await sign_in(client, a, counter=0))[0].status_code == 200


async def test_a_disabled_user_cannot_sign_in(client, session, user):
    a, _, _ = await enrol(client, user)
    await session.execute(update(User).where(User.username == "asha").values(disabled_at=func.now()))
    await session.commit()
    resp, _ = await sign_in(client, a)
    assert resp.status_code == 401 and "access_token" not in resp.text


async def test_failures_are_rate_limited(client, user):
    stranger = Authenticator()
    for _ in range(10):
        assert (await sign_in(client, stranger))[0].status_code == 401
    assert (await sign_in(client, stranger))[0].status_code == 429
    # a login's own counter is separate
    assert (await client.post("/auth/login", json={"username": "asha", "password": USER_PW})).status_code == 200


async def test_must_change_password_is_reported(client, session):
    await make_user(session, "newbie", password=USER_PW, must_change=True)
    auth = bearer((await login(client, "newbie", USER_PW))["access_token"])
    # a user who must still change the password cannot register (get_active_user)
    assert (await client.post("/auth/passkeys/register/options", headers=auth, json={"password": USER_PW})).status_code == 403


async def test_a_user_handle_that_is_not_the_owner_is_refused(client, session, user):
    a, _, _ = await enrol(client, user)
    resp, _ = await sign_in(client, a)
    assert resp.status_code == 200
    a.user_handle = uuid.uuid4().bytes
    assert (await sign_in(client, a, counter=2))[0].status_code == 401


# --- rename, delete ---------------------------------------------------------------


async def test_rename_and_delete(client, session, user):
    a, created, _ = await enrol(client, user)
    pid = created["id"]
    renamed = await client.patch(f"/auth/passkeys/{pid}", headers=user, json={"name": "Work laptop"})
    assert renamed.json()["name"] == "Work laptop"
    assert (await client.patch(f"/auth/passkeys/{pid}", headers=user, json={"name": "   "})).status_code == 422
    # deleting needs the password
    assert (await client.request("DELETE", f"/auth/passkeys/{pid}", headers=user, json={"password": "nope-nope-1"})).status_code == 403
    assert (await client.request("DELETE", f"/auth/passkeys/{pid}", headers=user, json={})).status_code == 422
    assert len((await client.get("/auth/passkeys", headers=user)).json()) == 1
    assert (await client.request("DELETE", f"/auth/passkeys/{pid}", headers=user, json={"password": USER_PW})).status_code == 204
    assert (await client.get("/auth/passkeys", headers=user)).json() == []
    assert (await sign_in(client, a))[0].status_code == 401


async def test_nobody_touches_another_users_passkey(client, session, user):
    _, created, _ = await enrol(client, user)
    await make_user(session, "other", password=USER_PW)
    other = bearer((await login(client, "other", USER_PW))["access_token"])
    pid = created["id"]
    assert (await client.patch(f"/auth/passkeys/{pid}", headers=other, json={"name": "mine"})).status_code == 404
    assert (await client.request("DELETE", f"/auth/passkeys/{pid}", headers=other, json={"password": USER_PW})).status_code == 404
    assert (await client.put(f"/auth/passkeys/{pid}/wrap", headers=other, json={"mail_key_id": str(uuid.uuid4()), "mail_key_wrapped": "AAAA"})).status_code == 404
    assert (await client.get("/auth/passkeys", headers=other)).json() == []


async def test_the_same_credential_twice_is_refused(client, user):
    a, _, _ = await enrol(client, user)
    opts = await options(client, user)
    resp = await client.post("/auth/passkeys/register/verify", headers=user, json={"credential": a.create(opts["options"])})
    assert resp.status_code == 400
    # a browser is told not to offer an authenticator that already has one
    again = await options(client, user)
    assert len(again["options"]["excludeCredentials"]) == 1


async def test_passkeys_survive_a_password_change_and_a_reset(client, session, user):
    a, _, _ = await enrol(client, user)
    changed = await client.post(
        "/auth/change-credentials", headers=user, json={"current_password": USER_PW, "new_password": "another-pw-9"}
    )
    assert changed.status_code == 200
    assert (await sign_in(client, a, counter=1))[0].status_code == 200
    u = (await session.execute(select(User).where(User.username == "asha"))).scalar_one()
    await service.set_password(session, u, "reset-by-admin-1", must_change=True)
    await session.commit()
    assert (await sign_in(client, a, counter=2))[0].status_code == 200


# --- the stored wrap --------------------------------------------------------------


WRAP = base64.b64encode(os.urandom(12 + 48 + 16)).decode()


async def test_the_wrap_is_stored_and_returned_at_sign_in(client, session, user):
    key = await mail_key(client, user)
    a, created, opts = await enrol(client, user, mail_key_id=key["key_id"], mail_key_wrapped=WRAP)
    assert created["opens_inbox"] is True
    resp, _ = await sign_in(client, a)
    passkey = resp.json()["passkey"]
    assert passkey["mail_key_wrapped"] == WRAP and passkey["mail_key_id"] == key["key_id"] and passkey["prf_salt"] == opts["prf_salt"]
    assert (await client.get("/auth/passkeys", headers=user)).json()[0]["opens_inbox"] is True


async def test_a_wrap_for_another_key_is_not_stored(client, user):
    _, created, _ = await enrol(client, user, mail_key_id=str(uuid.uuid4()), mail_key_wrapped=WRAP)
    assert created["opens_inbox"] is False
    half = await client.post("/auth/passkeys/register/verify", headers=user, json={"credential": {}, "mail_key_wrapped": WRAP})
    assert half.status_code == 422


async def test_the_wrap_survives_a_password_change(client, session, user):
    """Changing the password re-wraps the same key (same key id): the passkey still opens the Inbox."""
    key = await mail_key(client, user)
    a, _, _ = await enrol(client, user, mail_key_id=key["key_id"], mail_key_wrapped=WRAP)
    await client.post("/auth/change-credentials", headers=user, json={"current_password": USER_PW, "new_password": "another-pw-9"})
    resp, _ = await sign_in(client, a)
    assert resp.json()["passkey"]["mail_key_wrapped"] == WRAP


async def test_the_wrap_is_cleared_when_the_mail_key_changes(client, session, user):
    key = await mail_key(client, user)
    a, created, _ = await enrol(client, user, mail_key_id=key["key_id"], mail_key_wrapped=WRAP)
    u = (await session.execute(select(User).where(User.username == "asha"))).scalar_one()
    await service.set_password(session, u, "reset-by-admin-1", must_change=True)  # no old password: a NEW key
    await session.commit()
    row = (await session.execute(select(Passkey))).scalar_one()
    assert row.mail_key_wrapped is None and row.mail_key_id is None
    resp, _ = await sign_in(client, a)
    assert resp.status_code == 200 and resp.json()["passkey"]["mail_key_wrapped"] is None
    assert resp.json()["user"]["must_change_password"] is True


async def test_a_stale_wrap_is_never_returned_even_if_nothing_cleared_it(client, session, user):
    """A new key made some other way: the sign-in itself drops the wrap."""
    key = await mail_key(client, user)
    a, _, _ = await enrol(client, user, mail_key_id=key["key_id"], mail_key_wrapped=WRAP)
    await session.execute(update(User).where(User.username == "asha").values(mail_key_id=uuid.uuid4()))
    await session.commit()
    resp, _ = await sign_in(client, a)
    assert resp.json()["passkey"]["mail_key_wrapped"] is None
    assert (await session.execute(select(Passkey.mail_key_wrapped))).scalar_one() is None


async def test_rewrap_after_the_password_unlock(client, session, user):
    a, created, _ = await enrol(client, user)
    key = await mail_key(client, user)
    pid = created["id"]
    stale = await client.put(f"/auth/passkeys/{pid}/wrap", headers=user, json={"mail_key_id": str(uuid.uuid4()), "mail_key_wrapped": WRAP})
    assert stale.status_code == 409
    ok = await client.put(f"/auth/passkeys/{pid}/wrap", headers=user, json={"mail_key_id": key["key_id"], "mail_key_wrapped": WRAP})
    assert ok.status_code == 200 and ok.json()["opens_inbox"] is True
    resp, _ = await sign_in(client, a)
    assert resp.json()["passkey"]["mail_key_wrapped"] == WRAP


# --- email ------------------------------------------------------------------------


async def test_adding_a_passkey_sends_an_email_when_email_is_on(client, session, user, mail_on):
    SENT.clear()
    await enrol(client, user, name="Work laptop")
    assert len(SENT) == 1
    msg = SENT[0]
    assert msg["To"] == "asha@example.com" and "passkey" in msg["Subject"].lower()
    body = text_of(msg)
    assert "Work laptop" in body and USER_PW not in body


async def test_no_email_when_email_is_off(client, user):
    SENT.clear()
    await enrol(client, user)
    assert SENT == []


async def test_passkey_sign_in_uses_the_new_sign_in_alert(client, session, user, mail_on, monkeypatch):
    await client.post("/auth/login", json={"username": "asha", "password": USER_PW, "device_id": "laptop-1"})
    a, _, _ = await enrol(client, user)
    SENT.clear()
    opts = (await client.post("/auth/passkeys/login/options")).json()
    resp = await client.post(
        "/auth/passkeys/login/verify", json={"credential": a.get(opts, counter=1), "device_id": "laptop-1"}
    )
    assert resp.status_code == 200 and SENT == []  # a known device
    opts = (await client.post("/auth/passkeys/login/options")).json()
    resp = await client.post(
        "/auth/passkeys/login/verify", json={"credential": a.get(opts, counter=2), "device_id": "phone-2"},
        headers={"user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit Version/17 Safari/604.1"},
    )
    assert resp.status_code == 200
    assert len(SENT) == 1 and "New sign-in" in SENT[0]["Subject"] and "Safari on iPhone" in text_of(SENT[0])
    assert (await session.execute(select(func.count()).select_from(KnownDevice))).scalar_one() == 2


# --- review fixes ----------------------------------------------------------------


async def test_expired_challenges_do_not_fill_the_cap(client, session, monkeypatch):
    from app.auth import passkeys

    monkeypatch.setattr(passkeys, "MAX_WAITING_LOGIN", 3)
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    for _ in range(5):
        session.add(WebauthnChallenge(challenge=os.urandom(32), kind="login", expires_at=past))
    await session.commit()
    assert (await client.post("/auth/passkeys/login/options")).status_code == 200
    # live ones still count
    for _ in range(2):
        assert (await client.post("/auth/passkeys/login/options")).status_code == 200
    assert (await client.post("/auth/passkeys/login/options")).status_code == 429


async def test_login_options_is_limited_per_ip(client, monkeypatch):
    from app.auth import passkey_router

    monkeypatch.setattr(passkey_router, "OPTIONS_PER_WINDOW", 4)
    for _ in range(4):
        assert (await client.post("/auth/passkeys/login/options")).status_code == 200
    resp = await client.post("/auth/passkeys/login/options")
    assert resp.status_code == 429 and "Retry-After" in resp.headers
    # the password login's own counter is separate
    assert (await client.post("/auth/login", json={"username": "nobody", "password": "x"})).status_code == 401


async def test_a_missing_user_handle_is_refused(client, user):
    a, _, _ = await enrol(client, user)
    resp, _ = await sign_in(client, a, handle=False)
    assert resp.status_code == 401
    assert (await sign_in(client, a, counter=2))[0].status_code == 200


def test_origin_is_normalised(monkeypatch):
    cases = {
        "https://PAISA.Test": "https://paisa.test",
        "https://paisa.test:443/": "https://paisa.test",
        "https://paisa.test:8443/app": "https://paisa.test:8443",
        "https://user:pw@paisa.test": "https://paisa.test",
        "http://localhost:3426": "http://localhost:3426",
        "http://localhost:80": "http://localhost",
        "": "",
    }
    for url, origin in cases.items():
        monkeypatch.setattr(settings, "public_url", url)
        assert settings.passkey_origin == origin, url
    monkeypatch.setattr(settings, "public_url", "https://PAISA.Test")
    assert settings.passkey_rp_id == "paisa.test"
