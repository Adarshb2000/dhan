"""Phase 17.2 - model-aware AI queue: claim order, two-stage receipts, stale recovery, retry (mocked providers only)."""

import logging
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai import queue
from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.worker_main import ModelState, run_once
from app.config import settings
from app.models import AITask
from tests import test_release_prep as release_prep
from tests.pdf_fixtures import blank_pdf, encrypt, text_pdf
from tests.test_phase_16_3 import NO_TABLE_TEXT, _mixed_pdf, get_import, make_account, model_llm, page_tasks, storage, upload_ok  # noqa: F401
from tests.test_receipt_flow import STRUCT_KEY, add_receipt, count_tx, llm_for, task_of, uid


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def acct(client, user_auth):
    resp = await client.post(
        "/accounts",
        json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1000.00"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def now():
    return datetime.now(timezone.utc)


CARD_OCR = "Fresh Mart\nTotal 250.00\nCard XXXX1234"


async def make(maker, user_auth, model, *, priority=0, age=0, waited=None, type_="sms", status="queued"):
    """A queued task. ``age``: minutes since created_at; ``waited``: minutes since queued_at (default: age).
    Times are taken from the DB clock, the one claim_next compares against (a Docker VM clock can drift)."""
    base = await db_now(maker)
    task = AITask(
        user_id=uid(user_auth),
        type=type_,
        status=status,
        model=model,
        priority=priority,
        raw_input="{}",
        created_at=base - timedelta(minutes=age),
        queued_at=base - timedelta(minutes=age if waited is None else waited),
    )
    async with maker() as s:
        s.add(task)
        await s.commit()
    return task.id


async def db_now(maker):
    async with maker() as s:
        return (await s.execute(select(func.now()))).scalar_one()


async def claim(maker, current=None, held_min=30):
    # The worker measures how long it held a model on its own clock (ModelState), as queue.claim_next does.
    held_since = None if current is None else now() - timedelta(minutes=held_min)
    async with maker() as s:
        task = await queue.claim_next(s, "w", current, held_since)
    return None if task is None else task.id


async def row(maker, task_id):
    async with maker() as s:
        return (
            await s.execute(
                select(
                    AITask.status, AITask.model, AITask.ocr_text, AITask.error_message, AITask.queued_at, AITask.created_at
                ).where(AITask.id == task_id)
            )
        ).one()


# ------------------------------------------------------------------ defaults


async def test_new_tasks_get_their_model(client, user_auth, acct, maker, data_dir):
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    sms = await client.post(
        "/ai/sms",
        json={"sender": "HDFCBK", "body": "Rs 5 debited a/c **1234", "received_at": "2025-12-05T10:00:00Z"},
        headers=user_auth["headers"],
    )
    email = await client.post("/ai/email", json={"from": "a@b.c", "subject": "s", "body": "b"}, headers=user_auth["headers"])
    up = await client.post(
        "/ai/receipt", files={"file": ("r.png", b"\x89PNG\r\n\x1a\n" + b"0" * 20, "image/png")}, headers=user_auth["headers"]
    )
    assert up.status_code == 202, up.text
    assert (await row(maker, rid)).model == "ocr"
    assert (await row(maker, uuid.UUID(sms.json()["id"]))).model == "text"
    assert (await row(maker, uuid.UUID(email.json()["id"]))).model == "text"
    assert (await row(maker, uuid.UUID(up.json()["id"]))).model == "ocr"


# ------------------------------------------------------------------ claim order


async def test_without_a_current_model_the_order_is_priority_then_age(client, user_auth, maker):
    old_import = await make(maker, user_auth, "ocr", priority=1, age=30)
    live_new = await make(maker, user_auth, "text", age=1)
    live_old = await make(maker, user_auth, "ocr", age=5)
    assert [await claim(maker), await claim(maker), await claim(maker)] == [live_old, live_new, old_import]


async def test_live_task_of_the_current_model_goes_first(client, user_auth, maker):
    await make(maker, user_auth, "ocr", age=9)  # older live task of the other model
    await make(maker, user_auth, "text", priority=1, age=9)
    live_text = await make(maker, user_auth, "text", age=1)
    assert await claim(maker, "text") == live_text


async def test_live_task_of_the_other_model_beats_bulk_of_the_current_model(client, user_auth, maker):
    await make(maker, user_auth, "text", priority=1, age=9)
    live_ocr = await make(maker, user_auth, "ocr", age=1)
    assert await claim(maker, "text") == live_ocr


async def test_any_task_of_the_current_model_beats_bulk_of_the_other_model(client, user_auth, maker):
    await make(maker, user_auth, "ocr", priority=1, age=9)
    bulk_text = await make(maker, user_auth, "text", priority=1, age=1)
    assert await claim(maker, "text") == bulk_text


async def test_the_other_model_is_used_when_the_current_has_nothing(client, user_auth, maker):
    only = await make(maker, user_auth, "ocr", priority=1)
    assert await claim(maker, "text") == only
    assert await claim(maker, "text") is None


async def test_order_within_a_model_is_priority_created_at_id(client, user_auth, maker):
    later = await make(maker, user_auth, "text", priority=1, age=1)
    earlier = await make(maker, user_auth, "text", priority=1, age=4)
    live = await make(maker, user_auth, "text", age=0)
    assert [await claim(maker, "text") for _ in range(3)] == [live, earlier, later]


async def test_the_other_model_wins_after_waiting_ten_minutes(client, user_auth, maker):
    await make(maker, user_auth, "text", age=1)
    overdue = await make(maker, user_auth, "ocr", priority=1, age=11)
    assert await claim(maker, "text") == overdue


async def test_the_other_model_does_not_win_before_ten_minutes(client, user_auth, maker):
    mine = await make(maker, user_auth, "text", priority=1, age=1)
    await make(maker, user_auth, "ocr", priority=1, age=9)
    assert await claim(maker, "text") == mine


async def test_waiting_counts_from_queued_at_not_created_at(client, user_auth, maker):
    """A receipt read 20 minutes after it was uploaded has only just started waiting for the text model."""
    mine = await make(maker, user_auth, "ocr", priority=1, age=1)
    await make(maker, user_auth, "text", priority=1, age=20, waited=0)
    assert await claim(maker, "ocr") == mine


async def test_both_models_backlogged_do_not_swap_after_a_minute(client, user_auth, maker):
    """Old work in both models, the model held for 61 s: the worker stays on it, claim after claim."""
    texts = [await make(maker, user_auth, "text", priority=1, age=30 - i) for i in range(3)]
    await make(maker, user_auth, "ocr", priority=1, age=30)
    assert [await claim(maker, "text", held_min=61 / 60) for _ in range(3)] == texts


async def test_a_switch_is_forced_only_after_the_model_was_held_ten_minutes(client, user_auth, maker):
    await make(maker, user_auth, "text", priority=1, age=30)
    other = await make(maker, user_auth, "ocr", priority=1, age=30)
    assert await claim(maker, "text", held_min=9.9) != other
    await make(maker, user_auth, "text", priority=1, age=30)
    assert await claim(maker, "text", held_min=10.1) == other


async def test_a_live_receipt_is_not_starved_by_an_import(client, user_auth, acct, maker, data_dir):
    """Imported mail (bulk text work) is queued; a live receipt arrives. Its two stages run before the import."""
    imports = [await make(maker, user_auth, "text", priority=1, age=3 - i) for i in range(2)]
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    state, ocr, llm = ModelState(), MockOCRProvider(CARD_OCR), llm_for()
    state.used("text")  # the text model is loaded
    assert await run_once(maker, "w1", llm, ocr, state)  # the live receipt first, though the model is "wrong"
    assert (await row(maker, rid)).model == "text" and state.model == "ocr"
    assert await run_once(maker, "w1", llm, ocr, state)  # its text stage, ahead of both imports
    assert (await row(maker, rid)).status == "completed"
    for i in imports:
        assert (await row(maker, i)).status == "queued"
    assert state.model == "text"


async def test_a_mixed_queue_swaps_models_rarely(client, user_auth, acct, maker, data_dir):
    """Four receipts are queued: all four are read, then all four structured. One swap, not seven."""
    for i in range(4):
        await add_receipt(maker, uid(user_auth), data_dir, filename=f"r{i}.jpg")
    ocr, llm, state = MockOCRProvider(CARD_OCR), llm_for(), ModelState()
    used = []
    real = state.used
    state.used = lambda m: (used.append(m), real(m))[1]
    while await run_once(maker, "w1", llm, ocr, state):
        pass
    switches = sum(1 for a, b in zip(used, used[1:]) if a != b)
    assert used.count("ocr") == 4 and used.count("text") == 4
    assert switches == 1


# ------------------------------------------------------------------ two-stage receipts


async def test_image_receipt_runs_in_two_stages(client, user_auth, acct, maker, data_dir):
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    t0 = await row(maker, rid)
    ocr, llm = MockOCRProvider(CARD_OCR), llm_for()
    assert await run_once(maker, "w1", llm, ocr) is True
    mid = await row(maker, rid)
    assert (mid.status, mid.model, mid.ocr_text) == ("queued", "text", CARD_OCR)
    assert mid.created_at == t0.created_at and mid.queued_at > t0.queued_at
    assert len(ocr.calls) == 1
    assert not llm.calls  # the text model has not run yet
    assert await count_tx(maker) == 0
    resp = await client.get("/ai/tasks", params={"status": "queued"}, headers=user_auth["headers"])
    assert [t["stage"] for t in resp.json()] == ["text"]
    assert await run_once(maker, "w1", llm, ocr) is True
    done = await row(maker, rid)
    assert (done.status, done.ocr_text) == ("completed", None)
    assert len(ocr.calls) == 1  # the second stage never reads the image again
    assert await count_tx(maker) == 1


async def test_queued_receipt_shows_its_stage(client, user_auth, acct, maker, data_dir):
    await add_receipt(maker, uid(user_auth), data_dir)
    sms = await client.post(
        "/ai/sms",
        json={"sender": "HDFCBK", "body": "Rs 5 debited a/c **1234", "received_at": "2025-12-05T10:00:00Z"},
        headers=user_auth["headers"],
    )
    assert sms.status_code == 202
    items = {t["type"]: t for t in (await client.get("/ai/tasks", headers=user_auth["headers"])).json()}
    assert items["receipt"]["stage"] == "ocr" and items["sms"]["stage"] is None


async def test_pdf_with_a_text_layer_needs_no_ocr_call(client, user_auth, acct, maker, data_dir):
    rid = await add_receipt(
        maker, uid(user_auth), data_dir, filename="r.pdf", content=text_pdf("Fresh Mart Total 250.00 Card XXXX1234"), ftype="pdf"
    )
    ocr, llm = MockOCRProvider(default="never"), llm_for()
    await run_once(maker, "w1", llm, ocr)
    mid = await row(maker, rid)
    assert mid.model == "text" and "Fresh Mart" in mid.ocr_text and len(ocr.calls) == 0
    await run_once(maker, "w1", llm, ocr)
    assert (await row(maker, rid)).status == "completed" and len(ocr.calls) == 0


async def test_locked_pdf_ends_in_the_first_stage(client, user_auth, acct, maker, data_dir):
    pdf = encrypt(text_pdf("Total 250.00"), "unguessable-pw")
    rid = await add_receipt(maker, uid(user_auth), data_dir, filename="r.pdf", content=pdf, ftype="pdf")
    assert await run_once(maker, "w1", llm_for(), MockOCRProvider()) is True
    done = await row(maker, rid)
    assert done.status == "completed" and done.ocr_text is None
    assert (await task_of(maker, rid)).parsed_result["unlinked_reason"] == "pdf_locked"
    assert await run_once(maker, "w1", llm_for(), MockOCRProvider()) is False


async def test_empty_text_ends_in_the_first_stage(client, user_auth, acct, maker, data_dir):
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    await run_once(maker, "w1", llm_for(), MockOCRProvider(default="   "))
    assert (await row(maker, rid)).status == "completed"
    assert (await task_of(maker, rid)).parsed_result["unlinked_reason"] == "no_text"


async def test_ocr_failure_fails_the_task_in_the_first_stage(client, user_auth, acct, maker, data_dir):
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    await run_once(maker, "w1", llm_for(), MockOCRProvider(default="x", responses={"r.jpg": RuntimeError("ocr died")}))
    done = await row(maker, rid)
    assert done.status == "failed" and "ocr died" in done.error_message and done.ocr_text is None


async def test_text_stage_failure_clears_the_stored_text(client, user_auth, acct, maker, data_dir, caplog):
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    llm = MockProvider({STRUCT_KEY: RuntimeError("leak SECRET-MERCHANT-77")})
    ocr = MockOCRProvider("SECRET-MERCHANT-77 Total 250.00")
    await run_once(maker, "w1", llm, ocr)
    assert (await row(maker, rid)).ocr_text is not None
    with caplog.at_level(logging.DEBUG):
        await run_once(maker, "w1", llm, ocr)
    done = await row(maker, rid)
    assert done.status == "failed" and done.ocr_text is None
    assert done.error_message == "RuntimeError"
    assert "SECRET-MERCHANT-77" not in caplog.text


async def test_the_stage_log_line_carries_no_content(client, user_auth, acct, maker, data_dir, caplog):
    await add_receipt(maker, uid(user_auth), data_dir)
    with caplog.at_level(logging.INFO, logger="ai-worker"):
        await run_once(maker, "w1", llm_for(), MockOCRProvider("SECRET-MERCHANT-77 Total 250.00"))
    assert "queued for the text model" in caplog.text and "completed" not in caplog.text
    assert "SECRET-MERCHANT-77" not in caplog.text


async def test_a_receipt_whose_stored_text_is_missing_is_read_again(client, user_auth, acct, maker, data_dir):
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    async with maker() as s:
        await s.execute(update(AITask).where(AITask.id == rid).values(model="text"))
        await s.commit()
    ocr = MockOCRProvider(CARD_OCR)
    await run_once(maker, "w1", llm_for(), ocr)
    assert len(ocr.calls) == 1 and (await row(maker, rid)).ocr_text == CARD_OCR


async def test_losing_the_claim_between_stages_changes_nothing(client, user_auth, acct, maker, data_dir, monkeypatch):
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    real = queue.requeue_for_model

    async def stolen(session, tid, worker_id, *a, **k):
        return await real(session, tid, "thief", *a, **k)

    monkeypatch.setattr(queue, "requeue_for_model", stolen)
    await run_once(maker, "w1", llm_for(), MockOCRProvider(CARD_OCR))
    mid = await row(maker, rid)
    # The guard matched no row: nothing was stored and the task was not moved to the text model.
    assert mid.model == "ocr" and mid.ocr_text is None


# ------------------------------------------------------------------ stale recovery


async def test_stale_text_stage_requeues_with_its_text(client, user_auth, acct, maker, data_dir):
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    await run_once(maker, "w1", llm_for(), MockOCRProvider(CARD_OCR))
    async with maker() as s:
        claimed = await queue.claim_next(s, "dead-worker", "text")
    assert claimed.id == rid and (await row(maker, rid)).status == "processing"
    async with maker() as s:
        assert await queue.recover_stale_tasks(s, "w1", single_instance=True) == 1
    back = await row(maker, rid)
    assert (back.status, back.model, back.ocr_text) == ("queued", "text", CARD_OCR)
    ocr = MockOCRProvider(default="never")
    await run_once(maker, "w1", llm_for(), ocr)
    assert (await row(maker, rid)).status == "completed" and len(ocr.calls) == 0  # no second OCR pass


async def test_stale_ocr_stage_requeues_for_ocr(client, user_auth, acct, maker, data_dir):
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    async with maker() as s:
        await queue.claim_next(s, "me")
    async with maker() as s:
        assert await queue.recover_own_tasks(s, "me") == 1
    back = await row(maker, rid)
    assert (back.status, back.model, back.ocr_text) == ("queued", "ocr", None)


# ------------------------------------------------------------------ retry


async def test_retry_sends_a_receipt_back_to_the_ocr_model(client, user_auth, acct, maker, data_dir):
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    llm = MockProvider({STRUCT_KEY: RuntimeError("model offline")})
    await run_once(maker, "w1", llm, MockOCRProvider(CARD_OCR))
    await run_once(maker, "w1", llm, MockOCRProvider(CARD_OCR))
    assert (await row(maker, rid)).status == "failed"
    async with maker() as s:  # a leftover stored text must not survive a retry
        await s.execute(update(AITask).where(AITask.id == rid).values(ocr_text="leftover", model="text"))
        await s.commit()
    resp = await client.post(f"/ai/tasks/{rid}/retry", headers=user_auth["headers"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["stage"] == "ocr"
    back = await row(maker, rid)
    assert (back.status, back.model, back.ocr_text) == ("queued", "ocr", None)
    ocr = MockOCRProvider(CARD_OCR)
    await run_once(maker, "w1", llm_for(), ocr)
    await run_once(maker, "w1", llm_for(), ocr)
    assert (await row(maker, rid)).status == "completed" and len(ocr.calls) == 1


async def test_retry_keeps_the_model_of_a_text_task(client, user_auth, maker):
    tid = await make(maker, user_auth, "text", status="failed")
    resp = await client.post(f"/ai/tasks/{tid}/retry", headers=user_auth["headers"])
    assert resp.status_code == 200 and resp.json()["stage"] is None
    assert (await row(maker, tid)).model == "text"


# ------------------------------------------------------------------ import backlog


async def test_requeued_bulk_work_still_counts_toward_the_import_backlog(client, user_auth, acct, maker, data_dir):
    """The importer counts queued tasks with priority > 0 whatever their model: a stage change keeps priority."""
    tid = await make(maker, user_auth, "ocr", priority=1, type_="receipt")
    async with maker() as s:
        claimed = await queue.claim_next(s, "w")
    assert claimed.id == tid
    async with maker() as s:
        await queue.requeue_for_model(s, tid, "w", "text", {"ocr_text": "x"})
    async with maker() as s:
        queued = (await s.execute(select(AITask.id).where(AITask.status == "queued", AITask.priority > 0))).scalars().all()
    assert queued == [tid]


# ------------------------------------------------------------------ migration


async def test_migration_0008_backfills_and_round_trips():
    db_url = await release_prep._scratch_db(create=True)
    try:
        assert release_prep._alembic(db_url, "upgrade", "0007").returncode == 0
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            user = uuid.uuid4()
            await conn.execute(
                "INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1, 'x', 'n', 'INR', 'u1')",
                user,
            )
            ids = {}
            for kind, status in (
                ("receipt", "queued"),
                ("receipt", "processing"),
                ("receipt", "completed"),
                ("sms", "queued"),
                ("email", "failed"),
            ):
                ids[(kind, status)] = uuid.uuid4()
                await conn.execute(
                    "INSERT INTO ai_tasks (id, user_id, type, status) VALUES ($1, $2, $3::ai_task_type, $4::ai_task_status)",
                    ids[(kind, status)],
                    user,
                    kind,
                    status,
                )
        finally:
            await conn.close()
        for args in (("upgrade", "head"), ("check",)):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            got = {k: await conn.fetchval("SELECT model FROM ai_tasks WHERE id = $1", v) for k, v in ids.items()}
            assert got == {
                ("receipt", "queued"): "ocr",
                ("receipt", "processing"): "ocr",
                ("receipt", "completed"): "text",
                ("sms", "queued"): "text",
                ("email", "failed"): "text",
            }
            assert await conn.fetchval("SELECT bool_and(queued_at = created_at) FROM ai_tasks") is True
            with pytest.raises(Exception):
                await conn.execute("UPDATE ai_tasks SET model = 'gpu'")
        finally:
            await conn.close()
        for args in (("downgrade", "0007"), ("upgrade", "head"), ("check",)):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
    finally:
        await release_prep._scratch_db(create=False)


# ------------------------------------------------------------------ scanned statement pages


async def test_scanned_statement_page_runs_in_two_stages(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], blank_pdf())
    (task,) = await page_tasks(maker, data["id"])
    assert task.model == "ocr" and task.raw_input is None
    items = (await client.get("/ai/tasks", params={"status": "queued"}, headers=h)).json()
    assert [i["stage"] for i in items] == ["ocr"]
    ocr, llm = MockOCRProvider(NO_TABLE_TEXT), model_llm()
    assert await run_once(maker, "w1", llm, ocr)
    (mid,) = await page_tasks(maker, data["id"])
    assert (mid.status, mid.model, mid.raw_input) == ("queued", "text", NO_TABLE_TEXT) and llm.calls == []
    items = (await client.get("/ai/tasks", params={"status": "queued"}, headers=h)).json()
    assert [i["stage"] for i in items] == ["text"]
    assert await run_once(maker, "w1", llm, ocr)
    (done,) = await page_tasks(maker, data["id"])
    assert done.status == "completed" and done.raw_input is None and len(ocr.calls) == 1
    assert (await get_import(client, h, data["id"]))["status"] == "pending_review"


async def test_statement_page_with_a_text_layer_needs_no_ocr_stage(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], _mixed_pdf())
    (task,) = await page_tasks(maker, data["id"])
    assert task.model == "text" and task.raw_input
    items = (await client.get("/ai/tasks", params={"status": "queued"}, headers=h)).json()
    assert [i["stage"] for i in items] == [None]


async def test_retry_of_a_scanned_page_goes_back_to_ocr(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], blank_pdf())
    llm = MockProvider({"": RuntimeError("model offline")})
    await run_once(maker, "w1", llm, MockOCRProvider(NO_TABLE_TEXT))
    await run_once(maker, "w1", llm, MockOCRProvider(NO_TABLE_TEXT))
    (failed,) = await page_tasks(maker, data["id"])
    assert failed.status == "failed"
    resp = await client.post(f"/ai/tasks/{failed.id}/retry", headers=h)
    assert resp.status_code == 200 and resp.json()["stage"] == "ocr"
    (back,) = await page_tasks(maker, data["id"])
    assert (back.status, back.model, back.raw_input) == ("queued", "ocr", None)


