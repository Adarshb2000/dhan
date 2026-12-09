"""Phase 16.1: Processing page backend (summary, outcome, retry, status)."""

import base64
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai import processing, queue, service
from app.config import settings
from app.models import AITask, InboxMessage, MailAlias, Receipt
from tests.test_phase_12_1 import new_user
from tests.test_review import acct, add_pending, add_task, make_tx, register_other, uid  # noqa: F401

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture
def mail_on(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet
    from tests.test_phase_12_1 import DOMAIN

    monkeypatch.setattr(settings, "mail_domain", DOMAIN)
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))


@pytest.fixture(autouse=True)
def _fresh_health():
    processing.reset_health_cache()
    yield
    processing.reset_health_cache()


async def items(client, headers, **params):
    resp = await client.get("/ai/tasks", headers=headers, params=params)
    assert resp.status_code == 200, resp.text
    return {i["id"]: i for i in resp.json()}


async def raw_task(maker, user_auth, **kw):
    async with maker() as s:
        t = AITask(user_id=uid(user_auth), **kw)
        s.add(t)
        await s.commit()
        return str(t.id)


async def fail_task(maker, tid):
    async with maker() as s:
        await s.execute(update(AITask).where(AITask.id == uuid.UUID(tid)).values(status="failed", error_message="x"))
        await s.commit()


async def status_of(maker, tid):
    async with maker() as s:
        return (await s.execute(select(AITask.status).where(AITask.id == uuid.UUID(tid)))).scalar_one()


# ------------------------------------------------------------------ summary


