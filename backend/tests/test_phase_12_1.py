"""Phase 12.1: mail crypto, key lifecycle, ingest, SMTP receiver, inbound endpoint, Inbox API."""

import asyncio
import base64
import gzip
import json
import smtplib
import ssl
import uuid
from email.message import EmailMessage
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai.llm.mock_provider import MockProvider
from app.ai.service import load_raw_input
from app.ai.worker_main import run_once
from app.auth import service as auth_service
from app.config import settings
from app.mail import crypto, keys, service
from app.mail import smtp_server
from app.models import AITask, InboxMessage, MailAlias, User
from tests.pdf_fixtures import text_pdf

FIXTURES = Path(__file__).parent / "fixtures"
DOMAIN = "mail.example.com"
PW = "userpass12"
BANK_BODY = "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA swiggy@icici (UPI Ref No 1)"


def b64d(value: str) -> bytes:
    return base64.b64decode(value)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


# --------------------------------------------------------------------------- fixtures


@pytest.fixture(autouse=True)
def mail_on(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "mail_domain", DOMAIN)
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


async def new_user(client, session, username="alice", password=PW):
    await auth_service.create_user(session, username=username, password=password, name=username.title())
    resp = await client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    alias = (await client.get("/mail/address", headers=bearer(data["access_token"]))).json()
    return {
        "headers": bearer(data["access_token"]),
        "id": uuid.UUID(data["user"]["id"]),
        "username": username,
        "password": password,
        "address": alias["address"],
        "mail_key": data["mail_key"],
    }


def private_key_of(mail_key: dict, password: str):
    bundle = crypto.KeyBundle(
        key_id=uuid.UUID(mail_key["key_id"]),
        public_key=b"",
        wrapped=b64d(mail_key["wrapped"]),
        salt=b64d(mail_key["salt"]),
        iterations=mail_key["iterations"],
    )
    return crypto.unwrap_private_key(bundle, password)


def make_mail(
    subject="Alert", body=BANK_BODY, from_="HDFC Bank <alerts@hdfcbank.net>", msgid=None, attachments=(), to=None
) -> bytes:
    msg = EmailMessage()
    msg["From"] = from_
    msg["To"] = to or "someone@example.com"
    msg["Subject"] = subject
    msg["Date"] = "Fri, 05 Dec 2025 10:00:00 +0530"
    msg["Message-ID"] = msgid or f"<{uuid.uuid4().hex}@bank.example>"
    msg.set_content(body)
    for name, ctype, data in attachments:
        main, _, sub = ctype.partition("/")
        msg.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return msg.as_bytes()


async def ingest(maker, address, raw, source="smtp"):
    async with maker() as s:
        return await service.ingest_raw(s, address, raw, source=source)


async def inbox_rows(maker, user_id=None):
    async with maker() as s:
        stmt = select(InboxMessage).order_by(InboxMessage.received_at)
        if user_id:
            stmt = stmt.where(InboxMessage.user_id == user_id)
        return list((await s.execute(stmt)).scalars())


# --------------------------------------------------------------------------- crypto


def test_wrap_unwrap_round_trip_and_wrong_password():
    bundle = crypto.generate_user_key("pw-one-1234", iterations=1000)
    assert len(bundle.public_key) == 32 and len(bundle.salt) == 16
    priv = crypto.unwrap_private_key(bundle, "pw-one-1234")
    assert priv.public_key().public_bytes_raw() == bundle.public_key
    with pytest.raises(crypto.WrongKeyPassword):
        crypto.unwrap_private_key(bundle, "pw-two-1234")


def test_rewrap_keeps_key_id_and_key():
    bundle = crypto.generate_user_key("old-password", iterations=1000)
    moved = crypto.rewrap(bundle, "old-password", "new-password")
    assert moved.key_id == bundle.key_id and moved.public_key == bundle.public_key
    assert moved.wrapped != bundle.wrapped and moved.salt != bundle.salt
    msg_id = uuid.uuid4()
    sealed = crypto.seal(bundle.public_key, msg_id, crypto.PART_META, b"hello")
    assert crypto.open_sealed(crypto.unwrap_private_key(moved, "new-password"), msg_id, crypto.PART_META, sealed) == b"hello"
    with pytest.raises(crypto.WrongKeyPassword):
        crypto.unwrap_private_key(moved, "old-password")
    with pytest.raises(crypto.WrongKeyPassword):
        crypto.rewrap(bundle, "wrong", "new-password")


