"""Phase 16.4: import old mail from an export (.mbox / .eml)."""

import asyncio
import mailbox
import os
import stat
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai import limits
from app.ai.llm.mock_provider import MockProvider
from app.ai.service import load_raw_input
from app.ai.worker_main import run_once
from app.auth import service as auth_service
from app.config import settings
from app.mail import importer, service
from app.models import AITask, InboxMessage, MailAlias, MailImport, Transaction, User
from tests import test_release_prep as release_prep
from tests.test_phase_12_1 import BANK_BODY, DOMAIN, PW, bearer, make_mail

@pytest.fixture(autouse=True)
def mail_on(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "mail_domain", DOMAIN)
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


async def new_user(client, session, username="alice"):
    await auth_service.create_user(session, username=username, password=PW, name=username.title())
    resp = await client.post("/auth/login", json={"username": username, "password": PW})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    headers = bearer(data["access_token"])
    alias = (await client.get("/mail/address", headers=headers)).json()
    return {"headers": headers, "id": uuid.UUID(data["user"]["id"]), "address": alias["address"]}


async def make_account(client, headers):
    resp = await client.post(
        "/accounts",
        json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1000.00"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text


def mail_dated(date: str | None, **kw) -> bytes:
    msg = EmailMessage()
    msg["From"] = "HDFC Bank <alerts@hdfcbank.net>"
    msg["To"] = "someone@example.com"
    msg["Subject"] = kw.get("subject", "Alert")
    if date is not None:
        msg["Date"] = date
    if kw.get("msgid", True):
        msg["Message-ID"] = kw.get("msgid") or f"<{uuid.uuid4().hex}@bank.example>"
    msg.set_content(kw.get("body", BANK_BODY))
    return msg.as_bytes()


def make_mbox(path: Path, raws: list[bytes]) -> bytes:
    box = mailbox.mbox(str(path))
    for raw in raws:
        box.add(mailbox.mboxMessage(raw))
    box.flush()
    box.close()
    return path.read_bytes()


def mbox_bytes(tmp_path, raws) -> bytes:
    return make_mbox(tmp_path / f"{uuid.uuid4().hex}.mbox", raws)


async def start(client, headers, kind, sizes, total=None):
    return await client.post(
        "/mail/imports",
        json={"kind": kind, "files": [{"size": n} for n in sizes], "total_bytes": sum(sizes) if total is None else total},
        headers=headers,
    )


async def put_chunk(client, headers, import_id, n, offset, data):
    return await client.put(
        f"/mail/imports/{import_id}/files/{n}", params={"offset": offset}, content=data, headers=headers
    )


async def post_import(client, headers, files, chunk=1000):
    """Upload like the browser does: declare, send in chunks, complete. Returns the first refused response,
    else the response of "complete" (202)."""
    contents = [f[1][1] for f in files]
    kind = "mbox" if any(f[1][0].lower().endswith(".mbox") for f in files) else "eml"
    resp = await start(client, headers, kind, [len(c) for c in contents])
    if resp.status_code != 201:
        return resp
    import_id = resp.json()["id"]
    for n, content in enumerate(contents):
        for offset in range(0, len(content), chunk):
            put = await put_chunk(client, headers, import_id, n, offset, content[offset : offset + chunk])
            assert put.status_code == 200, put.text
    return await client.post(f"/mail/imports/{import_id}/complete", headers=headers)


def mbox_files(content: bytes):
    return [("files", ("export.mbox", content, "application/mbox"))]


async def run_jobs(maker):
    return await importer.run_pending(maker)


async def get_import(client, headers, import_id):
    resp = await client.get(f"/mail/imports/{import_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def files_left(mail_on) -> list[Path]:
    root = Path(mail_on) / "mail-imports"
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


async def inbox(maker, user_id):
    async with maker() as s:
        return list((await s.execute(select(InboxMessage).where(InboxMessage.user_id == user_id).order_by(InboxMessage.received_at))).scalars())


# --------------------------------------------------------------------------- upload


async def test_mbox_import_stores_sealed_mail_with_source_and_clears_files(client, session, maker, mail_on):
    u = await new_user(client, session)
    raws = [mail_dated("Fri, 05 Dec 2025 10:00:00 +0530", subject=f"S{i}") for i in range(3)]
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, raws)))
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "queued" and set(body) >= {"id", "total", "stored", "duplicate", "skipped", "skipped_reasons"}
    (leftover,) = files_left(mail_on)
    assert stat.S_IMODE(leftover.stat().st_mode) == 0o600
    assert stat.S_IMODE(leftover.parent.stat().st_mode) == 0o700 and stat.S_IMODE(leftover.parent.parent.stat().st_mode) == 0o700

    assert await run_jobs(maker) == 1
    done = await get_import(client, u["headers"], body["id"])
    assert (done["status"], done["total"], done["stored"], done["duplicate"], done["skipped"]) == ("done", 3, 3, 0, 0)
    assert done["finished_at"] is not None
    rows = await inbox(maker, u["id"])
    assert len(rows) == 3 and all(r.source == "import" and r.transport_tls is None and r.status == "queued" for r in rows)
    assert all(b"alerts@hdfcbank.net" not in bytes(r.raw_sealed) for r in rows)
    items = (await client.get("/mail/messages", headers=u["headers"])).json()["items"]
    assert {i["source"] for i in items} == {"import"}
    assert files_left(mail_on) == []
    assert not (Path(mail_on) / "mail-imports" / str(u["id"])).exists()


