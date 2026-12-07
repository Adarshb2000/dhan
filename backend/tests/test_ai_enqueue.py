"""POST /ai/sms, POST /ai/email, GET /ai/tasks — enqueue only, nothing is parsed here."""

import base64
import json
import uuid

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import AITask, Transaction

SMS = {
    "sender": "HDFCBK",
    "body": "Rs.100.00 debited from a/c **1234 on 05-12-25 to VPA shop@upi",
    "received_at": "2025-12-05T10:00:00Z",
}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


async def second_user_headers(client):
    resp = await client.post(
        "/auth/register",
        json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"},
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def test_sms_enqueue_returns_202_and_queued_row(client, user_auth, session):
    resp = await client.post("/ai/sms", json=SMS, headers=user_auth["headers"])
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "queued" and body["type"] == "sms"
    assert body["parsed_result"] is None and body["linked_transaction_id"] is None

    task = (await session.execute(select(AITask).where(AITask.id == uuid.UUID(body["id"])))).scalar_one()
    assert task.status == "queued" and task.user_id == uuid.UUID(user_auth["user"]["id"])
    raw = json.loads(task.raw_input)
    assert raw["sender"] == "HDFCBK" and raw["body"] == SMS["body"]
    # no parsing happened in the request
    assert task.parsed_result is None and task.claimed_by is None
    assert (await session.execute(select(Transaction))).scalars().all() == []


@pytest.mark.parametrize("path,payload", [("/ai/sms", SMS), ("/ai/email", {"from": "a@b.com"})])
async def test_enqueue_requires_auth(client, path, payload):
    assert (await client.post(path, json=payload)).status_code == 401
    assert (await client.get("/ai/tasks")).status_code == 401


async def test_sms_validation(client, user_auth):
    resp = await client.post("/ai/sms", json={"sender": "X"}, headers=user_auth["headers"])
    assert resp.status_code == 422


async def test_email_enqueue_without_attachments(client, user_auth, session, data_dir):
    resp = await client.post(
        "/ai/email",
        json={"from": "alerts@bank.com", "subject": "Alert", "body": "Spent 100"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["type"] == "email" and resp.json()["status"] == "queued"
    task = (await session.execute(select(AITask))).scalar_one()
    raw = json.loads(task.raw_input)
    assert raw["from"] == "alerts@bank.com" and raw["attachments"] == []
    assert not (data_dir / "receipts").exists()


async def test_email_attachment_saved_and_recorded(client, user_auth, session, data_dir):
    pdf = b"%PDF-1.4 fake"
    resp = await client.post(
        "/ai/email",
        json={
            "from": "a@b.com",
            "subject": "Receipt",
            "body": "see attached",
            "attachments": [{"filename": "receipt.pdf", "content_base64": b64(pdf)}],
        },
        headers=user_auth["headers"],
    )
    assert resp.status_code == 202, resp.text
    task_id = resp.json()["id"]
    saved = data_dir / "receipts" / task_id / "receipt.pdf"
    assert saved.read_bytes() == pdf
    task = (await session.execute(select(AITask))).scalar_one()
    att = json.loads(task.raw_input)["attachments"][0]
    assert att["path"] == str(saved.resolve()) and att["size"] == len(pdf)
    assert att["content_type"] == "application/pdf"
    assert "content_base64" not in task.raw_input


@pytest.mark.parametrize(
    "evil,expected",
    [
        ("../../etc/passwd", "passwd"),
        ("/abs/path/secret.txt", "secret.txt"),
        ("..", "attachment"),
        (".", "attachment"),
        ("", "attachment"),
        ("..\\..\\win.ini", "win.ini"),
        ("a\x00b.pdf", "ab.pdf"),
        ("we ird*name?.png", "we_ird_name_.png"),
    ],
)
async def test_attachment_traversal_stays_inside_task_dir(client, user_auth, data_dir, evil, expected):
    resp = await client.post(
        "/ai/email",
        json={"from": "a@b.com", "attachments": [{"filename": evil, "content_base64": b64(b"x")}]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 202, resp.text
    task_dir = (data_dir / "receipts" / resp.json()["id"]).resolve()
    files = list(task_dir.iterdir())
    assert [f.name for f in files] == [expected]
    # nothing was written anywhere else under data_dir, and nothing escaped it
    all_files = [p for p in data_dir.rglob("*") if p.is_file()]
    assert all(task_dir in p.resolve().parents for p in all_files)
    assert not (data_dir.parent / "etc").exists()


async def test_duplicate_filenames_do_not_overwrite(client, user_auth, data_dir):
    resp = await client.post(
        "/ai/email",
        json={
            "from": "a@b.com",
            "attachments": [
                {"filename": "r.pdf", "content_base64": b64(b"one")},
                {"filename": "r.pdf", "content_base64": b64(b"two")},
            ],
        },
        headers=user_auth["headers"],
    )
    task_dir = data_dir / "receipts" / resp.json()["id"]
    assert sorted(p.read_bytes() for p in task_dir.iterdir()) == [b"one", b"two"]


async def test_oversize_attachments_413_and_nothing_enqueued(client, user_auth, session, data_dir, monkeypatch):
    monkeypatch.setattr(settings, "max_attachment_bytes", 100)
    resp = await client.post(
        "/ai/email",
        json={
            "from": "a@b.com",
            "attachments": [
                {"filename": "a.bin", "content_base64": b64(b"x" * 60)},
                {"filename": "b.bin", "content_base64": b64(b"x" * 60)},  # total 120 > 100
            ],
        },
        headers=user_auth["headers"],
    )
    assert resp.status_code == 413
    assert (await session.execute(select(AITask))).scalars().all() == []
    assert not (data_dir / "receipts").exists()


async def test_attachment_exactly_at_limit_ok(client, user_auth, data_dir, monkeypatch):
    monkeypatch.setattr(settings, "max_attachment_bytes", 100)
    resp = await client.post(
        "/ai/email",
        json={"from": "a@b.com", "attachments": [{"filename": "a.bin", "content_base64": b64(b"x" * 100)}]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 202


async def test_invalid_base64_422(client, user_auth, session, data_dir):
    resp = await client.post(
        "/ai/email",
        json={"from": "a@b.com", "attachments": [{"filename": "a.pdf", "content_base64": "!!!not base64!!!"}]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 422
    assert (await session.execute(select(AITask))).scalars().all() == []


async def test_list_tasks_scoped_filtered_newest_first(client, user_auth, data_dir):
    other = await second_user_headers(client)
    ids = []
    for _ in range(3):
        ids.append((await client.post("/ai/sms", json=SMS, headers=user_auth["headers"])).json()["id"])
    await client.post("/ai/email", json={"from": "a@b.com"}, headers=user_auth["headers"])
    await client.post("/ai/sms", json=SMS, headers=other)

    resp = await client.get("/ai/tasks", headers=user_auth["headers"])
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) == 4
    assert [i["type"] for i in items] == ["email", "sms", "sms", "sms"]  # newest first
    assert [i["id"] for i in items[1:]] == ids[::-1]

    only_sms = (await client.get("/ai/tasks?type=sms", headers=user_auth["headers"])).json()
    assert len(only_sms) == 3
    assert (await client.get("/ai/tasks?status=completed", headers=user_auth["headers"])).json() == []
    page = (await client.get("/ai/tasks?limit=2&offset=1", headers=user_auth["headers"])).json()
    assert [i["id"] for i in page] == [items[1]["id"], items[2]["id"]]
    assert (await client.get("/ai/tasks?status=bogus", headers=user_auth["headers"])).status_code == 422
    assert (await client.get("/ai/tasks?limit=0", headers=user_auth["headers"])).status_code == 422


async def test_get_task_scoping(client, user_auth):
    other = await second_user_headers(client)
    task_id = (await client.post("/ai/sms", json=SMS, headers=user_auth["headers"])).json()["id"]
    assert (await client.get(f"/ai/tasks/{task_id}", headers=user_auth["headers"])).status_code == 200
    assert (await client.get(f"/ai/tasks/{task_id}", headers=other)).status_code == 404
    assert (await client.get(f"/ai/tasks/{uuid.uuid4()}", headers=other)).status_code == 404
    assert (await client.get("/ai/tasks", headers=other)).json() == []


# ---------------------------------------------------------------- fix round


async def test_long_attachment_name_truncated_keeping_extension(client, user_auth, data_dir):
    resp = await client.post(
        "/ai/email",
        json={"from": "a@b.com", "attachments": [{"filename": "x" * 300 + ".pdf", "content_base64": b64(b"%PDF")}]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 202, resp.text
    (f,) = (data_dir / "receipts" / resp.json()["id"]).iterdir()
    assert len(f.name) == 150 and f.name.endswith(".pdf")


async def test_write_failure_cleans_up_and_maps_errors(client, user_auth, session, data_dir, monkeypatch):
    import errno

    from app.ai import service as ai_service

    real = ai_service._write_files

    def boom(code):
        def inner(directory, files):
            real(directory, files)  # directory + file really exist when it blows up
            raise OSError(code, "synthetic")
        return inner

    payload = {"from": "a@b.com", "attachments": [{"filename": "a.pdf", "content_base64": b64(b"x")}]}
    for code, expected in ((errno.ENOSPC, 507), (errno.ENAMETOOLONG, 422)):
        monkeypatch.setattr(ai_service, "_write_files", boom(code))
        resp = await client.post("/ai/email", json=payload, headers=user_auth["headers"])
        assert resp.status_code == expected, resp.text
        assert not (data_dir / "receipts").exists() or list((data_dir / "receipts").iterdir()) == []
    assert (await session.execute(select(AITask))).scalars().all() == []


async def test_db_failure_after_write_removes_directory(client, user_auth, data_dir, monkeypatch):
    from app.ai import service as ai_service

    async def broken(session, task):
        raise RuntimeError("db down")

    monkeypatch.setattr(ai_service, "_insert_task", broken)
    payload = {"from": "a@b.com", "attachments": [{"filename": "a.pdf", "content_base64": b64(b"x")}]}
    with pytest.raises(RuntimeError):
        await client.post("/ai/email", json=payload, headers=user_auth["headers"])
    assert list((data_dir / "receipts").iterdir()) == []


async def test_content_length_precheck(client, user_auth, data_dir, monkeypatch):
    # Content-Length pre-check (middleware, before the body is parsed)
    monkeypatch.setattr(settings, "max_attachment_bytes", 100)
    big = {"from": "a@b.com", "body": "x" * (4 * 1024 * 1024 + 200)}
    resp = await client.post("/ai/email", json=big, headers=user_auth["headers"])
    assert resp.status_code == 413
    small = await client.post("/ai/email", json={"from": "a@b.com"}, headers=user_auth["headers"])
    assert small.status_code == 202


def test_schema_rejects_oversized_base64_string():
    import math

    from pydantic import ValidationError

    from app.ai.schemas import _MAX_B64, AttachmentIn

    assert _MAX_B64 >= 4 * math.ceil(settings.max_attachment_bytes / 3) + 4
    with pytest.raises(ValidationError):
        AttachmentIn(filename="a", content_base64="A" * (_MAX_B64 + 1))


async def test_mime_wrapped_base64_accepted(client, user_auth, data_dir):
    content = bytes(range(256)) * 10
    wrapped = base64.encodebytes(content).decode()
    assert "\n" in wrapped
    resp = await client.post(
        "/ai/email",
        json={"from": "a@b.com", "attachments": [{"filename": "a.bin", "content_base64": wrapped}]},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 202, resp.text
    (f,) = (data_dir / "receipts" / resp.json()["id"]).iterdir()
    assert f.read_bytes() == content
    bad = await client.post(
        "/ai/email",
        json={"from": "a@b.com", "attachments": [{"filename": "a.bin", "content_base64": "AA AA"}]},
        headers=user_auth["headers"],
    )
    assert bad.status_code == 422  # spaces are still invalid; only CR/LF are stripped


async def test_chunked_body_over_limit_gets_413(client, user_auth, monkeypatch):
    monkeypatch.setattr(settings, "max_attachment_bytes", 100)  # limit = 150 + 4 MiB

    async def chunks():  # no Content-Length: chunked transfer
        for _ in range(5):
            yield b"x" * (1024 * 1024)

    headers = {**user_auth["headers"], "content-type": "application/json"}
    resp = await client.post("/ai/email", content=chunks(), headers=headers)
    assert resp.status_code == 413


async def test_small_chunked_body_still_works(client, user_auth, data_dir):
    async def chunks():
        yield b'{"from": "a@b'
        yield b'.com"}'

    headers = {**user_auth["headers"], "content-type": "application/json"}
    assert (await client.post("/ai/email", content=chunks(), headers=headers)).status_code == 202


def test_dot_only_after_truncation_becomes_attachment():
    from app.ai.service import safe_filename

    assert safe_filename("." * 160 + "x" * 30) == "attachment"
    assert safe_filename("." * 300) == "attachment"
    assert safe_filename("a" * 300 + ".pdf").endswith(".pdf")