# ------------------------------------------------------------------ chained receipts and private failures


async def test_a_receipt_chained_from_imported_mail_is_bulk_work(client, user_auth, acct, maker, data_dir):
    import base64

    resp = await client.post(
        "/ai/email",
        json={
            "from": "bank@x.com",
            "subject": "Receipt",
            "body": "Rs.250.00 debited from a/c **1234",
            "attachments": [{"filename": "bill.pdf", "content_base64": base64.b64encode(text_pdf("Fresh Mart Total 250.00")).decode()}],
        },
        headers=user_auth["headers"],
    )
    email_id = uuid.UUID(resp.json()["id"])
    async with maker() as s:
        await s.execute(update(AITask).where(AITask.id == email_id).values(priority=1))
        await s.commit()
    await run_once(maker, "w1", llm_for(day="2025-12-05"), MockOCRProvider())
    async with maker() as s:
        (r,) = (await s.execute(select(AITask).where(AITask.type == "receipt"))).scalars().all()
        assert (r.priority, r.model, r.status) == (1, "ocr", "queued")
        # the importer's backlog count (queued, priority > 0) includes it
        counted = (await s.execute(select(AITask.id).where(AITask.user_id == uid(user_auth), AITask.status == "queued", AITask.priority > 0))).scalars().all()
    assert counted == [r.id]