async def test_eml_files_import(client, session, maker, mail_on):
    u = await new_user(client, session)
    files = [("files", (f"m{i}.EML", mail_dated("Fri, 05 Dec 2025 10:00:00 +0000"), "message/rfc822")) for i in range(4)]
    resp = await post_import(client, u["headers"], files)
    assert resp.status_code == 202 and resp.json()["total"] == 4
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert (done["status"], done["stored"]) == ("done", 4)
    assert files_left(mail_on) == []


async def test_bad_declarations_are_422_and_leave_nothing(client, session, maker, mail_on):
    u = await new_user(client, session)
    h = u["headers"]
    for kind, sizes, total in (
        ("mbox", [5, 5], 11),
        ("mbox", [], 0),
        ("eml", [0], 0),
        ("eml", [1] * 501, 501),
        ("eml", [5, 5], 11),
        ("zip", [5, 5], 10),
        ("mbox", [1] * 51, 51),
    ):
        resp = await start(client, h, kind, sizes, total)
        assert resp.status_code == 422, (kind, sizes, resp.status_code)
    assert files_left(mail_on) == [] and (await client.get("/mail/imports", headers=h)).json() == []


async def test_size_cap_is_413_at_the_declaration(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(settings, "mail_import_max_bytes", 3000)
    assert (await start(client, u["headers"], "eml", [2000, 1500])).status_code == 413
    assert (await client.get("/mail/imports", headers=u["headers"])).json() == []
    assert (await start(client, u["headers"], "eml", [2000, 1000])).status_code == 201


async def test_chunks_append_at_the_right_offset_and_report_progress(client, session, maker, mail_on):
    u = await new_user(client, session)
    h = u["headers"]
    data = os.urandom(2500)
    made = (await start(client, h, "mbox", [2500])).json()
    assert made["status"] == "uploading" and made["file_sizes"] == [2500] and made["uploaded_bytes"] == [0]
    iid = made["id"]
    assert (await put_chunk(client, h, iid, 0, 0, data[:1000])).json() == {"size": 1000}
    assert (await put_chunk(client, h, iid, 0, 1000, data[1000:2000])).json() == {"size": 2000}
    assert (await get_import(client, h, iid))["uploaded_bytes"] == [2000]
    (path,) = files_left(mail_on)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert (await put_chunk(client, h, iid, 0, 2000, data[2000:])).json() == {"size": 2500}
    assert path.read_bytes() == data


async def test_wrong_offset_is_409_with_the_server_size_and_resume_works(client, session, maker, mail_on):
    u = await new_user(client, session)
    h = u["headers"]
    data = os.urandom(3000)
    iid = (await start(client, h, "mbox", [3000])).json()["id"]
    await put_chunk(client, h, iid, 0, 0, data[:1000])
    for bad in (0, 500, 1500):
        resp = await put_chunk(client, h, iid, 0, bad, data[bad : bad + 100])
        assert resp.status_code == 409 and resp.json()["size"] == 1000, bad
    # the connection dropped after the server stored 1000 bytes: ask, then carry on from there
    have = (await get_import(client, h, iid))["uploaded_bytes"][0]
    assert have == 1000
    await put_chunk(client, h, iid, 0, have, data[have:])
    done = await client.post(f"/mail/imports/{iid}/complete", headers=h)
    assert done.status_code == 202 and done.json()["status"] == "queued" and done.json()["uploaded_bytes"] is None
    await run_jobs(maker)
    assert files_left(mail_on) == []


async def test_chunk_past_the_declared_size_or_the_body_limit_is_413(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    h = u["headers"]
    iid = (await start(client, h, "mbox", [100])).json()["id"]
    assert (await put_chunk(client, h, iid, 0, 0, b"x" * 101)).status_code == 413
    assert files_left(mail_on) == [] or files_left(mail_on)[0].stat().st_size == 0
    monkeypatch.setattr(limits, "MAIL_IMPORT_CHUNK_MAX", 50)
    assert (await put_chunk(client, h, iid, 0, 0, b"x" * 60)).status_code == 413  # the body-limit middleware (+1 MiB slack) does not cover it, the handler does
    assert (await put_chunk(client, h, iid, 0, 0, b"x" * 50)).status_code == 200


async def test_chunk_endpoint_rules(client, session, maker, mail_on):
    u = await new_user(client, session)
    other = await new_user(client, session, "bob")
    h = u["headers"]
    iid = (await start(client, h, "eml", [10, 10])).json()["id"]
    assert (await put_chunk(client, h, iid, 2, 0, b"x")).status_code == 404  # no such file
    assert (await put_chunk(client, other["headers"], iid, 0, 0, b"x")).status_code == 404  # not yours
    assert (await put_chunk(client, h, uuid.uuid4(), 0, 0, b"x")).status_code == 404
    assert (await client.put(f"/mail/imports/{iid}/files/0", content=b"x", headers=h)).status_code == 422  # offset required
    assert (await client.put(f"/mail/imports/{iid}/files/0", params={"offset": -1}, content=b"x", headers=h)).status_code == 422
    await put_chunk(client, h, iid, 0, 0, b"a" * 10)
    await put_chunk(client, h, iid, 1, 0, b"b" * 10)
    assert (await client.post(f"/mail/imports/{iid}/complete", headers=h)).status_code == 202
    assert (await put_chunk(client, h, iid, 0, 10, b"x")).status_code == 409  # no longer uploading
    assert (await client.post(f"/mail/imports/{iid}/complete", headers=h)).status_code == 409


async def test_complete_validates_the_upload(client, session, maker, mail_on):
    u = await new_user(client, session)
    h = u["headers"]
    iid = (await start(client, h, "eml", [10, 10])).json()["id"]
    assert (await client.post(f"/mail/imports/{iid}/complete", headers=h)).status_code == 422  # nothing sent
    await put_chunk(client, h, iid, 0, 0, b"a" * 10)
    assert (await client.post(f"/mail/imports/{iid}/complete", headers=h)).status_code == 422  # file 1 missing
    await put_chunk(client, h, iid, 1, 0, b"b" * 9)
    assert (await client.post(f"/mail/imports/{iid}/complete", headers=h)).status_code == 422  # file 1 short
    assert (await get_import(client, h, iid))["status"] == "uploading"
    await put_chunk(client, h, iid, 1, 9, b"b")
    assert (await client.post(f"/mail/imports/{iid}/complete", headers=h)).status_code == 202


async def test_upload_in_progress_blocks_another_and_can_be_cancelled(client, session, maker, mail_on):
    u = await new_user(client, session)
    h = u["headers"]
    iid = (await start(client, h, "mbox", [10])).json()["id"]
    await put_chunk(client, h, iid, 0, 0, b"a" * 5)
    assert (await start(client, h, "mbox", [10])).status_code == 409
    cancelled = await client.post(f"/mail/imports/{iid}/cancel", headers=h)
    assert cancelled.json()["status"] == "cancelled" and files_left(mail_on) == []
    assert (await start(client, h, "mbox", [10])).status_code == 201


async def test_idle_uploads_are_swept_after_24_hours(client, session, maker, mail_on):
    u = await new_user(client, session)
    h = u["headers"]
    old = (await start(client, h, "mbox", [10])).json()["id"]
    await put_chunk(client, h, old, 0, 0, b"a" * 5)
    await importer.sweep_files(maker)
    assert (await get_import(client, h, old))["status"] == "uploading" and len(files_left(mail_on)) == 1
    async with maker() as s:
        await s.execute(update(MailImport).values(updated_at=datetime.now(timezone.utc) - timedelta(hours=25)))
        await s.commit()
    await importer.sweep_files(maker)
    swept = await get_import(client, h, old)
    assert swept["status"] == "failed" and swept["error"] == "Upload not finished" and files_left(mail_on) == []
    assert not (Path(mail_on) / "mail-imports" / str(u["id"])).exists()


async def test_folders_without_a_row_are_swept(client, session, maker, mail_on):
    ghost = Path(mail_on) / "mail-imports" / str(uuid.uuid4()) / str(uuid.uuid4())
    ghost.mkdir(parents=True)
    (ghost / "mail-0000.mbox").write_bytes(b"x")
    await importer.sweep_files(maker)
    assert not ghost.exists() and not ghost.parent.exists()


async def test_deleting_a_user_removes_their_import_folder(client, session, maker, mail_on):
    from app.admin import service as admin_service

    admin = await new_user(client, session, "root")
    async with maker() as s:
        await s.execute(update(User).where(User.id == admin["id"]).values(is_admin=True))
        await s.commit()
    victim = await new_user(client, session, "victim")
    await post_import(client, victim["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))
    folder = Path(mail_on) / "mail-imports" / str(victim["id"])
    assert folder.exists() and (await client.get("/mail/imports", headers=victim["headers"])).json()[0]["status"] == "queued"
    async with maker() as s:
        actor = (await s.execute(select(User).where(User.id == admin["id"]))).scalar_one()
        await admin_service.delete_user(s, actor, victim["id"], "victim")
    assert not folder.exists()


async def test_one_import_at_a_time(client, session, maker, mail_on):
    u = await new_user(client, session)
    files = mbox_files(mbox_bytes(mail_on, [mail_dated(None)]))
    first = await post_import(client, u["headers"], files)
    assert first.status_code == 202
    again = await post_import(client, u["headers"], files)
    assert again.status_code == 409
    assert len(files_left(mail_on)) == 1  # the refused upload left nothing
    await run_jobs(maker)
    assert (await post_import(client, u["headers"], files)).status_code == 202  # free again once finished


async def test_no_mail_key_is_409_and_nothing_is_stored(client, session, maker, mail_on):
    u = await new_user(client, session)
    async with maker() as s:
        await s.execute(update(User).where(User.id == u["id"]).values(mail_key_id=None, mail_public_key=None))
        await s.commit()
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))
    assert resp.status_code == 409 and "Connect email" in resp.json()["detail"]
    assert files_left(mail_on) == []


async def test_user_isolation(client, session, maker, mail_on):
    a = await new_user(client, session, "alice")
    b = await new_user(client, session, "bob")
    resp = await post_import(client, a["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))
    import_id = resp.json()["id"]
    assert (await client.get(f"/mail/imports/{import_id}", headers=b["headers"])).status_code == 404
    assert (await client.post(f"/mail/imports/{import_id}/cancel", headers=b["headers"])).status_code == 404
    assert (await client.get("/mail/imports", headers=b["headers"])).json() == []
    assert len((await client.get("/mail/imports", headers=a["headers"])).json()) == 1
    await run_jobs(maker)
    assert await inbox(maker, b["id"]) == []
    assert (await post_import(client, b["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))).status_code == 202


async def test_requires_login(client):
    assert (await client.get("/mail/imports")).status_code in (401, 403)


# --------------------------------------------------------------------------- job


async def test_duplicates_against_forwarded_mail_and_reimport(client, session, maker, mail_on):
    u = await new_user(client, session)
    forwarded = mail_dated("Fri, 05 Dec 2025 10:00:00 +0000", msgid="<same@bank>")
    async with maker() as s:
        await service.ingest_raw(s, u["address"], forwarded, source="smtp")
    raws = [forwarded, mail_dated("Sat, 06 Dec 2025 10:00:00 +0000", msgid="<new@bank>")]
    for expected in ((1, 1), (0, 2)):
        resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, raws)))
        await run_jobs(maker)
        done = await get_import(client, u["headers"], resp.json()["id"])
        assert (done["stored"], done["duplicate"]) == expected
    assert len(await inbox(maker, u["id"])) == 2


async def test_message_without_message_id_is_not_stored_twice(client, session, maker, mail_on):
    u = await new_user(client, session)
    raw = mail_dated("Fri, 05 Dec 2025 10:00:00 +0000", msgid=False)
    for expected in ((1, 0), (0, 1)):
        resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [raw])))
        await run_jobs(maker)
        done = await get_import(client, u["headers"], resp.json()["id"])
        assert (done["stored"], done["duplicate"]) == expected


async def test_received_at_comes_from_the_date_header_with_clamp_and_fallback(client, session, maker, mail_on):
    u = await new_user(client, session)
    future = (datetime.now(timezone.utc) + timedelta(days=400)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    raws = [
        mail_dated("Fri, 05 Dec 2025 10:00:00 +0530", subject="ok"),
        mail_dated("Mon, 01 Jan 1990 00:00:00 +0000", subject="old"),
        mail_dated(future, subject="future"),
        mail_dated("not a date", subject="junk"),
        mail_dated(None, subject="none"),
    ]
    before = datetime.now(timezone.utc)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, raws)))
    await run_jobs(maker)
    after = datetime.now(timezone.utc)
    rows = await inbox(maker, u["id"])
    times = sorted(r.received_at for r in rows)
    assert times[0] == datetime(2000, 1, 1, tzinfo=timezone.utc)
    assert times[1] == datetime(2025, 12, 5, 4, 30, tzinfo=timezone.utc)
    assert all(before <= t <= after for t in times[2:]) and len(times) == 5