async def test_summary_per_type(client, user_auth, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    h = user_auth["headers"]
    sms = (
        await client.post(
            "/ai/sms", json={"sender": "X", "body": "A" * 200, "received_at": "2026-01-01T00:00:00Z"}, headers=h
        )
    ).json()
    em = (await client.post("/ai/email", json={"from": "a@b.com", "subject": "Your bill", "body": "b"}, headers=h)).json()
    em2 = (await client.post("/ai/email", json={"from": "a@b.com", "subject": "", "body": "x"}, headers=h)).json()
    rc = (await client.post("/ai/receipt", files={"file": ("shop.png", PNG, "image/png")}, headers=h)).json()
    got = await items(client, h)
    assert got[sms["id"]]["summary"] == "A" * 80
    assert got[em["id"]]["summary"] == "Your bill"
    assert got[em2["id"]]["summary"] == "Email"
    assert got[rc["id"]]["summary"] == "shop.png"
    assert all(i["outcome"] is None for i in got.values())
    one = (await client.get(f"/ai/tasks/{sms['id']}", headers=h)).json()
    assert one["summary"] == "A" * 80 and one["outcome"] is None


async def test_summary_inbox_mail_shows_no_plaintext(client, session, maker, mail_on):
    u = await new_user(client, session)
    async with maker() as s:
        a = (await s.execute(select(MailAlias).where(MailAlias.user_id == u["id"]))).scalars().first()
        sealed = AITask(user_id=u["id"], type="email", status="queued", raw_input=service.ENCRYPTED_PREFIX + "zzzz")
        done = AITask(user_id=u["id"], type="email", status="completed", raw_input=None, parsed_result={"is_transaction": False})
        s.add_all([sealed, done])
        await s.flush()
        for t in (sealed, done):
            s.add(
                InboxMessage(
                    user_id=u["id"], alias_id=a.id, size_bytes=1, key_id=uuid.uuid4(), kind="mail",
                    meta_sealed=b"x", raw_sealed=b"x", ai_task_id=t.id, status="stored",
                )
            )
        await s.commit()
        ids = [str(sealed.id), str(done.id)]
    got = await items(client, u["headers"])
    for tid in ids:
        assert got[tid]["summary"] == "Email from Inbox"
    assert "zzzz" not in json.dumps(got)


# ------------------------------------------------------------------ outcome


async def test_outcomes(client, user_auth, maker, acct):
    h = user_auth["headers"]
    tx_ok = await make_tx(client, user_auth, acct)
    out = {}
    out["transaction"] = await add_task(maker, user_auth, {"amount": "250.00"}, type="sms", linked=tx_ok)
    _, out["review_pending"] = await add_pending(client, user_auth, maker, acct)
    out["review_unlinked"] = await add_task(maker, user_auth, {"unlinked_reason": "no_account_match"}, type="sms")
    out["merged"] = await add_task(maker, user_auth, {"merge": {"merged": True}}, matched=tx_ok)
    out["potential"] = await add_task(maker, user_auth, {"merge": {"merged": False}}, matched=tx_ok)
    out["dismissed"] = await add_task(maker, user_auth, {"unlinked_reason": "not_transaction", "dismissed": True}, type="sms")
    out["none"] = await add_task(maker, user_auth, {"is_transaction": False}, type="sms")
    out["failed"] = await add_task(maker, user_auth, None, type="sms", status="failed")
    out["queued"] = await add_task(maker, user_auth, None, type="sms", status="queued")
    locked = await add_task(maker, user_auth, {"unlinked_reason": "pdf_locked"}, type="receipt")
    async with maker() as s:
        s.add(
            Receipt(
                ai_task_id=uuid.UUID(locked), file_path="/x", file_type="pdf", original_filename="s.pdf",
                needs_password=True,
            )
        )
        await s.commit()
    out["needs_password"] = locked
    got = await items(client, h, limit=100)
    expect = {
        "transaction": "transaction", "review_pending": "review", "review_unlinked": "review", "merged": "merged",
        "potential": "review", "dismissed": "dismissed", "none": "none", "failed": "failed", "queued": None,
        "needs_password": "needs_password",
    }
    for key, want in expect.items():
        assert got[out[key]]["outcome"] == want, key
    assert got[out["transaction"]]["transaction_id"] == tx_ok
    assert got[out["merged"]]["transaction_id"] == tx_ok
    assert got[out["none"]]["transaction_id"] is None


async def test_outcome_agrees_with_review_queue(client, user_auth, maker, acct):
    h = user_auth["headers"]
    await add_task(maker, user_auth, {"unlinked_reason": "missing_amount"}, type="sms")
    await add_pending(client, user_auth, maker, acct)
    count = (await client.get("/review/count", headers=h)).json()
    assert count["pending"] == 2  # Review counts the same two items Processing calls "review"
    got = await items(client, h)
    assert sorted(i["outcome"] for i in got.values()) == ["review", "review"]


# ------------------------------------------------------------------ retry


async def test_retry_failed_requeues(client, user_auth, maker):
    tid = await raw_task(maker, user_auth, type="sms", status="failed", error_message="boom", claimed_by="w", raw_input="{}")
    resp = await client.post(f"/ai/tasks/{tid}/retry", headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "queued" and body["error_message"] is None and body["outcome"] is None
    async with maker() as s:
        t = (await s.execute(select(AITask).where(AITask.id == uuid.UUID(tid)))).scalar_one()
        assert t.claimed_by is None and t.processed_at is None and t.error_message is None
    async with maker() as s:
        claimed = await queue.claim_next(s, "w2")
        assert claimed is not None and str(claimed.id) == tid


async def test_retry_only_failed(client, user_auth, maker):
    h = user_auth["headers"]
    for st in ("queued", "processing", "completed"):
        tid = await raw_task(maker, user_auth, type="sms", status=st, raw_input="{}")
        assert (await client.post(f"/ai/tasks/{tid}/retry", headers=h)).status_code == 409
        assert await status_of(maker, tid) == st
    assert (await client.post(f"/ai/tasks/{uuid.uuid4()}/retry", headers=h)).status_code == 404


async def test_retry_owner_only(client, user_auth, maker):
    tid = await raw_task(maker, user_auth, type="sms", status="failed", raw_input="{}")
    other = await register_other(client)
    assert (await client.post(f"/ai/tasks/{tid}/retry", headers=other)).status_code == 404
    assert await status_of(maker, tid) == "failed"


async def test_requires_auth(client):
    assert (await client.post(f"/ai/tasks/{uuid.uuid4()}/retry")).status_code == 401
    assert (await client.get("/ai/status")).status_code == 401


async def test_retry_rate_limited(client, user_auth, maker, monkeypatch):
    h = user_auth["headers"]
    monkeypatch.setattr(processing, "RETRY_LIMIT", 3)
    ids = [await raw_task(maker, user_auth, type="sms", status="failed", raw_input="{}") for _ in range(4)]
    for tid in ids[:3]:
        assert (await client.post(f"/ai/tasks/{tid}/retry", headers=h)).status_code == 200
    assert (await client.post(f"/ai/tasks/{ids[3]}/retry", headers=h)).status_code == 429
    assert await status_of(maker, ids[3]) == "failed"
    # the limit is per user: another user can still retry
    other = await register_other(client)
    made = (await client.post("/ai/sms", json={"sender": "X", "body": "b", "received_at": "2026-01-01T00:00:00Z"}, headers=other)).json()
    other_id = made["id"]
    await fail_task(maker, other_id)
    assert (await client.post(f"/ai/tasks/{other_id}/retry", headers=other)).status_code == 200


def test_retry_limit_constants():
    assert processing.RETRY_LIMIT == 30 and processing.RETRY_WINDOW == timedelta(hours=1)


async def test_retry_resets_inbox_card(client, session, maker, mail_on):
    u = await new_user(client, session)
    async with maker() as s:
        a = (await s.execute(select(MailAlias).where(MailAlias.user_id == u["id"]))).scalars().first()
        t = AITask(user_id=u["id"], type="email", status="failed", raw_input=service.ENCRYPTED_PREFIX + "zz")
        s.add(t)
        await s.flush()
        m = InboxMessage(
            user_id=u["id"], alias_id=a.id, size_bytes=1, key_id=uuid.uuid4(), kind="mail",
            meta_sealed=b"x", raw_sealed=b"x", ai_task_id=t.id, status="failed",
        )
        s.add(m)
        await s.commit()
        tid, mid = str(t.id), m.id
    assert (await client.post(f"/ai/tasks/{tid}/retry", headers=u["headers"])).status_code == 200
    async with maker() as s:
        assert (await s.execute(select(InboxMessage.status).where(InboxMessage.id == mid))).scalar_one() == "queued"


# ------------------------------------------------------------------ status


def _mock_health(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


@pytest.fixture
def local_models(monkeypatch):
    monkeypatch.setattr(settings, "llm_backend", "openai_compat")
    monkeypatch.setattr(settings, "openai_compat_base_url", "http://llm:8080/v1")
    monkeypatch.setattr(settings, "ocr_backend", "vlm")
    monkeypatch.setattr(settings, "ocr_vlm_base_url", "http://llm:8080/v1")


async def test_status_counts_and_age(client, user_auth, maker):
    h = user_auth["headers"]
    empty = (await client.get("/ai/status", headers=h)).json()
    assert empty["queued"] == 0 and empty["processing"] == 0 and empty["oldest_queued_age_seconds"] is None
    assert empty["models"] == {} and empty["models_healthy"] is True
    old = datetime.now(timezone.utc) - timedelta(minutes=30)
    await raw_task(maker, user_auth, type="sms", status="queued", raw_input="{}", created_at=old)
    await raw_task(maker, user_auth, type="sms", status="queued", raw_input="{}")
    await raw_task(maker, user_auth, type="sms", status="processing", raw_input="{}")
    await raw_task(maker, user_auth, type="sms", status="failed", raw_input="{}")
    body = (await client.get("/ai/status", headers=h)).json()
    assert body["queued"] == 2 and body["processing"] == 1
    assert 1790 <= body["oldest_queued_age_seconds"] <= 1900
    other = await register_other(client)
    ob = (await client.get("/ai/status", headers=other)).json()
    assert ob["queued"] == 0 and ob["processing"] == 0 and ob["oldest_queued_age_seconds"] is None


async def test_status_model_health(client, user_auth, local_models, monkeypatch):
    seen = []

    def handler(req):
        seen.append((req.method, str(req.url)))
        return httpx.Response(200)

    _mock_health(monkeypatch, handler)
    body = (await client.get("/ai/status", headers=user_auth["headers"])).json()
    # One router serves both models: one probe, one entry.
    assert body["models"] == {"llm": "ready"} and body["models_healthy"] is True
    assert seen == [("GET", "http://llm:8080/health"), ("GET", "http://llm:8080/models")]
    await client.get("/ai/status", headers=user_auth["headers"])
    assert len(seen) == 2  # cached


@pytest.mark.parametrize(
    "text_status, expected",
    [
        ({"value": "loaded"}, "ready"),
        ({"value": "sleeping"}, "ready"),
        ({"value": "unloaded"}, "ready"),
        ({"value": "loading"}, "idle"),  # first download or a swap
        ({"value": "unloaded", "exit_code": 1, "failed": True}, "down"),  # no network, out of memory
    ],
)
async def test_status_maps_router_model_state(client, user_auth, local_models, monkeypatch, text_status, expected):
    def handler(req):
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "ggml-org/GLM-OCR-GGUF:Q8_0", "status": {"value": "loading"}},  # cache entry: ignored
                    {"id": "ocr", "status": {"value": "unloaded"}},
                    {"id": "text", "status": text_status},
                ]
            },
        )

    _mock_health(monkeypatch, handler)
    body = (await client.get("/ai/status", headers=user_auth["headers"])).json()
    assert body["models"] == {"llm": expected}
    assert body["models_healthy"] is (expected != "down")