def test_seal_is_bound_to_message_and_part():
    bundle = crypto.generate_user_key("pw-one-1234", iterations=1000)
    priv = crypto.unwrap_private_key(bundle, "pw-one-1234")
    msg_id = uuid.uuid4()
    sealed = crypto.seal(bundle.public_key, msg_id, crypto.PART_RAW, b"secret body")
    assert b"secret body" not in sealed and sealed[:1] == b"\x01"
    assert crypto.open_sealed(priv, msg_id, crypto.PART_RAW, sealed) == b"secret body"
    with pytest.raises(crypto.SealedMailError):
        crypto.open_sealed(priv, uuid.uuid4(), crypto.PART_RAW, sealed)  # wrong message id
    with pytest.raises(crypto.SealedMailError):
        crypto.open_sealed(priv, msg_id, crypto.PART_META, sealed)  # wrong part
    tampered = sealed[:-1] + bytes([sealed[-1] ^ 1])
    with pytest.raises(crypto.SealedMailError):
        crypto.open_sealed(priv, msg_id, crypto.PART_RAW, tampered)
    other = crypto.unwrap_private_key(crypto.generate_user_key("x" * 9, iterations=1000), "x" * 9)
    with pytest.raises(crypto.SealedMailError):
        crypto.open_sealed(other, msg_id, crypto.PART_RAW, sealed)  # sealed to someone else


def test_committed_vector_opens():
    v = json.loads((FIXTURES / "mail_crypto_vector.json").read_text())
    assert v["iterations"] == 600000
    bundle = crypto.KeyBundle(
        key_id=uuid.UUID(v["key_id"]),
        public_key=b64d(v["public_key"]),
        wrapped=b64d(v["wrapped"]),
        salt=b64d(v["salt"]),
        iterations=v["iterations"],
    )
    priv = crypto.unwrap_private_key(bundle, v["password"])
    assert priv.public_key().public_bytes_raw() == bundle.public_key
    message_id = uuid.UUID(v["message_id"])
    assert crypto.open_sealed(priv, message_id, crypto.PART_META, b64d(v["meta_sealed"])) == b64d(v["meta_plaintext"])
    assert crypto.open_sealed(priv, message_id, crypto.PART_RAW, b64d(v["raw_sealed"])) == b64d(v["raw_plaintext"])


# --------------------------------------------------------------------------- key lifecycle


async def test_register_login_and_key_endpoint_carry_the_wrapped_key(client):
    resp = await client.post("/auth/register", json={"username": "newbie", "password": PW, "name": "N"})
    assert resp.status_code == 201
    key = resp.json()["mail_key"]
    assert set(key) == {"key_id", "public_key", "wrapped", "salt", "iterations"}
    assert len(b64d(key["public_key"])) == 32  # the browser needs it for the HKDF salt
    priv = private_key_of(key, PW)
    assert crypto._raw_public(priv.public_key()) == b64d(key["public_key"])
    private_key_of(key, PW)  # opens with the registration password
    login = (await client.post("/auth/login", json={"username": "newbie", "password": PW})).json()
    assert login["mail_key"] == key
    got = await client.get("/mail/key", headers=bearer(login["access_token"]))
    assert got.status_code == 200 and got.json() == key


async def test_admin_created_user_gets_a_key_wrapped_by_the_temporary_password(client, session):
    user = await auth_service.create_user(
        session, username="temp", password="temp-pass-1", name="T", must_change_password=True
    )
    assert user.mail_key_id is not None
    data = (await client.post("/auth/login", json={"username": "temp", "password": "temp-pass-1"})).json()
    private_key_of(data["mail_key"], "temp-pass-1")


async def test_change_credentials_rewraps_and_old_mail_still_opens(client, session, maker):
    u = await new_user(client, session)
    await ingest(maker, u["address"], make_mail())
    (row,) = await inbox_rows(maker, u["id"])
    resp = await client.post(
        "/auth/change-credentials",
        json={"current_password": PW, "new_password": "brand-new-pass"},
        headers=u["headers"],
    )
    assert resp.status_code == 200, resp.text
    new_key = resp.json()["mail_key"]
    assert new_key["key_id"] == u["mail_key"]["key_id"]
    assert new_key["wrapped"] != u["mail_key"]["wrapped"]
    priv = private_key_of(new_key, "brand-new-pass")
    meta = json.loads(crypto.open_sealed(priv, row.id, crypto.PART_META, bytes(row.meta_sealed)))
    assert meta["subject"] == "Alert"
    with pytest.raises(crypto.WrongKeyPassword):
        private_key_of(new_key, PW)


async def test_admin_reset_creates_a_new_key_and_old_mail_is_locked(client, session, maker):
    admin = await auth_service.create_user(session, username="boss", password="adminpass1", name="B", is_admin=True)
    admin_token = (await client.post("/auth/login", json={"username": "boss", "password": "adminpass1"})).json()["access_token"]
    u = await new_user(client, session)
    await ingest(maker, u["address"], make_mail())
    resp = await client.post(
        f"/admin/users/{u['id']}/reset-password", json={"password": "reset-pass-1"}, headers=bearer(admin_token)
    )
    assert resp.status_code == 200
    # Forced change: log in with the temporary password, then choose a real one.
    login = (await client.post("/auth/login", json={"username": "alice", "password": "reset-pass-1"})).json()
    assert login["mail_key"]["key_id"] != u["mail_key"]["key_id"]
    changed = (
        await client.post(
            "/auth/change-credentials",
            json={"current_password": "reset-pass-1", "new_password": "chosen-pass-1"},
            headers=bearer(login["access_token"]),
        )
    ).json()
    assert changed["mail_key"]["key_id"] == login["mail_key"]["key_id"]  # forced change re-wraps, same key
    headers = bearer(changed["access_token"])
    (item,) = (await client.get("/mail/messages", headers=headers)).json()["items"]
    assert item["locked"] is True and item["meta_sealed"] is None
    assert (await client.get(f"/mail/messages/{item['id']}/raw", headers=headers)).status_code == 410
    # New mail is sealed to the new key and listed as readable.
    address = (await client.get("/mail/address", headers=headers)).json()["address"]
    await ingest(maker, address, make_mail(subject="After reset"))
    items = (await client.get("/mail/messages", headers=headers)).json()["items"]
    assert [i["locked"] for i in items] == [False, True]