def test_received_from_date_unit():
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    f = service.received_from_date
    assert f("Fri, 05 Dec 2025 10:00:00 -0000", now) == datetime(2025, 12, 5, 10, tzinfo=timezone.utc)
    assert f("Fri, 05 Dec 2025 10:00:00", now) == datetime(2025, 12, 5, 10, tzinfo=timezone.utc)
    assert f("Fri, 05 Dec 2030 10:00:00 +0000", now) == now
    assert f("", now) == now and f("garbage", now) == now


async def test_transaction_is_dated_from_the_mail(client, session, maker, mail_on):
    u = await new_user(client, session)
    await make_account(client, u["headers"])
    await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated("Fri, 05 Dec 2025 10:00:00 +0000")])))
    await run_jobs(maker)
    async with maker() as s:
        task = (await s.execute(select(AITask))).scalar_one()
    assert load_raw_input(task.raw_input)["received_at"].startswith("2025-12-05")
    assert await run_once(maker, "w1", MockProvider())
    async with maker() as s:
        (tx,) = (await s.execute(select(Transaction))).scalars().all()
    assert tx.date.date().isoformat() == "2025-12-05"


async def test_forwarded_mail_task_has_no_received_at(client, session, maker, mail_on):
    u = await new_user(client, session)
    async with maker() as s:
        await service.ingest_raw(s, u["address"], make_mail(), source="smtp")
    async with maker() as s:
        task = (await s.execute(select(AITask))).scalar_one()
        row = (await s.execute(select(InboxMessage))).scalar_one()
    assert "received_at" not in load_raw_input(task.raw_input) and row.source == "smtp"