async def test_status_model_down_and_cache_expiry(client, user_auth, local_models, monkeypatch):
    h = user_auth["headers"]
    calls = []

    def handler(req):
        calls.append(1)
        raise httpx.ConnectError("refused")

    _mock_health(monkeypatch, handler)
    body = (await client.get("/ai/status", headers=h)).json()
    assert body["models"] == {"llm": "down"} and body["models_healthy"] is False
    n = len(calls)
    await client.get("/ai/status", headers=h)
    assert len(calls) == n
    stamp, value = processing._health_cache
    processing._health_cache = (stamp - 16, value)
    await client.get("/ai/status", headers=h)
    assert len(calls) == 2 * n


async def test_status_no_probe_for_remote_or_inprocess(client, user_auth, monkeypatch):
    monkeypatch.setattr(settings, "llm_backend", "openai_compat")
    monkeypatch.setattr(settings, "openai_compat_base_url", "https://openrouter.ai/api/v1")
    monkeypatch.setattr(settings, "ocr_backend", "paddle")

    def handler(req):
        raise AssertionError("must not probe")

    _mock_health(monkeypatch, handler)
    body = (await client.get("/ai/status", headers=user_auth["headers"])).json()
    assert body["models"] == {} and body["models_healthy"] is True


# ------------------------------------------------------------------ isolation