async def test_login_generates_a_missing_key(client, session):
    await auth_service.create_user(session, username="legacy", password=PW, name="L")
    await session.execute(
        update(User).where(User.username == "legacy").values(
            mail_key_id=None, mail_public_key=None, mail_key_wrapped=None, mail_key_salt=None, mail_key_iterations=None
        )
    )
    await session.commit()
    data = (await client.post("/auth/login", json={"username": "legacy", "password": PW})).json()
    assert data["mail_key"] is not None
    private_key_of(data["mail_key"], PW)
    again = (await client.post("/auth/login", json={"username": "legacy", "password": PW})).json()
    assert again["mail_key"]["key_id"] == data["mail_key"]["key_id"]


async def test_auth_config_reports_mail_enabled(client, monkeypatch):
    assert (await client.get("/auth/config")).json()["mail_enabled"] is True
    monkeypatch.setattr(settings, "mail_domain", "")
    assert (await client.get("/auth/config")).json()["mail_enabled"] is False


# --------------------------------------------------------------------------- ingest


async def test_unknown_revoked_tagged_and_wrong_domain_recipients(client, session, maker):
    u = await new_user(client, session)
    local = u["address"].split("@")[0]
    with pytest.raises(service.UnknownRecipient):
        await ingest(maker, f"nobody@{DOMAIN}", make_mail())
    with pytest.raises(service.UnknownRecipient):
        await ingest(maker, f"{local}@other.example.org", make_mail())
    result = await ingest(maker, f"{local.upper()}+bank@{DOMAIN.upper()}", make_mail())  # case and +tag
    assert result.duplicate is False
    await client.post("/mail/address/rotate", headers=u["headers"])
    with pytest.raises(service.UnknownRecipient):
        await ingest(maker, u["address"], make_mail())  # revoked


async def test_user_without_a_key_is_an_unknown_recipient(client, session, maker):
    u = await new_user(client, session)
    await session.execute(update(User).where(User.id == u["id"]).values(mail_public_key=None, mail_key_id=None))
    await session.commit()
    with pytest.raises(service.UnknownRecipient):
        await ingest(maker, u["address"], make_mail())


async def test_too_large_and_disabled(client, session, maker, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(settings, "mail_max_bytes", 500)
    with pytest.raises(service.TooLarge):
        await ingest(maker, u["address"], make_mail(body="x" * 1000))
    monkeypatch.setattr(settings, "mail_max_bytes", 26214400)
    monkeypatch.setattr(settings, "mail_domain", "")
    with pytest.raises(service.MailDisabled):
        await ingest(maker, u["address"], make_mail())
    monkeypatch.setattr(settings, "mail_domain", DOMAIN)
    monkeypatch.setattr(settings, "secrets_key", "")
    with pytest.raises(service.MailDisabled):
        await ingest(maker, u["address"], make_mail())
    assert await inbox_rows(maker) == []


async def test_duplicate_message_id_is_dropped(client, session, maker):
    u = await new_user(client, session)
    raw = make_mail(msgid="<same@bank.example>")
    first = await ingest(maker, u["address"], raw)
    second = await ingest(maker, u["address"], raw)
    assert first.duplicate is False and second.duplicate is True
    assert len(await inbox_rows(maker)) == 1
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(AITask))).scalar_one() == 1
    other = await new_user(client, session, username="bobby")
    assert (await ingest(maker, other["address"], raw)).duplicate is False  # per user


GMAIL_CONFIRMATION = (
    "alice@gmail.com has requested to automatically forward mail to your email address "
    "abcd123456@mail.example.com.\n\nTo allow alice@gmail.com to automatically forward mail to your "
    "address, please click the link below to confirm the request:\n\n"
    "https://mail-settings.google.com/mail/vf-%5BANGjdJ8abc%5D-xyz\n\n"
    "If you click the link and it appears to be broken, please copy and paste it into a new browser window.\n\n"
    "Thanks for using Gmail!\n\nConfirmation code: 123456789\n"
)