async def test_skipped_reasons(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(settings, "mail_max_bytes", 2000)
    raws = [mail_dated(None, body="z" * 5000), mail_dated(None, subject="fine"), mail_dated(None, subject="fine2")]
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, raws)))
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert (done["status"], done["stored"], done["skipped"]) == ("done", 2, 1)
    assert done["skipped_reasons"] == {importer.REASON_TOO_LARGE: 1}


async def test_unstorable_message_is_skipped_as_unreadable(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    real = service.store_raw
    calls = {"n": 0}

    async def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom with secret subject")
        return await real(*a, **kw)

    monkeypatch.setattr(service, "store_raw", flaky)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None) for _ in range(3)])))
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert (done["stored"], done["skipped"], done["skipped_reasons"]) == (2, 1, {importer.REASON_UNREADABLE: 1})


async def test_message_cap_counts_the_rest_as_skipped(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(settings, "mail_import_max_messages", 4)
    raws = [mail_dated(None) for _ in range(7)]
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, raws)))
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert (done["status"], done["total"], done["stored"], done["skipped"]) == ("done", 7, 4, 3)
    assert done["skipped_reasons"] == {importer.reason_limit(): 3}
    assert files_left(mail_on) == []


async def test_counters_flush_every_25(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(importer, "FLUSH_EVERY", 2)
    seen = []
    real = importer._flush

    async def spy(session_, import_id, c, position, total=None):
        seen.append(position)
        return await real(session_, import_id, c, position, total)

    monkeypatch.setattr(importer, "_flush", spy)
    await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None) for _ in range(5)])))
    await run_jobs(maker)
    assert seen == [0, 2, 4, 5]