async def test_isolation(client, user_auth, maker):
    tid = await raw_task(maker, user_auth, type="sms", status="failed", raw_input=json.dumps({"body": "mine"}))
    other = await register_other(client)
    assert (await client.get("/ai/tasks", headers=other)).json() == []
    assert (await client.get(f"/ai/tasks/{tid}", headers=other)).status_code == 404
    assert (await client.post(f"/ai/tasks/{tid}/retry", headers=other)).status_code == 404


# ------------------------------------------------------------------ round 2


async def test_email_with_chained_receipts_outcome(client, user_auth, maker):
    h = user_auth["headers"]
    chained = await raw_task(
        maker, user_auth, type="email", status="completed", raw_input="{}",
        parsed_result={"is_transaction": False, "receipt_task_ids": [str(uuid.uuid4())]},
    )
    plain = await raw_task(maker, user_auth, type="email", status="completed", raw_input="{}", parsed_result={"is_transaction": False})
    got = await items(client, h)
    assert got[chained]["outcome"] == "receipts" and got[chained]["transaction_id"] is None
    assert got[plain]["outcome"] == "none"


async def test_receipt_chained_from_inbox_summary(client, session, maker, mail_on):
    u = await new_user(client, session)
    async with maker() as s:
        a = (await s.execute(select(MailAlias).where(MailAlias.user_id == u["id"]))).scalars().first()
        rc = AITask(user_id=u["id"], type="receipt", status="queued")
        own = AITask(user_id=u["id"], type="receipt", status="queued")
        s.add_all([rc, own])
        await s.flush()
        s.add_all([
            Receipt(ai_task_id=rc.id, file_path="/x", file_type="pdf", original_filename="bill.pdf"),
            Receipt(ai_task_id=own.id, file_path="/y", file_type="pdf", original_filename="mine.pdf"),
        ])
        mail = AITask(
            user_id=u["id"], type="email", status="completed", raw_input=None,
            parsed_result={"receipt_task_ids": [str(rc.id)]},
        )
        s.add(mail)
        await s.flush()
        s.add(
            InboxMessage(
                user_id=u["id"], alias_id=a.id, size_bytes=1, key_id=uuid.uuid4(), kind="mail",
                meta_sealed=b"x", raw_sealed=b"x", ai_task_id=mail.id, status="processed",
            )
        )
        await s.commit()
        rc_id, own_id = str(rc.id), str(own.id)
    got = await items(client, u["headers"])
    assert got[rc_id]["summary"] == "Attachment from Inbox: bill.pdf"
    assert got[own_id]["summary"] == "mine.pdf"