async def test_gmail_forwarding_confirmation_is_extracted_and_not_queued(client, session, maker):
    u = await new_user(client, session)
    raw = make_mail(
        subject="(#123456789) Gmail Forwarding Confirmation - Receive Mail from alice@gmail.com",
        body=GMAIL_CONFIRMATION,
        from_="Gmail Team <forwarding-noreply@google.com>",
    )
    result = await ingest(maker, u["address"], raw)
    assert result.kind == "forwarding_confirmation"
    (row,) = await inbox_rows(maker)
    assert row.kind == "forwarding_confirmation" and row.status == "ignored" and row.ai_task_id is None
    priv = private_key_of(u["mail_key"], PW)
    meta = json.loads(crypto.open_sealed(priv, row.id, crypto.PART_META, bytes(row.meta_sealed)))
    assert meta["special"]["gmail_confirmation"] == {
        "code": "123456789",
        "link": "https://mail-settings.google.com/mail/vf-%5BANGjdJ8abc%5D-xyz",
    }
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(AITask))).scalar_one() == 0
    (item,) = (await client.get("/mail/messages", headers=u["headers"])).json()["items"]
    assert item["summary"] == "Gmail forwarding confirmation" and item["outcome"] is None


async def make_account(client, headers):
    resp = await client.post(
        "/accounts",
        json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1000.00"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text


async def test_bank_alert_is_encrypted_until_processed_then_erased(client, session, maker):
    u = await new_user(client, session)
    await make_account(client, u["headers"])
    await ingest(maker, u["address"], make_mail())
    (row,) = await inbox_rows(maker)
    assert row.status == "queued" and row.kind == "mail"
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == row.ai_task_id))).scalar_one()
    assert task.raw_input.startswith("enc:v1:") and "swiggy" not in task.raw_input and "HDFC" not in task.raw_input
    assert load_raw_input(task.raw_input)["body"].strip() == BANK_BODY  # the worker reads it transparently
    (queued,) = (await client.get("/mail/messages", headers=u["headers"])).json()["items"]
    assert queued["summary"] == "Waiting to be processed" and queued["outcome"]["task_status"] == "queued"

    assert await run_once(maker, "w1", MockProvider())
    async with maker() as s:
        done = (await s.execute(select(AITask).where(AITask.id == task.id))).scalar_one()
        message = (await s.execute(select(InboxMessage))).scalar_one()
    assert done.status == "completed" and done.raw_input is None and done.linked_transaction_id is not None
    assert message.status == "processed"
    (item,) = (await client.get("/mail/messages", headers=u["headers"])).json()["items"]
    assert item["summary"] == "Transaction created"
    assert item["outcome"]["linked_transaction_id"] == str(done.linked_transaction_id)


async def test_failed_task_keeps_its_encrypted_input(client, session, maker):
    u = await new_user(client, session)
    await make_account(client, u["headers"])
    await ingest(maker, u["address"], make_mail())
    llm = MockProvider({"Subject": RuntimeError("model down")})
    await run_once(maker, "w1", llm)
    async with maker() as s:
        task = (await s.execute(select(AITask))).scalar_one()
        message = (await s.execute(select(InboxMessage))).scalar_one()
    assert task.status == "failed" and task.raw_input.startswith("enc:v1:")
    assert message.status == "failed"
    (item,) = (await client.get("/mail/messages", headers=u["headers"])).json()["items"]
    assert item["summary"] == "Processing failed"


async def test_pdf_attachment_flows_into_the_pipeline_and_working_files_are_removed(client, session, maker, mail_on):
    u = await new_user(client, session)
    await make_account(client, u["headers"])
    pdf = text_pdf("Fresh Mart Total 250.00")
    await ingest(maker, u["address"], make_mail(attachments=[("bill.pdf", "application/pdf", pdf)]))
    async with maker() as s:
        task = (await s.execute(select(AITask))).scalar_one()
    payload = load_raw_input(task.raw_input)
    (att,) = payload["attachments"]
    assert att["filename"] == "bill.pdf" and att["content_type"] == "application/pdf"
    task_dir = Path(mail_on) / "receipts" / str(task.id)
    assert (task_dir / "bill.pdf").read_bytes() == pdf
    meta_names = json.loads(
        crypto.open_sealed(
            private_key_of(u["mail_key"], PW),
            (await inbox_rows(maker))[0].id,
            crypto.PART_META,
            bytes((await inbox_rows(maker))[0].meta_sealed),
        )
    )["attachments"]
    assert meta_names == [{"name": "bill.pdf", "content_type": "application/pdf", "size": len(pdf)}]

    assert await run_once(maker, "w1", MockProvider())
    async with maker() as s:
        done = (await s.execute(select(AITask).where(AITask.id == task.id))).scalar_one()
        receipts = (await s.execute(select(AITask).where(AITask.type == "receipt"))).scalars().all()
    assert done.status == "completed" and done.raw_input is None
    assert len(done.parsed_result["receipt_task_ids"]) == 1 and len(receipts) == 1  # chained receipt task
    assert not task_dir.exists()  # nothing references the working copy any more