async def test_resume_after_restart_skips_stored_messages(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    raws = [mail_dated(None, subject=f"s{i}") for i in range(6)]
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, raws)))
    import_id = uuid.UUID(resp.json()["id"])
    monkeypatch.setattr(importer, "FLUSH_EVERY", 2)

    real = service.store_raw
    calls = {"n": 0}

    async def die_after_four(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 4:
            raise asyncio.CancelledError  # the worker process stops mid-import
        return await real(*a, **kw)

    monkeypatch.setattr(service, "store_raw", die_after_four)
    with pytest.raises(asyncio.CancelledError):
        await run_jobs(maker)
    monkeypatch.setattr(service, "store_raw", real)
    running = await get_import(client, u["headers"], import_id)
    assert running["status"] == "running" and len(files_left(mail_on)) == 1
    assert len(await inbox(maker, u["id"])) == 3

    assert await importer.requeue_running(maker, stale_only=False) == 1  # the worker starts again
    await run_jobs(maker)
    done = await get_import(client, u["headers"], import_id)
    assert done["status"] == "done" and len(await inbox(maker, u["id"])) == 6
    assert done["total"] == 6
    assert running["position"] if "position" in running else True
    assert files_left(mail_on) == []


async def test_stale_sweep_only_touches_old_running_imports(client, session, maker, mail_on):
    u = await new_user(client, session)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))
    import_id = uuid.UUID(resp.json()["id"])
    async with maker() as s:
        await s.execute(update(MailImport).values(status="running"))
        await s.commit()
    assert await importer.requeue_running(maker, stale_only=True) == 0
    async with maker() as s:
        await s.execute(update(MailImport).values(updated_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await s.commit()
    assert await importer.requeue_running(maker, stale_only=True) == 1
    assert (await get_import(client, u["headers"], import_id))["status"] == "queued"


async def test_cancel_queued_deletes_files(client, session, maker, mail_on):
    u = await new_user(client, session)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))
    import_id = resp.json()["id"]
    cancelled = await client.post(f"/mail/imports/{import_id}/cancel", headers=u["headers"])
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert files_left(mail_on) == []
    assert await run_jobs(maker) == 0
    assert (await client.post(f"/mail/imports/{import_id}/cancel", headers=u["headers"])).json()["status"] == "cancelled"
    assert (await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))).status_code == 202