@pytest.mark.parametrize(
    "raw,expect",
    [
        ("ConnectError: All connection attempts failed", "The local model was not reachable"),
        ("ConnectTimeout: ", "The local model was not reachable"),
        ("ReadTimeout: ", "The model took too long."),
        ("TimeoutError: ", "The model took too long."),
        ("ValueError: bad json", "Could not read it."),
        (None, "Could not read it."),
    ],
)
def test_failure_reason(raw, expect):
    assert processing.failure_reason(raw).startswith(expect)


async def test_failed_item_has_reason_and_raw(client, user_auth, maker):
    tid = await raw_task(
        maker, user_auth, type="sms", status="failed", raw_input="{}", error_message="ConnectError: All connection attempts failed"
    )
    ok = await raw_task(maker, user_auth, type="sms", status="completed", raw_input="{}", parsed_result={})
    got = await items(client, user_auth["headers"])
    assert got[tid]["reason"].startswith("The local model was not reachable")
    assert got[tid]["error_message"].startswith("ConnectError")
    assert got[ok]["reason"] is None


async def test_concurrent_health_probes_once(client, user_auth, local_models, monkeypatch):
    import asyncio

    calls = []

    async def slow(request):
        calls.append(request.url.host)
        await asyncio.sleep(0.05)
        return httpx.Response(200)

    _mock_health(monkeypatch, slow)
    h = user_auth["headers"]
    rs = await asyncio.gather(*(client.get("/ai/status", headers=h) for _ in range(5)))
    assert all(r.status_code == 200 for r in rs)
    assert calls == ["llm", "llm"]  # /health, then /models


async def test_list_statement_count_is_flat(client, user_auth, maker, test_engine):
    h = user_auth["headers"]
    async with maker() as s:
        for i in range(60):
            s.add(AITask(user_id=uid(user_auth), type=["sms", "email", "receipt"][i % 3], status="completed",
                         raw_input="{}", parsed_result={}))
        await s.commit()
    count = 0

    def bump(*args, **kwargs):
        nonlocal count
        count += 1

    event.listen(test_engine.sync_engine, "before_cursor_execute", bump)
    try:
        resp = await client.get("/ai/tasks", headers=h, params={"limit": 100})
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", bump)
    assert resp.status_code == 200 and len(resp.json()) == 60
    assert count <= 8, count
