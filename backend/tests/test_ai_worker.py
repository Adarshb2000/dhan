"""Worker: claim protocol, process_task outcomes, failure handling, crash recovery."""

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.accounts.service import get_account_balance
from app.ai import queue, service as ai_service
from app.ai.llm.mock_provider import MockProvider
from app.ai.worker_main import run_once
from app.models import AITask, Category, Transaction, TransactionComponent

HDFC_DEBIT = "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA swiggy@icici (UPI Ref No 1)"
HDFC_CREDIT = "Rs.1,000.00 credited to a/c **1234 on 05-12-25 by VPA rahul@upi"
UNKNOWN_SMS = "Your card was used for a purchase at some shop"  # regex miss -> LLM fallback


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def acct(client, user_auth):
    """The user's INR bank account ending 1234 with opening balance 1000."""
    resp = await client.post(
        "/accounts",
        json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1000.00"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def uid(user_auth) -> uuid.UUID:
    return uuid.UUID(user_auth["user"]["id"])


async def add_task(maker, user_id, type_="sms", body=HDFC_DEBIT, sender="HDFCBK", raw=None):
    async with maker() as s:
        if raw is None:
            # Each task of a test arrives an hour after the last: identical texts that arrive close together are one
            # purchase for the duplicate rules (Phase 18), and these tests mean separate messages.
            arrived = datetime(2025, 12, 5, 10, tzinfo=timezone.utc) + timedelta(
                hours=(await s.execute(select(func.count()).select_from(AITask).where(AITask.user_id == user_id))).scalar_one()
            )
            raw = {"sender": sender, "body": body, "received_at": arrived.isoformat()}
            if type_ == "email":
                raw = {"from": "a@b.com", "subject": "Alert", "body": body, "attachments": []}
        task = AITask(user_id=user_id, type=type_, status="queued", raw_input=json.dumps(raw))
        s.add(task)
        await s.commit()
        return task.id


async def reload_task(maker, task_id) -> AITask:
    async with maker() as s:
        return (await s.execute(select(AITask).where(AITask.id == task_id))).scalar_one()


async def all_txns(maker):
    async with maker() as s:
        return (await s.execute(select(Transaction))).scalars().all()


# ------------------------------------------------------------------ claim protocol


async def test_claim_sets_processing_and_commits(maker, user_auth):
    task_id = await add_task(maker, uid(user_auth))
    async with maker() as s:
        task = await queue.claim_next(s, "w1")
        assert task.id == task_id and task.status == "processing" and task.claimed_by == "w1"
    # visible from a different session => it was committed, not just flushed
    row = await reload_task(maker, task_id)
    assert row.status == "processing" and row.claimed_by == "w1"


async def test_claim_empty_queue_returns_none(maker):
    async with maker() as s:
        assert await queue.claim_next(s, "w1") is None


async def test_claim_oldest_first(maker, user_auth):
    first = await add_task(maker, uid(user_auth))
    await asyncio.sleep(0.01)
    second = await add_task(maker, uid(user_auth))
    async with maker() as s:
        assert (await queue.claim_next(s, "w1")).id == first
        assert (await queue.claim_next(s, "w1")).id == second


async def test_skip_locked_never_hands_out_a_locked_task(maker, user_auth):
    a = await add_task(maker, uid(user_auth))
    await asyncio.sleep(0.01)
    b = await add_task(maker, uid(user_auth))
    # s1 holds the row lock on the oldest task WITHOUT committing
    s1 = maker()
    s2 = maker()
    try:
        locked = (
            await s1.execute(
                select(AITask).where(AITask.status == "queued").order_by(AITask.created_at)
                .with_for_update(skip_locked=True).limit(1)
            )
        ).scalar_one()
        assert locked.id == a
        claimed = await queue.claim_next(s2, "w2")
        assert claimed.id == b  # skipped the locked row instead of blocking or double-claiming
        assert await queue.claim_next(maker(), "w3") is None  # only locked a remains
    finally:
        await s1.rollback()
        await s1.close()
        await s2.close()


async def test_concurrent_claims_get_distinct_tasks(maker, user_auth):
    ids = {await add_task(maker, uid(user_auth)) for _ in range(4)}

    async def claim(worker):
        async with maker() as s:
            t = await queue.claim_next(s, worker)
            return t.id if t else None

    got = await asyncio.gather(*(claim(f"w{i}") for i in range(4)))
    assert None not in got and len(set(got)) == 4 and set(got) == ids


async def test_complete_and_fail_set_processed_at(maker, user_auth):
    t1 = await add_task(maker, uid(user_auth))
    t2 = await add_task(maker, uid(user_auth))
    for _ in range(2):
        async with maker() as s:
            await queue.claim_next(s, "w1")
    async with maker() as s:
        await queue.complete(s, t1, "w1", {"k": "v"}, 0.99, None)
    async with maker() as s:
        await queue.fail(s, t2, "w1", "boom")
    r1, r2 = await reload_task(maker, t1), await reload_task(maker, t2)
    assert r1.status == "completed" and r1.processed_at is not None and r1.parsed_result == {"k": "v"}
    assert r2.status == "failed" and r2.error_message == "boom" and r2.processed_at is not None


async def test_crash_recovery_requeues_only_own_processing_tasks(maker, user_auth):
    mine = await add_task(maker, uid(user_auth))
    theirs = await add_task(maker, uid(user_auth))
    queued = await add_task(maker, uid(user_auth))
    done = await add_task(maker, uid(user_auth))
    async with maker() as s:
        await s.execute(text("UPDATE ai_tasks SET status='processing', claimed_by='me' WHERE id=:i"), {"i": mine})
        await s.execute(text("UPDATE ai_tasks SET status='processing', claimed_by='other' WHERE id=:i"), {"i": theirs})
        await s.execute(text("UPDATE ai_tasks SET status='completed', claimed_by='me' WHERE id=:i"), {"i": done})
        await s.commit()
    async with maker() as s:
        assert await queue.recover_own_tasks(s, "me") == 1
    assert (await reload_task(maker, mine)).status == "queued"
    assert (await reload_task(maker, mine)).claimed_by is None
    assert (await reload_task(maker, theirs)).status == "processing"
    assert (await reload_task(maker, queued)).status == "queued"
    assert (await reload_task(maker, done)).status == "completed"


def test_worker_id_is_stable():
    assert queue.make_worker_id() == queue.make_worker_id()


# ------------------------------------------------------------------ process_task via run_once


async def test_regex_sms_creates_confirmed_expense_and_drops_balance(maker, session, user_auth, acct):
    task_id = await add_task(maker, uid(user_auth))
    llm = MockProvider()
    assert await run_once(maker, "w1", llm) is True
    # regex parse, and "swiggy" is a built-in rule: no LLM call at all (F2)
    assert llm.calls == []

    task = await reload_task(maker, task_id)
    assert task.status == "completed" and task.processed_at is not None
    assert Decimal(str(task.confidence)) == Decimal("0.99")
    assert task.parsed_result["source"] == "regex" and "unlinked_reason" not in task.parsed_result

    (tx,) = await all_txns(maker)
    assert task.linked_transaction_id == tx.id
    assert tx.status == "confirmed" and tx.type == "expense"
    assert tx.total_amount == Decimal("250.00") and tx.currency == "INR"
    assert str(tx.source_account_id) == acct["id"] and tx.destination_account_id is None
    assert tx.ai_source == "sms" and tx.ai_task_id == task_id
    assert Decimal(str(tx.ai_confidence)) == Decimal("0.99")
    assert tx.description == "VPA swiggy@icici"
    # no time in the text: the SMS arrival time on that Indian day, to the minute
    assert tx.date == datetime(2025, 12, 5, 10, 0, tzinfo=timezone.utc)
    assert (tx.time_precision, tx.time_source) == ("minute", "sms_received")

    comp = (await session.execute(select(TransactionComponent))).scalar_one()
    cat = (await session.execute(select(Category).where(Category.id == comp.category_id))).scalar_one()
    assert cat.path == "expenses/food-and-dining/order-in-delivery" and comp.amount == Decimal("250.00")
    assert await get_account_balance(session, uuid.UUID(acct["id"])) == Decimal("750.00")


async def test_regex_credit_becomes_income(maker, session, user_auth, acct):
    await add_task(maker, uid(user_auth), body=HDFC_CREDIT)
    await run_once(maker, "w1", MockProvider())
    (tx,) = await all_txns(maker)
    assert tx.type == "income" and tx.status == "confirmed"
    assert str(tx.destination_account_id) == acct["id"] and tx.source_account_id is None
    assert await get_account_balance(session, uuid.UUID(acct["id"])) == Decimal("2000.00")


async def test_llm_fallback_is_pending_review_and_balance_unchanged(maker, session, user_auth, acct):
    task_id = await add_task(maker, uid(user_auth), body=UNKNOWN_SMS)
    llm = MockProvider()
    await run_once(maker, "w1", llm)
    assert len(llm.calls) == 2  # extraction + the categoriser (B1)
    task = await reload_task(maker, task_id)
    assert task.status == "completed" and Decimal(str(task.confidence)) == Decimal("0.95")
    (tx,) = await all_txns(maker)
    assert tx.status == "pending_review" and tx.ai_source == "sms"
    assert await get_account_balance(session, uuid.UUID(acct["id"])) == Decimal("1000.00")


async def test_email_task_uses_llm_and_pending_review(maker, user_auth, acct):
    task_id = await add_task(maker, uid(user_auth), type_="email", body="<p>You spent INR 250 on card 1234</p>")
    await run_once(maker, "w1", MockProvider())
    task = await reload_task(maker, task_id)
    assert task.status == "completed"
    (tx,) = await all_txns(maker)
    assert tx.ai_source == "email" and tx.status == "pending_review" and tx.description == "Mock Merchant"
    assert task.parsed_result["has_receipt_attachment"] is False


async def test_email_pdf_attachment_flagged(maker, user_auth, acct):
    raw = {
        "from": "a@b.com", "subject": "R", "body": "x",
        "attachments": [{"filename": "r.pdf", "path": "/data/receipts/x/r.pdf", "size": 3, "content_type": "application/pdf"}],
    }
    task_id = await add_task(maker, uid(user_auth), type_="email", raw=raw)
    await run_once(maker, "w1", MockProvider())
    assert (await reload_task(maker, task_id)).parsed_result["has_receipt_attachment"] is True


async def assert_unlinked(maker, task_id, reason):
    task = await reload_task(maker, task_id)
    assert task.status == "completed", task.error_message
    assert task.linked_transaction_id is None
    assert task.parsed_result["unlinked_reason"] == reason
    assert await all_txns(maker) == []


async def test_no_account_match(maker, user_auth):  # user has no account ending 1234
    task_id = await add_task(maker, uid(user_auth))
    await run_once(maker, "w1", MockProvider())
    await assert_unlinked(maker, task_id, "no_account_match")


async def test_ambiguous_account_match(maker, client, user_auth, acct):
    resp = await client.post(
        "/accounts",
        json={"name": "HDFC 2", "type": "bank", "last_four_digits": "1234"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 201
    task_id = await add_task(maker, uid(user_auth))
    await run_once(maker, "w1", MockProvider())
    await assert_unlinked(maker, task_id, "ambiguous_account_match")


async def test_currency_mismatch(maker, client, user_auth):
    resp = await client.post(
        "/accounts",
        json={"name": "USD", "type": "bank", "currency": "USD", "last_four_digits": "1234"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 201
    task_id = await add_task(maker, uid(user_auth))  # regex SMS is INR
    await run_once(maker, "w1", MockProvider())
    await assert_unlinked(maker, task_id, "currency_mismatch")


async def test_missing_amount(maker, user_auth, acct):
    task_id = await add_task(maker, uid(user_auth), body=UNKNOWN_SMS)
    await run_once(maker, "w1", MockProvider({"": {"amount": "garbage", "type": "debit", "last_four_digits": "1234"}}))
    await assert_unlinked(maker, task_id, "missing_amount")


async def test_other_users_account_never_matched(maker, client, user_auth):
    other = await client.post(
        "/auth/register",
        json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"},
    )
    other_headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
    resp = await client.post(
        "/accounts", json={"name": "Theirs", "type": "bank", "last_four_digits": "1234"}, headers=other_headers
    )
    assert resp.status_code == 201
    task_id = await add_task(maker, uid(user_auth))  # caller has no 1234 account
    await run_once(maker, "w1", MockProvider())
    await assert_unlinked(maker, task_id, "no_account_match")


async def test_splits_account_not_matched(maker, session, user_auth):
    await session.execute(
        text("UPDATE accounts SET last_four_digits='1234' WHERE type='splits' AND user_id=:u"),
        {"u": uid(user_auth)},
    )
    await session.commit()
    task_id = await add_task(maker, uid(user_auth))
    await run_once(maker, "w1", MockProvider())
    await assert_unlinked(maker, task_id, "no_account_match")


async def test_exception_mid_processing_fails_task_and_leaves_no_transaction(maker, user_auth, acct, monkeypatch):
    task_id = await add_task(maker, uid(user_auth))
    real = ai_service.tx_service.create_transaction

    async def create_then_explode(*args, **kwargs):
        await real(*args, **kwargs)  # transaction row IS flushed in the processing session...
        raise RuntimeError("db exploded after insert")

    monkeypatch.setattr(ai_service.tx_service, "create_transaction", create_then_explode)
    assert await run_once(maker, "w1", MockProvider()) is True

    task = await reload_task(maker, task_id)
    assert task.status == "failed" and "db exploded after insert" in task.error_message
    assert task.processed_at is not None and task.linked_transaction_id is None
    assert await all_txns(maker) == []  # ...but never committed


async def test_llm_error_fails_task(maker, user_auth, acct):
    task_id = await add_task(maker, uid(user_auth), body=UNKNOWN_SMS)
    await run_once(maker, "w1", MockProvider({"": RuntimeError("model offline")}))
    task = await reload_task(maker, task_id)
    assert task.status == "failed" and "model offline" in task.error_message


async def test_receipt_task_without_ocr_provider_fails(maker, user_auth):
    task_id = await add_task(maker, uid(user_auth), type_="receipt", raw={})
    await run_once(maker, "w1", MockProvider())
    task = await reload_task(maker, task_id)
    assert task.status == "failed" and "OCR provider" in task.error_message


async def test_run_once_on_empty_queue(maker):
    assert await run_once(maker, "w1", MockProvider()) is False


async def test_only_one_llm_call_in_flight():
    from app.ai.llm.base import SerializedLLM

    active = peak = 0

    class Slow(MockProvider):
        async def generate_json(self, prompt, system="", schema=None):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return {}

    llm = SerializedLLM(Slow())
    await asyncio.gather(*(llm.generate_json("p") for _ in range(5)))
    assert peak == 1


async def test_e2e_enqueue_then_worker(client, maker, user_auth, acct):
    resp = await client.post(
        "/ai/sms",
        json={"sender": "HDFCBK", "body": HDFC_DEBIT, "received_at": "2025-12-05T10:00:00Z"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 202
    await run_once(maker, "w1", MockProvider())
    done = (await client.get(f"/ai/tasks/{resp.json()['id']}", headers=user_auth["headers"])).json()
    assert done["status"] == "completed" and done["linked_transaction_id"]


# ---------------------------------------------------------------- fix round


async def test_claim_next_leaves_no_open_transaction(maker, user_auth):
    await add_task(maker, uid(user_auth))
    async with maker() as s:
        task = await queue.claim_next(s, "w1")
        assert task is not None and task.status == "processing"
        assert not s.in_transaction()  # no idle-in-transaction during the LLM call
    async with maker() as s:
        assert await queue.claim_next(s, "w1") is None
        assert not s.in_transaction()


async def _stuck_tasks(maker, user_auth):
    ids = {}
    for name, owner in (("mine", "me"), ("theirs", "other")):
        ids[name] = await add_task(maker, uid(user_auth))
        async with maker() as s:
            await s.execute(
                text("UPDATE ai_tasks SET status='processing', claimed_by=:o WHERE id=:i"),
                {"o": owner, "i": ids[name]},
            )
            await s.commit()
    return ids


async def test_recovery_single_instance_requeues_all_processing(maker, user_auth):
    ids = await _stuck_tasks(maker, user_auth)
    async with maker() as s:
        assert await queue.recover_stale_tasks(s, "me", single_instance=True) == 2
    for tid in ids.values():
        assert (await reload_task(maker, tid)).status == "queued"


async def test_recovery_multi_instance_requeues_only_own(maker, user_auth):
    ids = await _stuck_tasks(maker, user_auth)
    async with maker() as s:
        assert await queue.recover_stale_tasks(s, "me", single_instance=False) == 1
    assert (await reload_task(maker, ids["mine"])).status == "queued"
    assert (await reload_task(maker, ids["theirs"])).status == "processing"


async def test_rollback_failure_still_records_failed(maker, user_auth, acct, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    task_id = await add_task(maker, uid(user_auth), body=UNKNOWN_SMS)

    async def dead_rollback(self):
        raise ConnectionError("connection lost")

    monkeypatch.setattr(AsyncSession, "rollback", dead_rollback)
    await run_once(maker, "w1", MockProvider({"": RuntimeError("model offline")}))
    task = await reload_task(maker, task_id)
    assert task.status == "failed" and "model offline" in task.error_message


async def test_stuck_task_is_recovered_when_failure_recording_fails(maker, user_auth, acct, monkeypatch):
    task_id = await add_task(maker, uid(user_auth), body=UNKNOWN_SMS)

    async def broken_fail(session, tid, wid, msg):
        raise ConnectionError("db gone")

    monkeypatch.setattr(queue, "fail", broken_fail)
    with pytest.raises(ConnectionError):
        await run_once(maker, "w1", MockProvider({"": RuntimeError("x")}))
    assert (await reload_task(maker, task_id)).status == "processing"
    async with maker() as s:  # what the idle loop does
        assert await queue.recover_stale_tasks(s, "w1", single_instance=True) == 1
    assert (await reload_task(maker, task_id)).status == "queued"


# ---------------------------------------------------------------- fix round 2


async def test_idle_recovery_never_steals_another_workers_task(maker, user_auth):
    """Idle iterations use per-id recovery, even with AI_WORKER_SINGLE_INSTANCE=true."""
    from app.config import settings

    assert settings.ai_worker_single_instance is True  # the default
    task_id = await add_task(maker, uid(user_auth))
    async with maker() as s:
        await queue.claim_next(s, "worker-B")
    async with maker() as s:  # worker A's idle iteration
        assert await queue.recover_own_tasks(s, "worker-A") == 0
    row = await reload_task(maker, task_id)
    assert row.status == "processing" and row.claimed_by == "worker-B"


async def test_stolen_task_cannot_commit_a_second_transaction(maker, user_auth, acct):
    task_id = await add_task(maker, uid(user_auth))
    llm = MockProvider()
    s_b = maker()
    try:
        task_b = await queue.claim_next(s_b, "worker-B")  # B claims, then stalls (slow LLM call)
        # B is presumed dead: startup sweep requeues, A claims and finishes it
        async with maker() as s:
            assert await queue.recover_stale_tasks(s, "worker-A", single_instance=True) == 1
        assert await run_once(maker, "worker-A", llm) is True
        # B wakes up and tries to book its own transaction: the lock check sees the task is no longer B's and
        # writes nothing (Phase 20: the same check protects a task whose row a data reset removed)
        from app.ai import duplicates as dup

        with pytest.raises(dup.TaskGone):
            await ai_service.process_task(s_b, task_b, llm)
        with pytest.raises(queue.TaskLost):  # and the old guard still holds for a worker that got past it
            await queue.complete(s_b, task_id, "worker-B", {}, 0.5, None)
    finally:
        await s_b.close()
    task = await reload_task(maker, task_id)
    assert task.status == "completed" and task.claimed_by == "worker-A"
    (tx,) = await all_txns(maker)
    assert task.linked_transaction_id == tx.id


async def test_fail_is_guarded_too(maker, user_auth):
    task_id = await add_task(maker, uid(user_auth))
    async with maker() as s:
        await queue.claim_next(s, "worker-A")
    async with maker() as s:
        with pytest.raises(queue.TaskLost):
            await queue.fail(s, task_id, "worker-B", "boom")
    assert (await reload_task(maker, task_id)).status == "processing"


async def test_run_once_does_not_fail_a_task_taken_over(maker, user_auth, acct, monkeypatch):
    task_id = await add_task(maker, uid(user_auth), body=UNKNOWN_SMS)

    class StealingLLM(MockProvider):
        async def generate_json(self, prompt, system="", schema=None):
            async with maker() as s:  # while "processing", another worker takes over the task
                await queue.recover_stale_tasks(s, "A", single_instance=True)
            async with maker() as s:
                await queue.claim_next(s, "worker-A")
            raise RuntimeError("model offline")

    await run_once(maker, "worker-B", StealingLLM())
    row = await reload_task(maker, task_id)
    assert row.status == "processing" and row.claimed_by == "worker-A"