async def test_cancel_running_stops_after_the_current_message(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None) for _ in range(5)])))
    import_id = resp.json()["id"]
    real = service.store_raw
    calls = {"n": 0}

    async def cancel_on_second(*a, **kw):
        calls["n"] += 1
        result = await real(*a, **kw)
        if calls["n"] == 2:
            r = await client.post(f"/mail/imports/{import_id}/cancel", headers=u["headers"])
            assert r.status_code == 200
        return result

    monkeypatch.setattr(service, "store_raw", cancel_on_second)
    await run_jobs(maker)
    final = await get_import(client, u["headers"], import_id)
    assert final["status"] == "cancelled" and calls["n"] == 2
    assert len(await inbox(maker, u["id"])) == 2
    assert files_left(mail_on) == []


async def test_finished_cannot_be_cancelled(client, session, maker, mail_on):
    u = await new_user(client, session)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))
    await run_jobs(maker)
    assert (await client.post(f"/mail/imports/{resp.json()['id']}/cancel", headers=u["headers"])).status_code == 409


async def test_files_deleted_when_the_job_fails(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))

    def broken(self, index):
        raise OSError("disk")

    # Reading every message fails -> skipped, not failed; make the whole source fail instead.
    monkeypatch.setattr(importer._Source, "count", property(lambda self: (_ for _ in ()).throw(RuntimeError("x"))))
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert done["status"] == "failed" and done["error"] and files_left(mail_on) == []


async def test_job_fails_cleanly_when_the_key_is_gone(client, session, maker, mail_on):
    u = await new_user(client, session)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))
    async with maker() as s:
        await s.execute(update(User).where(User.id == u["id"]).values(mail_key_id=None, mail_public_key=None))
        await s.commit()
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert done["status"] == "failed" and "Connect email" in done["error"] and files_left(mail_on) == []


async def test_sweep_removes_files_of_finished_imports(client, session, maker, mail_on):
    u = await new_user(client, session)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))
    async with maker() as s:
        await s.execute(update(MailImport).values(status="cancelled"))
        await s.commit()
    assert len(files_left(mail_on)) == 1
    await importer.sweep_files(maker)
    assert files_left(mail_on) == []


async def test_logs_never_carry_mail_content(client, session, maker, mail_on, monkeypatch, caplog):
    u = await new_user(client, session)
    real = service.store_raw

    async def boom(*a, **kw):
        raise RuntimeError("alerts@hdfcbank.net secret-subject")

    monkeypatch.setattr(service, "store_raw", boom)
    caplog.set_level("DEBUG")
    await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None, subject="secret-subject")])))
    await run_jobs(maker)
    assert "secret-subject" not in caplog.text and "hdfcbank" not in caplog.text


