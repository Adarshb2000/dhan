"""Phase 22.12 - Processing as a pipeline with batches: stage summary, batch filters, cursor, mail import ids."""

import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select, update

from app.ai import pipeline, processing
from app.models import AITask, HoldingImport, MailImport, Receipt, StatementImport, Transaction
from tests.test_phase_16_4 import (  # noqa: F401  (fixtures)
    get_import,
    mail_dated,
    mail_on,
    make_account,
    maker,
    mbox_bytes,
    mbox_files,
    new_user,
    post_import,
    run_jobs,
)

NOW = datetime.now(timezone.utc)
IST_DAY = (NOW + timedelta(hours=5, minutes=30)).date().isoformat()


def task(user_id, **kw) -> AITask:
    kw.setdefault("type", "sms")
    kw.setdefault("status", "completed")
    kw.setdefault("raw_input", "{}")
    return AITask(user_id=user_id, **kw)


async def add(maker, *rows):
    async with maker() as s:
        s.add_all(rows)
        await s.commit()


def tx(user_id, status="confirmed") -> Transaction:
    return Transaction(
        user_id=user_id, date=NOW, description="x", total_amount=10, type="expense", status=status, ai_source="sms"
    )


async def summary(client, headers):
    resp = await client.get("/ai/tasks/summary", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def ids(client, headers, **params):
    resp = await client.get("/ai/tasks", params=params, headers=headers)
    assert resp.status_code == 200, resp.text
    return [t["id"] for t in resp.json()]


# ------------------------------------------------------------------ the SQL stage agrees with task_outcome


async def battery(maker, uid):
    """One task of every shape task_outcome tells apart."""
    ok, pend = tx(uid), tx(uid, "pending_review")
    merged_target = tx(uid)
    holding, done_holding = (
        HoldingImport(user_id=uid, source="cas", filename="h.pdf", as_of=NOW.date(), status=st, rows=[])
        for st in ("needs_password", "applied")
    )
    await add(maker, ok, pend, merged_target, holding, done_holding)
    rows = {
        "queued": task(uid, status="queued"),
        "processing": task(uid, status="processing"),
        "failed": task(uid, status="failed", error_message="boom"),
        "page": task(uid, type="statement_page", parsed_result={"page": 1}),
        "booked": task(uid, linked_transaction_id=ok.id, parsed_result={}),
        "unconfirmed": task(uid, linked_transaction_id=pend.id, parsed_result={}),
        "duplicate": task(uid, linked_transaction_id=ok.id, parsed_result={"duplicate_of": {"transaction_id": str(uuid.uuid4()), "amount": "10", "currency": "INR"}}),
        "dismissed": task(uid, parsed_result={"dismissed": True, "unlinked_reason": "no_account_match"}),
        "info": task(uid, parsed_result={"unlinked_reason": "holdings_statement"}),
        "deposit_review": task(uid, parsed_result={"deposit": {"state": "review"}}),
        "deposit_open": task(uid, parsed_result={"deposit": {"state": "open"}}),
        "unlinked": task(uid, parsed_result={"unlinked_reason": "no_account_match"}),
        "none": task(uid, parsed_result={"amount": "5"}),
        "none_empty": task(uid),
        "receipts": task(uid, type="email", parsed_result={"receipt_task_ids": [str(uuid.uuid4())]}),
        "email_empty_list": task(uid, type="email", parsed_result={"receipt_task_ids": []}),
        "merged": task(uid, type="receipt", matched_transaction_id=merged_target.id, parsed_result={"merge": {"merged": True}}),
        "merged_with_reason": task(
            uid, type="receipt", matched_transaction_id=merged_target.id,
            parsed_result={"merge": {"merged": True}, "unlinked_reason": "no_account_match"},
        ),
        "potential": task(uid, type="receipt", matched_transaction_id=merged_target.id, parsed_result={"merge": {"merged": False}}),
        "reverse": task(
            uid, type="receipt", linked_transaction_id=ok.id, matched_transaction_id=merged_target.id,
            parsed_result={"merge": {"merged": False, "reverse": True}},
        ),
        "target_deleted": task(uid, type="receipt", parsed_result={"merge": {"merged": False}}),
        "locked": task(uid, type="receipt", parsed_result={}),
        "locked_chain": None,
        # shapes where the order of task_outcome's checks decides
        "locked_dismissed": task(uid, type="receipt", parsed_result={"dismissed": True}),
        "info_linked": task(uid, linked_transaction_id=ok.id, parsed_result={"unlinked_reason": "card_statement_notice"}),
        "reverse_with_reason": task(
            uid, type="receipt", linked_transaction_id=ok.id, matched_transaction_id=merged_target.id,
            parsed_result={"merge": {"merged": False, "reverse": True}, "unlinked_reason": "no_account_match"},
        ),
        "merged_target_gone": task(uid, type="receipt", parsed_result={"merge": {"merged": True}, "unlinked_reason": "no_account_match"}),
        "locked_holdings": task(uid, type="email", parsed_result={"unlinked_reason": "pdf_locked", "holding_import_ids": [str(holding.id)]}),
        "unlocked_holdings": task(uid, type="email", parsed_result={"holding_import_ids": [str(done_holding.id)]}),
        "deposit_linked": task(uid, linked_transaction_id=pend.id, parsed_result={"deposit": {"state": "open"}}),
    }
    locked_child = task(uid, type="receipt", parsed_result={})
    rows["locked_chain"] = task(uid, type="email", parsed_result={"receipt_task_ids": []})
    await add(maker, *[t for t in rows.values()], locked_child)
    rows["locked_chain"].parsed_result = {"receipt_task_ids": [str(locked_child.id)]}
    async with maker() as s:
        s.add_all(
            [
                Receipt(ai_task_id=rows["locked"].id, file_type="pdf", original_filename="a.pdf", needs_password=True),
                Receipt(ai_task_id=locked_child.id, file_type="pdf", original_filename="b.pdf", needs_password=True),
                Receipt(ai_task_id=rows["locked_dismissed"].id, file_type="pdf", original_filename="c.pdf", needs_password=True),
            ]
        )
        await s.execute(
            update(AITask).where(AITask.id == rows["locked_chain"].id).values(parsed_result={"receipt_task_ids": [str(locked_child.id)]})
        )
        await s.commit()
    return rows


async def test_sql_stage_matches_task_outcome_for_every_shape(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    rows = await battery(maker, uid)
    names = {str(t.id): name for name, t in rows.items()}
    async with maker() as s:
        by_sql = {
            str(i): st
            for i, st in (await s.execute(select(AITask.id, pipeline.stage_expr()).where(AITask.user_id == uid))).all()
        }
        everything = (await s.execute(select(AITask).where(AITask.user_id == uid))).scalars().all()
        decorated = await processing.decorate(s, uid, list(everything))
    assert len(decorated) == len(by_sql)
    for item in decorated:
        want = pipeline.stage_of(item["status"], item["outcome"])
        assert by_sql[str(item["id"])] == want, (names.get(str(item["id"])), item["outcome"], by_sql[str(item["id"])])
    # a few of the shapes by name, so a drift in task_outcome is also caught here
    expect = {
        "queued": "waiting", "processing": "reading", "failed": "failed", "page": "aside", "booked": "booked",
        "unconfirmed": "review", "duplicate": "aside", "dismissed": "aside", "info": "aside",
        "deposit_review": "review", "deposit_open": "aside", "unlinked": "review", "none": "aside",
        "receipts": "booked", "merged": "aside", "potential": "review", "reverse": "review",
        "target_deleted": "review", "locked": "review", "locked_chain": "review",
        "locked_dismissed": "review", "info_linked": "aside", "reverse_with_reason": "booked",
        "merged_target_gone": "review", "locked_holdings": "review", "unlocked_holdings": "aside",
        "deposit_linked": "aside",
    }
    for name, stage in expect.items():
        assert by_sql[str(rows[name].id)] == stage, name


def test_a_new_task_outcome_must_be_added_to_the_sql_stage():
    """stage_expr re-implements task_outcome in SQL. A new outcome (or a new check) there must come with a new
    branch in pipeline.stage_expr and a new shape in battery(): this list makes that a test failure, not a drift."""
    import inspect
    import re as _re

    from app.review import service as review_service

    returned = set(_re.findall(r'return "([a-z_]+)"', inspect.getsource(review_service.task_outcome)))
    returned |= {"review", "deposit", "transaction"}  # the conditional returns
    assert returned == {
        "failed", "statement", "needs_password", "dismissed", "info", "review", "deposit", "duplicate",
        "transaction", "receipts", "merged", "none",
    }


async def test_stage_filter_lists_exactly_that_stage(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    rows = await battery(maker, uid)
    h = user_auth["headers"]
    got = set(await ids(client, h, stage="review", limit=200))
    assert {str(rows[n].id) for n in ("unconfirmed", "deposit_review", "unlinked", "potential", "reverse", "target_deleted", "locked", "locked_chain")} <= got
    assert str(rows["booked"].id) not in got
    assert set(await ids(client, h, stage="waiting")) == {str(rows["queued"].id)}
    assert set(await ids(client, h, stage="failed")) == {str(rows["failed"].id)}
    assert (await client.get("/ai/tasks", params={"stage": "nope"}, headers=h)).status_code == 422


# ------------------------------------------------------------------ summary: stages and batches


async def test_summary_counts_stages_overall_and_per_batch(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    h = user_auth["headers"]
    imp = MailImport(user_id=uid, status="running", total=6)
    await add(maker, imp)
    okx = tx(uid)
    await add(maker, okx)
    await add(
        maker,
        task(uid, type="email", status="queued", mail_import_id=imp.id),
        task(uid, type="email", status="processing", mail_import_id=imp.id),
        task(uid, type="email", mail_import_id=imp.id, linked_transaction_id=okx.id, processed_at=NOW),
        task(uid, type="email", mail_import_id=imp.id, parsed_result={"unlinked_reason": "no_account_match"}, processed_at=NOW),
        task(uid, type="email", status="failed", mail_import_id=imp.id),
        task(uid, type="email", mail_import_id=imp.id, processed_at=NOW),
        task(uid, type="sms", status="queued"),
        task(uid, type="sms", linked_transaction_id=okx.id),
    )
    body = await summary(client, h)
    assert body["stages"] == {"waiting": 2, "reading": 1, "booked": 2, "review": 1, "aside": 1, "failed": 1}
    assert body["total"] == 8
    by_id = {b["id"]: b for b in body["batches"]}
    mail = by_id[f"mail_import:{imp.id}"]
    assert mail["kind"] == "mail_import" and mail["total"] == 6 and mail["running"] is True
    assert mail["counts"] == {"waiting": 1, "reading": 1, "booked": 1, "review": 1, "aside": 1, "failed": 1}
    assert (mail["import_status"], mail["import_total"]) == ("running", 6)
    day = by_id[f"day:sms:{IST_DAY}"]
    assert day["total"] == 2 and day["counts"]["waiting"] == 1 and day["counts"]["booked"] == 1
    assert body["batches"][0]["running"] is True  # running batches come first
    assert body["more_batches"] == 0


async def test_statement_batch_is_named_by_its_file(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    acct = (await client.post("/accounts", json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1"}, headers=user_auth["headers"])).json()
    imp = StatementImport(user_id=uid, account_id=uuid.UUID(acct["id"]), filename="oct.pdf", file_type="pdf", file_sha256="0" * 64, cells=[], mapping={})
    async with maker() as s:
        s.add(imp)
        await s.commit()
    await add(maker, task(uid, type="statement_page", statement_import_id=imp.id, parsed_result={"page": 1}))
    body = await summary(client, user_auth["headers"])
    b = next(b for b in body["batches"] if b["kind"] == "statement")
    assert b["id"] == f"statement:{imp.id}" and b["label"] == "oct.pdf" and b["counts"]["aside"] == 1


async def test_summary_is_owner_scoped(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    other = (await client.post("/auth/register", json={"email": "o@example.com", "password": "password123", "name": "O"})).json()
    other_id = uuid.UUID(other["user"]["id"])
    other_h = {"Authorization": f"Bearer {other['access_token']}"}
    await add(maker, task(uid, status="queued"), task(other_id, status="queued"), task(other_id, status="queued"))
    mine = await summary(client, user_auth["headers"])
    theirs = await summary(client, other_h)
    assert mine["stages"]["waiting"] == 1 and mine["total"] == 1
    assert theirs["stages"]["waiting"] == 2 and theirs["total"] == 2
    their_batch = theirs["batches"][0]["id"]
    # another user's batch id lists nothing for me
    assert len(await ids(client, user_auth["headers"], batch=their_batch)) == 1  # only my own sms of that day


# ------------------------------------------------------------------ list: batch filter, cursor


async def test_batch_filter_and_cursor_pages(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    h = user_auth["headers"]
    imp = MailImport(user_id=uid, status="done", total=5)
    await add(maker, imp)
    base = NOW - timedelta(minutes=30)
    batch_rows = [task(uid, type="email", mail_import_id=imp.id, created_at=base + timedelta(seconds=i)) for i in range(5)]
    await add(maker, *batch_rows, task(uid, type="email"))
    batch = f"mail_import:{imp.id}"
    everything = await ids(client, h, batch=batch)
    assert len(everything) == 5
    # the live mail is its own day batch
    assert len(await ids(client, h, batch=f"day:mail:{IST_DAY}")) == 1
    first = (await client.get("/ai/tasks", params={"batch": batch, "limit": 2}, headers=h)).json()
    assert [t["id"] for t in first] == everything[:2] and all(t["batch"] == batch for t in first)
    cursor = f"{first[-1]['created_at']},{first[-1]['id']}"
    second = (await client.get("/ai/tasks", params={"batch": batch, "limit": 2, "cursor": cursor}, headers=h)).json()
    assert [t["id"] for t in second] == everything[2:4]
    third = (await client.get("/ai/tasks", params={"batch": batch, "limit": 2, "cursor": f"{second[-1]['created_at']},{second[-1]['id']}"}, headers=h)).json()
    assert [t["id"] for t in third] == everything[4:]


async def test_bad_batch_and_cursor_are_422(client, user_auth):
    h = user_auth["headers"]
    for params in ({"batch": "nope"}, {"batch": "day:mail:2026-13-45"}, {"batch": "mail_import:not-a-uuid-at-all-xxxxxxxxxxxxxxxxx"}, {"cursor": "garbage"}, {"cursor": "2026-01-01T00:00:00,abc"}):
        assert (await client.get("/ai/tasks", params=params, headers=h)).status_code == 422, params


async def test_task_carries_its_batch_and_the_panel(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    h = user_auth["headers"]
    t = task(uid, status="queued")
    await add(maker, t)
    one = (await client.get(f"/ai/tasks/{t.id}", headers=h)).json()
    assert one["batch"] == f"day:sms:{IST_DAY}"
    assert one["panel"] == {"inbox_message_id": None, "mail_gone": False, "account": None, "category": None, "category_source": None}


# ------------------------------------------------------------------ mail import sets mail_import_id


async def test_mail_import_tasks_carry_the_import_id_live_mail_does_not(client, session, maker, mail_on):
    u = await new_user(client, session)
    raws = [mail_dated("Fri, 05 Dec 2025 10:00:00 +0530", subject=f"S{i}") for i in range(3)]
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, raws)))
    assert resp.status_code == 202, resp.text
    import_id = uuid.UUID(resp.json()["id"])
    await run_jobs(maker)
    assert (await get_import(client, u["headers"], str(import_id)))["status"] == "done"
    async with maker() as s:
        tasks = list((await s.execute(select(AITask).where(AITask.user_id == u["id"]))).scalars())
    assert len(tasks) == 3 and {t.mail_import_id for t in tasks} == {import_id}
    body = await summary(client, u["headers"])
    (batch,) = [b for b in body["batches"] if b["kind"] == "mail_import"]
    assert batch["id"] == f"mail_import:{import_id}" and batch["total"] == 3 and batch["counts"]["waiting"] == 3
    # deleting the import keeps the tasks, with no batch of that import
    async with maker() as s:
        await s.execute(delete(MailImport).where(MailImport.id == import_id))
        await s.commit()
        left = list((await s.execute(select(AITask.mail_import_id).where(AITask.user_id == u["id"]))).scalars())
    assert left == [None, None, None]


async def test_receipts_chained_from_an_imported_mail_stay_in_its_batch(maker, client, user_auth, tmp_path, monkeypatch):
    """The worker's own chaining (service._chain_receipts) copies the mail's import id onto each receipt task."""
    import base64

    from app.ai.ocr.mock_provider import MockOCRProvider
    from app.ai.worker_main import run_once
    from app.config import settings
    from tests.pdf_fixtures import text_pdf
    from tests.test_receipt_flow import llm_for

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    uid = uuid.UUID(user_auth["user"]["id"])
    h = user_auth["headers"]
    assert (await client.post("/accounts", json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1"}, headers=h)).status_code == 201
    imp = MailImport(user_id=uid, status="running", total=1)
    await add(maker, imp)
    resp = await client.post(
        "/ai/email",
        json={
            "from": "bank@x.com", "subject": "Receipt", "body": "Rs.250.00 debited from a/c **1234",
            "attachments": [{"filename": "bill.pdf", "content_base64": base64.b64encode(text_pdf("Fresh Mart Total 250.00")).decode()}],
        },
        headers=h,
    )
    assert resp.status_code == 202, resp.text
    email_id = uuid.UUID(resp.json()["id"])
    async with maker() as s:
        await s.execute(update(AITask).where(AITask.id == email_id).values(mail_import_id=imp.id))
        await s.commit()
    assert await run_once(maker, "w1", llm_for(day="2025-12-05"), MockOCRProvider())
    async with maker() as s:
        email = await s.get(AITask, email_id)
        (chained,) = email.parsed_result["receipt_task_ids"]
        receipt_task = await s.get(AITask, uuid.UUID(chained))
    assert receipt_task.type == "receipt" and receipt_task.mail_import_id == imp.id
    body = await summary(client, h)
    (batch,) = [b for b in body["batches"] if b["kind"] == "mail_import"]
    assert batch["total"] == 2


# ------------------------------------------------------------------ speed


async def test_summary_of_ten_thousand_tasks_is_fast(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    imp = MailImport(user_id=uid, status="running", total=10000)
    okx = tx(uid)
    await add(maker, imp, okx)
    rows = []
    for i in range(10000):
        r = i % 5
        kw = {"type": "email", "mail_import_id": imp.id, "processed_at": NOW, "created_at": NOW - timedelta(seconds=i)}
        if r == 0:
            kw.update(status="queued", processed_at=None)
        elif r == 1:
            kw.update(linked_transaction_id=okx.id, parsed_result={"category_source": "llm"})
        elif r == 2:
            kw.update(parsed_result={"unlinked_reason": "no_account_match"})
        elif r == 3:
            kw.update(parsed_result={"receipt_task_ids": [str(uuid.uuid4())]})
        else:
            kw.update(parsed_result={"dismissed": True})
        rows.append(task(uid, **kw))
    for start in range(0, 10000, 2500):
        await add(maker, *rows[start : start + 2500])
    # 50 locked receipts among 2050: the locked check must not search the receipts again for every task row
    receipts = [task(uid, type="receipt", parsed_result={}) for _ in range(2050)]
    await add(maker, *receipts)
    await add(maker, *[Receipt(ai_task_id=t.id, file_type="pdf", original_filename="a.pdf", needs_password=i < 50) for i, t in enumerate(receipts)])
    async with maker() as s:
        await pipeline.summary(s, uid)  # warm the plan
        t0 = time.perf_counter()
        body = await pipeline.summary(s, uid)
        elapsed = time.perf_counter() - t0
    print(f"summary of 10000 tasks: {elapsed * 1000:.0f} ms")
    assert body["total"] == 12050 and body["stages"]["waiting"] == 2000 and body["stages"]["booked"] == 4000 and body["stages"]["review"] == 2050
    assert elapsed < 0.3, elapsed
    # the stage filter on the same data answers a page quickly too
    t0 = time.perf_counter()
    page = await ids(client, user_auth["headers"], stage="review", limit=50)
    assert len(page) == 50 and time.perf_counter() - t0 < 1.0


# ------------------------------------------------------------------ review fixes


async def test_import_still_reading_its_file_is_running_even_when_all_tasks_are_done(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    imp = MailImport(user_id=uid, status="running", total=100)
    await add(maker, imp)
    await add(maker, task(uid, type="email", mail_import_id=imp.id, parsed_result={}, processed_at=NOW))
    body = await summary(client, user_auth["headers"])
    (batch,) = [b for b in body["batches"] if b["kind"] == "mail_import"]
    assert batch["counts"]["waiting"] == 0 and batch["running"] is True
    async with maker() as s:
        await s.execute(update(MailImport).where(MailImport.id == imp.id).values(status="done"))
        await s.commit()
    body = await summary(client, user_auth["headers"])
    assert [b["running"] for b in body["batches"] if b["kind"] == "mail_import"] == [False]


async def test_summary_batches_parameter_reaches_older_batches(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    h = user_auth["headers"]
    await add(maker, *[task(uid, type="email", created_at=NOW - timedelta(days=i)) for i in range(5)])
    body = (await client.get("/ai/tasks/summary", params={"batches": 2}, headers=h)).json()
    assert len(body["batches"]) == 2 and body["more_batches"] == 3 and body["total"] == 5
    body = (await client.get("/ai/tasks/summary", params={"batches": 10}, headers=h)).json()
    assert len(body["batches"]) == 5 and body["more_batches"] == 0
    assert (await client.get("/ai/tasks/summary", params={"batches": 0}, headers=h)).status_code == 422


async def test_stage_list_reaches_old_items_across_batches(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    h = user_auth["headers"]
    old = task(uid, status="failed", created_at=NOW - timedelta(days=400))
    await add(maker, old, *[task(uid, type="email", created_at=NOW - timedelta(days=i)) for i in range(60)])
    assert await ids(client, h, stage="failed") == [str(old.id)]


async def test_panel_category_source_comes_from_the_transaction(client, user_auth, maker):
    uid = uuid.UUID(user_auth["user"]["id"])
    t = tx(uid)
    t.category_source = "rule"
    await add(maker, t)
    linked = task(uid, linked_transaction_id=t.id, parsed_result={"category_source": "llm"})
    await add(maker, linked)
    one = (await client.get(f"/ai/tasks/{linked.id}", headers=user_auth["headers"])).json()
    assert one["panel"]["category_source"] == "rule"