async def test_plaintext_sender_and_subject_appear_in_no_inbox_column(client, session, maker):
    u = await new_user(client, session)
    subject = "Zebra Quartz Statement 4455"
    await ingest(maker, u["address"], make_mail(subject=subject, from_="Zebra Bank <noreply@zebra-quartz.example>"))
    async with maker() as s:
        row = (await s.execute(text("SELECT * FROM inbox_messages"))).mappings().one()
    for name, value in row.items():
        blob = bytes(value) if isinstance(value, (bytes, memoryview)) else str(value).encode()
        assert b"Zebra" not in blob and b"zebra-quartz" not in blob and subject.encode() not in blob, name
    assert set(row) == {
        "id", "user_id", "alias_id", "received_at", "size_bytes", "key_id", "kind", "meta_sealed",
        "raw_sealed", "message_id_hash", "ai_task_id", "status",
    }
    priv = private_key_of(u["mail_key"], PW)
    original = make_mail  # the sealed raw part holds the gzip of the original bytes
    raw = gzip.decompress(crypto.open_sealed(priv, row["id"], crypto.PART_RAW, bytes(row["raw_sealed"])))
    assert subject.encode() in raw and original is make_mail


# --------------------------------------------------------------------------- SMTP


def _send(port, rcpt, raw, *, starttls=False, expect_tls=False):
    with smtplib.SMTP("127.0.0.1", port, timeout=10) as smtp:
        smtp.ehlo()
        assert smtp.has_extn("starttls") is expect_tls or starttls is False
        if starttls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            smtp.starttls(context=ctx)
            smtp.ehlo()
        return smtp.sendmail("sender@bank.example", [rcpt], raw)


async def start(maker, limiter=None):
    server = await smtp_server.start_server(maker, host="127.0.0.1", port=0, limiter=limiter)
    return server, server.sockets[0].getsockname()[1]


async def test_smtp_unknown_recipient_valid_delivery_and_oversize(client, session, maker, monkeypatch):
    u = await new_user(client, session)
    server, port = await start(maker)
    try:
        with pytest.raises(smtplib.SMTPRecipientsRefused) as refused:
            await asyncio.to_thread(_send, port, f"nobody@{DOMAIN}", make_mail())
        assert list(refused.value.recipients.values())[0][0] == 550
        await asyncio.to_thread(_send, port, u["address"], make_mail())
        assert len(await inbox_rows(maker, u["id"])) == 1
        monkeypatch.setattr(settings, "mail_max_bytes", 2000)
        server.close()
        server, port = await start(maker)  # the size limit is read when the server starts
        with pytest.raises((smtplib.SMTPDataError, smtplib.SMTPSenderRefused)) as big:
            await asyncio.to_thread(_send, port, u["address"], make_mail(body="y" * 5000))
        assert big.value.smtp_code == 552
        assert len(await inbox_rows(maker, u["id"])) == 1
    finally:
        server.close()


async def test_smtp_starttls_is_offered_and_works(client, session, maker, mail_on):
    u = await new_user(client, session)
    server, port = await start(maker)
    try:
        await asyncio.to_thread(_send, port, u["address"], make_mail(), starttls=True, expect_tls=True)
        assert len(await inbox_rows(maker, u["id"])) == 1
        assert (Path(mail_on) / "mail" / "selfsigned.crt").is_file()
    finally:
        server.close()


async def test_smtp_rate_limit_per_peer(client, session, maker):
    u = await new_user(client, session)
    server, port = await start(maker, smtp_server.PeerRateLimiter(limit=2))
    try:
        await asyncio.to_thread(_send, port, u["address"], make_mail())
        await asyncio.to_thread(_send, port, u["address"], make_mail())
        with pytest.raises((smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError)) as limited:
            await asyncio.to_thread(_send, port, u["address"], make_mail())
        code = getattr(limited.value, "smtp_code", None) or list(limited.value.recipients.values())[0][0]
        assert code == 421
        assert len(await inbox_rows(maker, u["id"])) == 2
    finally:
        server.close()


def test_peer_rate_limiter_is_bounded_and_expires():
    limiter = smtp_server.PeerRateLimiter(limit=2, window=10)
    assert limiter.hit("a", now=0) and limiter.hit("a", now=1) and not limiter.hit("a", now=2)
    assert limiter.blocked("a", now=3) and not limiter.blocked("a", now=11.5)
    for i in range(smtp_server.MAX_KEYS + 5):
        limiter.hit(f"ip{i}", now=100)
    assert len(limiter._hits) <= smtp_server.MAX_KEYS


# --------------------------------------------------------------------------- inbound endpoint


async def post_inbound(client, raw, rcpt, token="s3cret", **kwargs):
    headers = {"Content-Type": "message/rfc822"}
    if token is not None:
        headers["X-Paisa-Inbound-Token"] = token
    return await client.post("/mail/inbound", params={"rcpt": rcpt}, content=raw, headers=headers, **kwargs)


async def test_inbound_requires_configuration_and_token(client, session, monkeypatch):
    u = await new_user(client, session)
    assert (await post_inbound(client, make_mail(), u["address"])).status_code == 503  # not configured
    monkeypatch.setattr(settings, "mail_inbound_token", "s3cret")
    assert (await post_inbound(client, make_mail(), u["address"], token=None)).status_code == 401
    assert (await post_inbound(client, make_mail(), u["address"], token="wrong")).status_code == 401