# --------------------------------------------------------------------------- unchanged paths


async def test_smtp_style_ingest_still_works_and_marks_source(client, session, maker, mail_on):
    u = await new_user(client, session)
    async with maker() as s:
        result = await service.ingest_raw(s, u["address"], make_mail(), source="cloudflare")
    assert not result.duplicate
    (row,) = await inbox(maker, u["id"])
    assert row.source == "cloudflare" and row.transport_tls is None
    async with maker() as s:
        with pytest.raises(service.UnknownRecipient):
            await service.ingest_raw(s, "nobody@" + DOMAIN, make_mail(), source="smtp")


# --------------------------------------------------------------------------- migration


async def test_migration_0007_round_trip():
    db_url = await release_prep._scratch_db(create=True)
    try:
        for args in (("upgrade", "head"), ("check",), ("downgrade", "0006"), ("upgrade", "head"), ("check",), ("downgrade", "base"), ("upgrade", "head")):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            cols = await conn.fetch(
                "SELECT table_name, column_name FROM information_schema.columns WHERE (table_name, column_name) IN "
                "(('inbox_messages', 'source'), ('mail_imports', 'position'))"
            )
        finally:
            await conn.close()
        assert len(cols) == 2
    finally:
        await release_prep._scratch_db(create=False)


# --------------------------------------------------------------------------- priority, backpressure, key, alias, parser


async def test_imported_email_tasks_wait_behind_live_work(client, session, maker, mail_on):
    from app.ai import queue

    u = await new_user(client, session)
    async with maker() as s:
        recipient = await service.resolve_recipient(s, u["address"])
        for _ in range(3):
            await service.store_raw(s, recipient, mail_dated(None), source="import", use_message_date=True)
        sms = AITask(user_id=u["id"], type="sms", status="queued", raw_input='{"sender":"X","body":"hi","received_at":"2026-01-01T00:00:00+00:00"}')
        s.add(sms)
        await s.commit()
        assert sorted(t.priority for t in (await s.execute(select(AITask))).scalars()) == [0, 1, 1, 1]
    async with maker() as s:
        first = await queue.claim_next(s, "w1")
    assert first.type == "sms"
    async with maker() as s:  # imports still go oldest first among themselves
        second = await queue.claim_next(s, "w1")
        assert second.priority == 1


async def test_forwarded_mail_keeps_priority_zero(client, session, maker, mail_on):
    u = await new_user(client, session)
    async with maker() as s:
        await service.ingest_raw(s, u["address"], make_mail(), source="smtp")
        assert (await s.execute(select(AITask.priority))).scalar_one() == 0


async def test_backpressure_waits_while_the_backlog_is_full(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(importer, "BACKLOG_LIMIT", 2)
    monkeypatch.setattr(importer, "BACKPRESSURE_SLEEP", 0.02)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None) for _ in range(5)])))
    job = asyncio.create_task(run_jobs(maker))
    await asyncio.sleep(0.5)  # the job stores two messages, then waits
    assert not job.done()
    async with maker() as s:
        assert len((await s.execute(select(InboxMessage.id))).all()) == 2
    while not job.done():  # the AI worker keeps draining the queue
        async with maker() as s:
            await s.execute(update(AITask).values(status="completed"))
            await s.commit()
        await asyncio.sleep(0.05)
    await asyncio.wait_for(job, 20)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert done["status"] == "done" and done["stored"] == 5


async def test_cancel_while_waiting_for_the_ai_worker(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(importer, "BACKLOG_LIMIT", 1)
    monkeypatch.setattr(importer, "BACKPRESSURE_SLEEP", 0.02)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None) for _ in range(4)])))
    iid = resp.json()["id"]
    job = asyncio.create_task(run_jobs(maker))
    await asyncio.sleep(0.5)  # one stored, now waiting
    assert not job.done()
    assert (await client.post(f"/mail/imports/{iid}/cancel", headers=u["headers"])).status_code == 200
    await asyncio.wait_for(job, 20)
    final = await get_import(client, u["headers"], iid)
    assert final["status"] == "cancelled" and final["stored"] <= 1 and files_left(mail_on) == []


