"""POST /ai/receipt and GET /ai/receipts/{id}/file."""

import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.ai import service as ai_service
from app.ai.receipt_processor import detect_file_type
from app.config import settings
from app.models import AITask, Receipt
from tests.pdf_fixtures import text_pdf

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
HEIC = b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64
PDF = text_pdf("hello")


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


def upload(client, headers, name, content, ctype="application/octet-stream"):
    return client.post("/ai/receipt", files={"file": (name, content, ctype)}, headers=headers)


def test_detect_file_type_by_magic_bytes():
    assert detect_file_type(PDF[:16]) == ("pdf", "pdf")
    assert detect_file_type(JPEG[:16]) == ("jpg", "image")
    assert detect_file_type(PNG[:16]) == ("png", "image")
    assert detect_file_type(HEIC[:16]) == ("heic", "image")
    assert detect_file_type(b"\x00\x00\x00\x18ftypmp42" + b"\0" * 8) is None
    assert detect_file_type(b"hello world, text") is None
    assert detect_file_type(b"") is None


@pytest.mark.parametrize("content,ext,ftype", [(PDF, "pdf", "pdf"), (JPEG, "jpg", "image"), (PNG, "png", "image"), (HEIC, "heic", "image")])
async def test_upload_accepts_each_type(client, user_auth, data_dir, session, content, ext, ftype):
    resp = await upload(client, user_auth["headers"], "my receipt.bin", content)
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["type"] == "receipt" and body["status"] == "queued"
    receipt = (await session.execute(select(Receipt).where(Receipt.ai_task_id == uuid.UUID(body["id"])))).scalar_one()
    path = Path(receipt.file_path)
    uid = user_auth["user"]["id"]
    assert path.parent == data_dir / "receipts" / uid
    assert path.suffix == "." + ext and uuid.UUID(path.stem)
    assert path.read_bytes() == content
    assert receipt.file_type == ftype and receipt.original_filename == "my receipt.bin"
    task = (await session.execute(select(AITask).where(AITask.id == uuid.UUID(body["id"])))).scalar_one()
    assert task.user_id == uuid.UUID(uid) and task.status == "queued"


async def test_misnamed_pdf_is_a_pdf_and_text_file_is_415(client, user_auth, session):
    ok = await upload(client, user_auth["headers"], "photo.jpg", PDF, "image/jpeg")
    assert ok.status_code == 202
    receipt = (await session.execute(select(Receipt).where(Receipt.ai_task_id == uuid.UUID(ok.json()["id"])))).scalar_one()
    assert receipt.file_type == "pdf" and receipt.file_path.endswith(".pdf")
    bad = await upload(client, user_auth["headers"], "receipt.pdf", b"just some text", "application/pdf")
    assert bad.status_code == 415
    empty = await upload(client, user_auth["headers"], "x.png", b"", "image/png")
    assert empty.status_code == 415


async def test_original_name_is_sanitised_and_not_used_for_storage(client, user_auth, session, data_dir):
    resp = await upload(client, user_auth["headers"], "../../etc/passwd.png", PNG)
    assert resp.status_code == 202
    receipt = (await session.execute(select(Receipt))).scalar_one()
    assert receipt.original_filename == "passwd.png"
    assert Path(receipt.file_path).parent == data_dir / "receipts" / user_auth["user"]["id"]


async def test_size_cap_is_413_and_nothing_stored(client, user_auth, monkeypatch, data_dir, session):
    monkeypatch.setattr(settings, "max_attachment_bytes", 1000)
    resp = await upload(client, user_auth["headers"], "big.png", PNG + b"\0" * 1000)
    assert resp.status_code == 413
    assert (await session.execute(select(Receipt))).first() is None
    assert not list(data_dir.rglob("*.png"))
    ok = await upload(client, user_auth["headers"], "ok.png", PNG)
    assert ok.status_code == 202


async def test_huge_declared_body_is_rejected_by_middleware(client, user_auth, monkeypatch):
    monkeypatch.setattr(settings, "max_attachment_bytes", 1000)
    resp = await upload(client, user_auth["headers"], "big.png", PNG + b"\0" * (2 * 1024 * 1024))
    assert resp.status_code == 413


async def test_upload_requires_auth(client):
    resp = await client.post("/ai/receipt", files={"file": ("a.png", PNG, "image/png")})
    assert resp.status_code in (401, 403)


async def test_file_removed_when_db_write_fails(user_auth, data_dir, test_engine, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    async with maker() as s:
        async def boom():
            raise RuntimeError("db down")

        monkeypatch.setattr(s, "commit", boom)
        with pytest.raises(RuntimeError):
            await ai_service.upload_receipt(s, uuid.UUID(user_auth["user"]["id"]), "a.png", PNG)
    assert not [p for p in data_dir.rglob("*") if p.is_file()]
    async with maker() as s:
        assert (await s.execute(select(AITask))).first() is None


async def test_file_endpoint_serves_only_to_owner(client, user_auth, data_dir):
    resp = await upload(client, user_auth["headers"], "a.pdf", PDF)
    task_id = resp.json()["id"]
    got = await client.get(f"/ai/receipts/{task_id}/file", headers=user_auth["headers"])
    assert got.status_code == 200 and got.content == PDF
    assert got.headers["content-type"] == "application/pdf"

    other = await client.post(
        "/auth/register",
        json={"email": "o@example.com", "password": "password123", "name": "Other", "default_currency": "INR"},
    )
    other_headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
    assert (await client.get(f"/ai/receipts/{task_id}/file", headers=other_headers)).status_code == 404
    assert (await client.get(f"/ai/receipts/{uuid.uuid4()}/file", headers=user_auth["headers"])).status_code == 404
    assert (await client.get(f"/ai/receipts/{task_id}/file")).status_code in (401, 403)


async def test_file_endpoint_404_when_path_escapes_receipts_dir(client, user_auth, session, tmp_path):
    resp = await upload(client, user_auth["headers"], "a.pdf", PDF)
    task_id = uuid.UUID(resp.json()["id"])
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(PDF)
    receipt = (await session.execute(select(Receipt).where(Receipt.ai_task_id == task_id))).scalar_one()
    receipt.file_path = str(outside)
    await session.commit()
    assert (await client.get(f"/ai/receipts/{task_id}/file", headers=user_auth["headers"])).status_code == 404