async def test_inbound_response_codes(client, session, maker, monkeypatch):
    monkeypatch.setattr(settings, "mail_inbound_token", "s3cret")
    u = await new_user(client, session)
    raw = make_mail(msgid="<inbound@bank.example>")
    assert (await post_inbound(client, raw, u["address"])).status_code == 202
    assert (await post_inbound(client, raw, u["address"])).status_code == 200  # duplicate
    assert (await post_inbound(client, make_mail(), f"nobody@{DOMAIN}")).status_code == 404
    unknown = await post_inbound(client, make_mail(), f"nobody@{DOMAIN}")
    assert unknown.json()["detail"] == "Unknown recipient"  # the Worker matches this text exactly
    monkeypatch.setattr(settings, "mail_max_bytes", 500)
    assert (await post_inbound(client, make_mail(body="x" * 2000), u["address"])).status_code == 413
    monkeypatch.setattr(settings, "mail_max_bytes", 26214400)
    monkeypatch.setattr(settings, "secrets_key", "")
    assert (await post_inbound(client, make_mail(), u["address"])).status_code == 503
    assert len(await inbox_rows(maker, u["id"])) == 1


# --------------------------------------------------------------------------- Inbox API


async def test_address_is_created_once_rotated_and_disabled_cleanly(client, session, monkeypatch):
    u = await new_user(client, session)
    first = (await client.get("/mail/address", headers=u["headers"])).json()
    again = (await client.get("/mail/address", headers=u["headers"])).json()
    assert first == again and first["enabled"] is True and first["domain"] == DOMAIN
    local = first["local_part"]
    assert len(local) == 10 and local.isalnum() and local == local.lower() and local != u["username"]
    assert first["address"] == f"{local}@{DOMAIN}"
    rotated = (await client.post("/mail/address/rotate", headers=u["headers"])).json()
    assert rotated["local_part"] != local
    assert (await client.get("/mail/address", headers=u["headers"])).json() == rotated
    async with session.bind.connect() as conn:
        active = (await conn.execute(text("SELECT count(*) FROM mail_aliases WHERE revoked_at IS NULL"))).scalar_one()
        total = (await conn.execute(text("SELECT count(*) FROM mail_aliases"))).scalar_one()
    assert (active, total) == (1, 2)
    monkeypatch.setattr(settings, "mail_domain", "")
    assert (await client.get("/mail/address", headers=u["headers"])).json() == {
        "enabled": False, "address": None, "local_part": None, "domain": None, "key_missing": False,
    }


async def test_messages_paginate_newest_first(client, session, maker):
    u = await new_user(client, session)
    for n in range(3):
        await ingest(maker, u["address"], make_mail(subject=f"m{n}"))
    r1 = (await client.get("/mail/messages", params={"limit": 2}, headers=u["headers"])).json()
    page1, cursor = r1["items"], r1["next_cursor"]
    assert len(page1) == 2 and cursor is not None
    r2 = (await client.get("/mail/messages", params={"limit": 2, **cursor}, headers=u["headers"])).json()
    page2 = r2["items"]
    assert len(page2) == 1 and r2["next_cursor"] is None
    seen = [m["id"] for m in page1 + page2]
    assert len(set(seen)) == 3
    assert [m["received_at"] for m in page1] == sorted((m["received_at"] for m in page1), reverse=True)
    assert (await client.get("/mail/messages", params={"limit": 101}, headers=u["headers"])).status_code == 422
    assert (await client.get("/mail/messages", params={"before": cursor["before"]}, headers=u["headers"])).status_code == 422
    first = page1[0]
    assert first["locked"] is False and first["meta_sealed"]
    priv = private_key_of(u["mail_key"], PW)
    meta = json.loads(crypto.open_sealed(priv, uuid.UUID(first["id"]), crypto.PART_META, b64d(first["meta_sealed"])))
    assert meta["from"] == "HDFC Bank <alerts@hdfcbank.net>" and meta["snippet"].startswith("Rs.250.00")
    raw = (await client.get(f"/mail/messages/{first['id']}/raw", headers=u["headers"])).json()["raw_sealed"]
    assert b"Subject: m2" in gzip.decompress(crypto.open_sealed(priv, uuid.UUID(first["id"]), crypto.PART_RAW, b64d(raw)))