@pytest.mark.parametrize(
    "cause, chain, reason",
    [
        (httpx.ConnectError("SECRET-MERCHANT-77"), "LLMError: ConnectError", "The local model was not reachable"),
        (httpx.ReadTimeout("SECRET-MERCHANT-77"), "LLMError: ReadTimeout", "The model took too long"),
    ],
)
async def test_a_private_failure_keeps_its_reason_without_content(client, user_auth, acct, maker, data_dir, cause, chain, reason):
    from app.ai.llm.base import LLMError
    from app.ai.processing import failure_reason

    err = LLMError("SECRET-MERCHANT-77 could not be sent")
    err.__cause__ = cause
    rid = await add_receipt(maker, uid(user_auth), data_dir)
    llm = MockProvider({STRUCT_KEY: err})
    ocr = MockOCRProvider("SECRET-MERCHANT-77 Total 250.00")
    await run_once(maker, "w1", llm, ocr)
    await run_once(maker, "w1", llm, ocr)
    done = await row(maker, rid)
    assert done.status == "failed" and done.error_message == chain
    assert "SECRET" not in done.error_message
    assert failure_reason(done.error_message).startswith(reason)
    resp = await client.get(f"/ai/tasks/{rid}", headers=user_auth["headers"])
    assert resp.json()["reason"].startswith(reason)