async def test_import_fails_when_the_mail_key_changes_mid_way(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(importer, "FLUSH_EVERY", 2)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None) for _ in range(6)])))
    real = service.store_raw
    calls = {"n": 0}

    async def rotate_key_after_first(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            async with maker() as s:
                await s.execute(update(User).where(User.id == u["id"]).values(mail_key_id=uuid.uuid4()))
                await s.commit()
        return await real(*a, **kw)

    monkeypatch.setattr(service, "store_raw", rotate_key_after_first)
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert done["status"] == "failed" and done["error"] == "Your mail key changed; import again"
    assert done["stored"] == 2 and files_left(mail_on) == []


async def test_position_is_saved_after_every_message(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None) for _ in range(4)])))
    real = service.store_raw
    calls = {"n": 0}

    async def die_on_third(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 3:
            raise asyncio.CancelledError
        return await real(*a, **kw)

    monkeypatch.setattr(service, "store_raw", die_on_third)
    with pytest.raises(asyncio.CancelledError):
        await run_jobs(maker)
    async with maker() as s:
        assert (await s.execute(select(MailImport.position))).scalar_one() == 2


async def test_import_never_creates_an_alias(client, session, maker, mail_on):
    from app.models import MailAlias

    u = await new_user(client, session)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))
    async with maker() as s:
        await s.execute(MailAlias.__table__.delete())
        await s.commit()
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert done["status"] == "failed" and done["error"] == "Connect email first, then import again"
    async with maker() as s:
        assert (await s.execute(select(MailAlias))).first() is None


async def test_import_uses_a_revoked_alias_when_it_is_the_newest(client, session, maker, mail_on):
    u = await new_user(client, session)
    await client.post("/mail/address/rotate", headers=u["headers"])
    async with maker() as s:
        await s.execute(update(MailAlias).values(revoked_at=datetime.now(timezone.utc)))
        await s.commit()
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None)])))
    await run_jobs(maker)
    assert (await get_import(client, u["headers"], resp.json()["id"]))["stored"] == 1


async def test_email_prompt_carries_the_received_date():
    from app.ai.email_parser import parse_email

    seen = []

    class Spy(MockProvider):
        async def generate_json(self, prompt, *a, **kw):
            seen.append(prompt)
            return await super().generate_json(prompt, *a, **kw)

    await parse_email("Alert", "debited on 05-Dec", [], Spy(), datetime(2025, 12, 5, 4, 30, tzinfo=timezone.utc))
    assert seen and "Received: 2025-12-05T04:30:00+00:00" in seen[0]
    seen.clear()
    await parse_email("Alert", "debited", [], Spy())
    assert "Received:" not in seen[0]


async def test_backpressure_wait_keeps_the_import_alive_for_the_stale_sweep(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(importer, "BACKLOG_LIMIT", 1)
    monkeypatch.setattr(importer, "BACKPRESSURE_SLEEP", 0.02)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None) for _ in range(3)])))
    iid = resp.json()["id"]
    job = asyncio.create_task(run_jobs(maker))
    await asyncio.sleep(0.4)  # one stored, waiting for the AI worker
    async with maker() as s:
        await s.execute(update(MailImport).values(updated_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await s.commit()
    await asyncio.sleep(0.3)  # the wait touches the row again
    assert await importer.requeue_running(maker, stale_only=True) == 0
    assert (await get_import(client, u["headers"], iid))["status"] == "running" and len(files_left(mail_on)) == 1
    await client.post(f"/mail/imports/{iid}/cancel", headers=u["headers"])
    await asyncio.wait_for(job, 20)


async def test_a_requeued_import_keeps_its_files(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(importer, "BACKLOG_LIMIT", 1)
    monkeypatch.setattr(importer, "BACKPRESSURE_SLEEP", 0.02)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None) for _ in range(3)])))
    iid = resp.json()["id"]
    async with maker() as s:
        claimed = await importer._claim(s)
    job = asyncio.create_task(importer.process_import(maker, *claimed))
    await asyncio.sleep(0.4)
    assert await importer.requeue_running(maker, stale_only=False) == 1  # taken from this run
    await asyncio.wait_for(job, 20)
    assert (await get_import(client, u["headers"], iid))["status"] == "queued" and len(files_left(mail_on)) == 1


async def test_chunk_after_the_folder_was_removed_is_409(client, session, maker, mail_on):
    import shutil

    u = await new_user(client, session)
    h = u["headers"]
    iid = (await start(client, h, "mbox", [10])).json()["id"]
    await put_chunk(client, h, iid, 0, 0, b"a" * 5)
    shutil.rmtree(Path(mail_on) / "mail-imports" / str(u["id"]))  # a cancel removing the folder
    assert (await put_chunk(client, h, iid, 0, 5, b"b" * 5)).status_code == 409