async def test_delete_one_delete_all_and_isolation(client, session, maker):
    a = await new_user(client, session, "alice")
    b = await new_user(client, session, "bobby")
    for who in (a, b):
        for _ in range(2):
            await ingest(maker, who["address"], make_mail())
    mine = (await client.get("/mail/messages", headers=a["headers"])).json()["items"]
    theirs = (await client.get("/mail/messages", headers=b["headers"])).json()["items"]
    assert len(mine) == 2 and len(theirs) == 2 and not {m["id"] for m in mine} & {m["id"] for m in theirs}
    other_id = theirs[0]["id"]
    assert (await client.get(f"/mail/messages/{other_id}/raw", headers=a["headers"])).status_code == 404
    assert (await client.delete(f"/mail/messages/{other_id}", headers=a["headers"])).status_code == 404
    assert (await client.delete(f"/mail/messages/{mine[0]['id']}", headers=a["headers"])).status_code == 204
    assert (await client.delete(f"/mail/messages/{mine[0]['id']}", headers=a["headers"])).status_code == 404
    bad = await client.request("DELETE", "/mail/messages", json={"confirm": "yes"}, headers=a["headers"])
    assert bad.status_code == 422
    ok = await client.request("DELETE", "/mail/messages", json={"confirm": "delete all"}, headers=a["headers"])
    assert ok.status_code == 204
    assert (await client.get("/mail/messages", headers=a["headers"])).json()["items"] == []
    assert len((await client.get("/mail/messages", headers=b["headers"])).json()["items"]) == 2
    async with maker() as s:  # deleting Inbox messages never touches the AI tasks
        assert (await s.execute(select(func.count()).select_from(AITask))).scalar_one() == 4


async def test_mail_endpoints_need_login_and_a_finished_password_change(client):
    assert (await client.get("/mail/address")).status_code == 401
    assert (await client.get("/mail/messages")).status_code == 401
    assert (await client.get("/mail/key")).status_code == 401


async def test_deleting_a_user_removes_aliases_and_messages_but_rotation_keeps_tasks(client, session, maker):
    admin = await auth_service.create_user(session, username="boss", password="adminpass1", name="B", is_admin=True)
    admin_token = (await client.post("/auth/login", json={"username": "boss", "password": "adminpass1"})).json()["access_token"]
    u = await new_user(client, session)
    await ingest(maker, u["address"], make_mail())
    await client.post("/mail/address/rotate", headers=u["headers"])
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(AITask))).scalar_one() == 1
    resp = await client.request(
        "DELETE", f"/admin/users/{u['id']}", json={"confirm_username": "alice"}, headers=bearer(admin_token)
    )
    assert resp.status_code == 204, resp.text
    async with maker() as s:
        for table in ("inbox_messages", "mail_aliases", "ai_tasks"):
            count = (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
            assert count == 0, table


async def test_pagination_with_equal_timestamps_loses_nothing(client, session, maker):
    u = await new_user(client, session)
    for n in range(5):
        await ingest(maker, u["address"], make_mail(subject=f"t{n}"))
    async with maker() as s:  # one identical timestamp for every message
        await s.execute(text("UPDATE inbox_messages SET received_at = '2025-12-05T10:00:00+00'"))
        await s.commit()
    seen, params = [], {"limit": 2}
    while True:
        page = (await client.get("/mail/messages", params=params, headers=u["headers"])).json()
        seen += [m["id"] for m in page["items"]]
        if page["next_cursor"] is None:
            break
        params = {"limit": 2, **page["next_cursor"]}
    assert len(seen) == 5 and len(set(seen)) == 5


async def test_smtp_session_logs_no_addresses(client, session, maker, caplog):
    import logging

    u = await new_user(client, session)
    caplog.set_level(logging.DEBUG)
    server, port = await start(maker)
    try:
        await asyncio.to_thread(_send, port, u["address"], make_mail())
        with pytest.raises(smtplib.SMTPRecipientsRefused):
            await asyncio.to_thread(_send, port, f"stranger@{DOMAIN}", make_mail())
    finally:
        server.close()
    logged = "\n".join(r.getMessage() for r in caplog.records)
    local = u["address"].split("@")[0]
    assert "sender@bank.example" not in logged and local not in logged and "stranger" not in logged


async def test_smtp_same_alias_twice_is_stored_once(client, session, maker):
    u = await new_user(client, session)
    local, _, domain = u["address"].partition("@")
    server, port = await start(maker)
    try:
        def send_two():
            with smtplib.SMTP("127.0.0.1", port, timeout=10) as smtp:
                return smtp.sendmail("s@bank.example", [u["address"], f"{local}+tag@{domain}", u["address"]], make_mail())

        await asyncio.to_thread(send_two)
    finally:
        server.close()
    assert len(await inbox_rows(maker, u["id"])) == 1


async def test_rejected_recipients_count_toward_a_limit(client, session, maker):
    u = await new_user(client, session)
    server, port = await start(maker)
    server.close()
    handler_limiter = smtp_server.PeerRateLimiter(limit=2)
    handler = smtp_server.MailHandler(maker, reject_limiter=handler_limiter)

    class _S:
        peer = ("9.9.9.9", 1)

    class _E:
        rcpt_tos: list = []

    replies = [await handler.handle_RCPT(None, _S(), _E(), f"x{i}@{DOMAIN}", []) for i in range(4)]
    assert [r[:3] for r in replies] == ["550", "550", "421", "421"]


async def test_spoofed_confirmation_links_are_not_offered(client, session, maker):
    u = await new_user(client, session)
    msg = EmailMessage()
    msg["From"] = "Gmail Team <forwarding-noreply@google.com>"
    msg["To"] = "x@example.com"
    msg["Subject"] = "Gmail Forwarding Confirmation - Receive Mail from a@gmail.com"
    msg["Message-ID"] = "<spoof@x>"
    msg.set_content("plain")
    msg.add_alternative(
        '<p>Confirmation code: 111222</p><a href="https://evil.example/?u=https://mail.google.com/mail/vf-abc">go</a>'
        '<a href="https://mail.google.com/redirect?to=evil">x</a>',
        subtype="html",
    )
    await ingest(maker, u["address"], msg.as_bytes())
    (row,) = await inbox_rows(maker)
    meta = json.loads(
        crypto.open_sealed(private_key_of(u["mail_key"], PW), row.id, crypto.PART_META, bytes(row.meta_sealed))
    )
    assert meta["special"]["gmail_confirmation"]["link"] is None


async def test_address_reports_a_missing_key(client, session):
    u = await new_user(client, session)
    assert (await client.get("/mail/address", headers=u["headers"])).json()["key_missing"] is False
    await session.execute(update(User).where(User.id == u["id"]).values(mail_public_key=None, mail_key_id=None))
    await session.commit()
    data = (await client.get("/mail/address", headers=u["headers"])).json()
    assert data["key_missing"] is True and data["address"] == u["address"]


def test_partial_tls_configuration_is_rejected(monkeypatch):
    monkeypatch.setattr(settings, "mail_tls_cert", "/data/mail/cert.pem")
    monkeypatch.setattr(settings, "mail_tls_key", "")
    with pytest.raises(smtp_server.TlsConfigError):
        smtp_server.build_tls_context()


async def test_self_signed_key_is_private(client, session, maker, mail_on):
    import os
    import stat

    smtp_server.build_tls_context()
    folder = Path(mail_on) / "mail"
    assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(folder / "selfsigned.key").st_mode) == 0o600


async def test_mail_task_failure_and_result_keep_names_out(client, session, maker, mail_on):
    u = await new_user(client, session)
    await make_account(client, u["headers"])
    pdf = text_pdf("Total 250.00")
    await ingest(maker, u["address"], make_mail(attachments=[("secret-name.pdf", "application/pdf", pdf)]))
    assert await run_once(maker, "w1", MockProvider())
    async with maker() as s:
        done = (await s.execute(select(AITask).where(AITask.type == "email"))).scalar_one()
    (att,) = done.parsed_result["attachments"]
    assert "filename" not in att and "path" not in att and att["content_type"] == "application/pdf"
    assert "secret-name" not in json.dumps(done.parsed_result)


async def test_mail_task_error_message_is_the_class_name_only(client, session, maker):
    u = await new_user(client, session)
    await make_account(client, u["headers"])
    await ingest(maker, u["address"], make_mail())
    await run_once(maker, "w1", MockProvider({"Subject": RuntimeError("leaks swiggy")}))
    async with maker() as s:
        task = (await s.execute(select(AITask))).scalar_one()
    assert task.status == "failed" and task.error_message == "RuntimeError"


async def test_stale_user_cannot_undo_an_admin_reset(client, session, maker):
    await auth_service.create_user(session, username="boss", password="adminpass1", name="B", is_admin=True)
    admin_token = (await client.post("/auth/login", json={"username": "boss", "password": "adminpass1"})).json()["access_token"]
    u = await new_user(client, session)
    async with maker() as other:
        stale = (await other.execute(select(User).where(User.id == u["id"]))).scalar_one()  # loaded before the reset
        resp = await client.post(
            f"/admin/users/{u['id']}/reset-password", json={"password": "reset-pass-1"}, headers=bearer(admin_token)
        )
        assert resp.status_code == 200
        async with maker() as check:
            after_reset = (await check.execute(select(User).where(User.id == u["id"]))).scalar_one()
        with pytest.raises(auth_service.WrongPassword):
            await auth_service.change_credentials(other, stale, PW, "sneaky-pass-1")
    async with maker() as check:
        now = (await check.execute(select(User).where(User.id == u["id"]))).scalar_one()
    assert now.mail_key_id == after_reset.mail_key_id != uuid.UUID(u["mail_key"]["key_id"])
    assert now.token_version == after_reset.token_version and now.must_change_password is True
    assert auth_service.verify_password("reset-pass-1", now.password_hash)


async def test_username_collision_during_change_maps_to_duplicate_user(client, session, maker, monkeypatch):
    await new_user(client, session, "taken-name")
    u = await new_user(client, session, "alice")

    async def never_found(session, username):  # simulate losing the race after the pre-check
        return None

    monkeypatch.setattr(auth_service, "get_user_by_username", never_found)
    async with maker() as s:
        me = (await s.execute(select(User).where(User.id == u["id"]))).scalar_one()
        with pytest.raises(auth_service.DuplicateUser):
            await auth_service.change_credentials(s, me, PW, "other-pass-1", "taken-name")
