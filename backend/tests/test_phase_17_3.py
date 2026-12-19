"""Phase 17.3 - a receipt that arrived BEFORE its bank transaction links to it (mocked providers only)."""

import asyncio
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai import reverse_link, transaction_matcher as matcher
from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.worker_main import run_once
from app.config import settings
from app.models import AITask, Split, Transaction, TransactionComponent, User
from app.review import service as review
from app.ai.processing import get_item
from tests.test_ai_worker import HDFC_DEBIT, add_task
from tests.test_receipt_flow import add_receipt, comps, count_tx, leaf_id, llm_for, task_of, tx_of, uid
from tests.test_phase_16_2 import csv_with, make_account, upload_ok

DAY = date(2025, 12, 5)  # the day HDFC_DEBIT carries
PRINTED = "16:20"  # 10 minutes before the first SMS of a test arrives (16:30 IST): inside the Phase 18.2 time gate
NO_CARD_OCR = "Fresh Mart\nTotal 250.00\nTime " + PRINTED
CARD_OCR = "Fresh Mart\nTotal 250.00\nCard XXXX1234\nTime " + PRINTED
YESTERDAY = dict(day="2025-12-04", time=None, ocr="Fresh Mart\nTotal 250.00\nCard XXXX1234")  # no printed time: only a possible match
GROCERIES = "expenses/essentials/groceries"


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


async def receipt(maker, user_auth, data_dir, *, ocr=CARD_OCR, name="r.jpg", **llm):
    """Process one receipt to completion (the receipt arrives first)."""
    llm.setdefault("day", DAY.isoformat())
    llm.setdefault("time", PRINTED)
    ocr += f"\nDate: {llm['day']}"  # a real bill prints the date the model reads (Phase 22.26)
    tid = await add_receipt(maker, uid(user_auth), data_dir, filename=name)
    assert await run_once(maker, "w1", llm_for(**llm), MockOCRProvider(ocr)) is True
    await run_once(maker, "w1", llm_for(**llm), MockOCRProvider(ocr))
    return tid


async def sms(maker, user_auth, body=HDFC_DEBIT):
    tid = await add_task(maker, uid(user_auth), body=body)
    assert await run_once(maker, "w1", MockProvider()) is True
    return tid


async def txs(maker):
    async with maker() as s:
        return (await s.execute(select(Transaction))).scalars().all()


async def set_status(maker, tx_id, status):
    async with maker() as s:
        await s.execute(text("UPDATE transactions SET status=:s WHERE id=:i"), {"s": status, "i": tx_id})
        await s.commit()


# ------------------------------------------------------------------ auto merge


async def test_receipt_then_sms_auto_merges_into_the_bank_transaction(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir)
    r = await task_of(maker, rid)
    own = r.linked_transaction_id
    assert own is not None and (await tx_of(maker, own)).status == "pending_review"

    sid = await sms(maker, user_auth)
    s_task = await task_of(maker, sid)
    bank = s_task.linked_transaction_id
    (only,) = await txs(maker)  # one transaction, not two
    assert only.id == bank and only.ai_source == "sms" and only.status == "confirmed"
    assert D(only.total_amount) == D("250.00")

    r = await task_of(maker, rid)
    assert r.linked_transaction_id is None and r.matched_transaction_id == bank
    merge = r.parsed_result["merge"]
    assert merge["merged"] is True and merge["auto"] is True and merge["reverse"] is True
    assert merge["replaced_transaction_id"] == str(own)
    groceries = await leaf_id(client, user_auth, GROCERIES)
    other = await leaf_id(client, user_auth, "expenses/miscellaneous/other")
    assert await comps(maker, bank) == sorted(
        [(groceries, D("100.00"), "Milk"), (groceries, D("120.00"), "Bread"), (other, D("30.00"), "Tax/fees/rounding")]
    )
    # nothing left of the receipt's own transaction
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(TransactionComponent).where(TransactionComponent.transaction_id == own))).scalar_one() == 0
    # Review and Processing show it as linked, not as a standalone pending item
    async with maker() as s:
        assert review._classify(await s.get(AITask, rid)) == "merged"
        assert await review.list_pending(s, uid(user_auth)) == []
        item = await get_item(s, uid(user_auth), rid)
        assert item["outcome"] == "merged" and item["transaction_id"] == bank
    # balance reflects the single bank debit only
    assert (await client.get(f"/accounts/{acct['id']}", headers=user_auth["headers"])).json()["balance"] == "750.00"


async def test_no_account_receipt_without_transaction_merges_later(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir, ocr=NO_CARD_OCR)  # no card number
    r = await task_of(maker, rid)
    assert r.parsed_result["unlinked_reason"] == "no_account" and r.linked_transaction_id is None
    assert await count_tx(maker) == 0

    sid = await sms(maker, user_auth)
    bank = (await task_of(maker, sid)).linked_transaction_id
    r = await task_of(maker, rid)
    assert r.matched_transaction_id == bank and r.parsed_result["merge"]["merged"] is True
    assert "unlinked_reason" not in r.parsed_result and "replaced_transaction_id" not in r.parsed_result["merge"]
    assert len(await comps(maker, bank)) == 3
    assert await count_tx(maker) == 1
    async with maker() as s:
        assert review._classify(await s.get(AITask, rid)) == "merged"
        assert await review.list_pending(s, uid(user_auth)) == []


# ------------------------------------------------------------------ potential / tie / confirmed


async def test_one_day_off_is_a_potential_match_and_review_can_merge_it(client, user_auth, acct, maker, data_dir):
    # exact amount, the day before, no printed time: only a possible match
    rid = await receipt(maker, user_auth, data_dir, day="2025-12-04", time=None, ocr="Fresh Mart\nTotal 250.00\nCard XXXX1234")
    own = (await task_of(maker, rid)).linked_transaction_id
    sid = await sms(maker, user_auth)
    bank = (await task_of(maker, sid)).linked_transaction_id

    r = await task_of(maker, rid)
    assert r.matched_transaction_id == bank and r.linked_transaction_id == own
    assert r.parsed_result["merge"]["merged"] is False and r.parsed_result["merge"]["tie"] is False
    assert len(await comps(maker, bank)) == 1  # untouched
    assert await count_tx(maker) == 2
    async with maker() as s:
        assert review._classify(await s.get(AITask, rid)) == "potential"
        kinds = sorted(i.kind for i in await review.list_pending(s, uid(user_auth)))
        assert "potential_match" in kinds
        assert (await get_item(s, uid(user_auth), rid))["outcome"] == "review"

    # Accepting the card keeps the bank transaction and drops the receipt's own copy.
    async with maker() as s:
        await review.merge_task(s, uid(user_auth), rid)
    r = await task_of(maker, rid)
    assert r.linked_transaction_id is None and r.parsed_result["merge"]["merged"] is True
    (only,) = await txs(maker)
    assert only.id == bank and len(await comps(maker, bank)) == 3


async def test_reverse_potential_cannot_also_create_a_second_transaction(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir, **YESTERDAY)
    await sms(maker, user_auth)
    async with maker() as s:
        with pytest.raises(review.ReviewConflict):
            await review.create_from_task(s, await s.get(User, uid(user_auth)), rid, review.schemas.CreateFromTask(account_id=uuid.UUID(acct["id"])))


async def test_two_equal_receipts_tie_and_never_auto_merge(client, user_auth, acct, maker, data_dir):
    a = await receipt(maker, user_auth, data_dir, name="a.jpg")
    b = await receipt(maker, user_auth, data_dir, name="b.jpg")
    sid = await sms(maker, user_auth)
    bank = (await task_of(maker, sid)).linked_transaction_id
    for tid in (a, b):
        r = await task_of(maker, tid)
        assert r.matched_transaction_id == bank
        assert r.parsed_result["merge"]["merged"] is False and r.parsed_result["merge"]["tie"] is True
        assert r.parsed_result["merge"]["candidate_ids"] == [str(bank)]
    assert len(await comps(maker, bank)) == 1
    assert await count_tx(maker) == 3  # bank + two receipt copies, nothing guessed


async def test_confirmed_receipt_transaction_is_never_auto_merged(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir)  # same day, exact: would auto-merge if pending
    own = (await task_of(maker, rid)).linked_transaction_id
    await set_status(maker, own, "confirmed")
    sid = await sms(maker, user_auth)
    bank = (await task_of(maker, sid)).linked_transaction_id
    r = await task_of(maker, rid)
    assert r.linked_transaction_id == own and r.matched_transaction_id == bank
    assert r.parsed_result["merge"]["merged"] is False
    assert (await tx_of(maker, own)).status == "confirmed"
    assert len(await comps(maker, bank)) == 1
    assert await count_tx(maker) == 2


# ------------------------------------------------------------------ no match


async def test_currency_mismatch_receipt_does_not_link(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir, currency="USD")
    r = await task_of(maker, rid)
    assert r.parsed_result["unlinked_reason"] == "currency_mismatch" and r.linked_transaction_id is None
    sid = await sms(maker, user_auth)
    bank = (await task_of(maker, sid)).linked_transaction_id
    r = await task_of(maker, rid)
    assert r.matched_transaction_id is None and r.parsed_result["unlinked_reason"] == "currency_mismatch"
    assert len(await comps(maker, bank)) == 1


async def test_no_candidate_leaves_everything_alone(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir, total="400.00", ocr="Fresh Mart\nTotal 400.00\nCard XXXX1234",
                        items=[{"name": "Milk", "total": "400"}])
    own = (await task_of(maker, rid)).linked_transaction_id
    await sms(maker, user_auth)
    r = await task_of(maker, rid)
    assert r.matched_transaction_id is None and r.linked_transaction_id == own and "merge" not in r.parsed_result
    assert await count_tx(maker) == 2

    far = await receipt(maker, user_auth, data_dir, name="far.jpg", day="2025-11-20")  # outside the 3-day window
    assert (await task_of(maker, far)).matched_transaction_id is None


async def test_other_users_receipt_is_never_linked(client, user_auth, acct, maker, data_dir):
    resp = await client.post(
        "/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"}
    )
    other_id = uuid.UUID(resp.json()["user"]["id"]) if "user" in resp.json() else None
    if other_id is None:
        pytest.skip("register response has no user id")
    path_task = await add_receipt(maker, other_id, data_dir, filename="o.jpg")
    assert await run_once(maker, "w1", llm_for(day=DAY.isoformat()), MockOCRProvider("Fresh Mart\nTotal 250.00")) is True
    assert await run_once(maker, "w1", llm_for(day=DAY.isoformat()), MockOCRProvider("Fresh Mart\nTotal 250.00")) is True
    await sms(maker, user_auth)
    assert (await task_of(maker, path_task)).matched_transaction_id is None


# ------------------------------------------------------------------ undo


async def test_unmerge_after_reverse_merge_restores_the_bank_transaction(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir, ocr=NO_CARD_OCR)  # no own transaction
    sid = await sms(maker, user_auth)
    bank = (await task_of(maker, sid)).linked_transaction_id
    before_components = [(D("250.00"), None)]
    async with maker() as s:
        await review.unmerge_task(s, uid(user_auth), rid)
    # the bank transaction is back as the SMS made it
    row = await tx_of(maker, bank)
    assert row.status == "confirmed" and D(row.total_amount) == D("250.00")
    got = await comps(maker, bank)
    assert [(a, d) for _, a, d in got] == before_components
    # the receipt had no transaction of its own, so it returns as an unlinked item
    r = await task_of(maker, rid)
    assert r.parsed_result["merge"]["merged"] is False and r.parsed_result["unlinked_reason"] == "unmerged"
    assert r.linked_transaction_id is None
    assert await count_tx(maker) == 1
    async with maker() as s:
        assert review._classify(await s.get(AITask, rid)) == "unlinked"


# ------------------------------------------------------------------ forward path unchanged


async def test_sms_then_receipt_still_auto_merges(client, user_auth, acct, maker, data_dir):
    sid = await sms(maker, user_auth)  # arrives 15:30 IST
    bank = (await task_of(maker, sid)).linked_transaction_id
    rid = await receipt(maker, user_auth, data_dir, time="15:20", ocr=CARD_OCR.replace(PRINTED, "15:20"))
    r = await task_of(maker, rid)
    assert r.matched_transaction_id == bank and r.parsed_result["merge"]["merged"] is True
    assert "reverse" not in r.parsed_result["merge"]
    assert await count_tx(maker) == 1 and len(await comps(maker, bank)) == 3


# ------------------------------------------------------------------ locking / concurrency


async def test_locked_receipt_is_skipped_not_double_merged(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir, ocr=NO_CARD_OCR)  # unlinked, no tx
    sid = None
    async with maker() as holder:
        await holder.execute(select(AITask).where(AITask.id == rid).with_for_update())  # someone holds the row
        sid = await sms(maker, user_auth)  # must not block or merge
    r = await task_of(maker, rid)
    assert r.matched_transaction_id is None and r.parsed_result["unlinked_reason"] == "no_account"
    assert (await task_of(maker, sid)).status == "completed"


async def test_two_bank_transactions_cannot_both_take_one_receipt(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir, ocr=NO_CARD_OCR)
    async with maker() as s1, maker() as s2:
        user = uid(user_auth)
        accounts = (await client.get("/accounts", headers=user_auth["headers"])).json()
        account_id = uuid.UUID(accounts[0]["id"])
        cat = uuid.UUID(await leaf_id(client, user_auth, GROCERIES))

        async def bank(session):
            t = Transaction(
                user_id=user, date=datetime(2025, 12, 5, 11, 0, tzinfo=timezone.utc), description="x", total_amount=D("250.00"),
                currency="INR", type="expense", source_account_id=account_id, status="pending_review", ai_source="sms",
                time_precision="minute",
            )
            session.add(t)
            await session.flush()
            session.add(TransactionComponent(transaction_id=t.id, category_id=cat, amount=D("250.00")))
            await session.flush()
            return t

        t1, t2 = await bank(s1), await bank(s2)
        first = await reverse_link.link_receipts(s1, t1)  # holds the receipt row until s1 commits
        second = await reverse_link.link_receipts(s2, t2)  # skips the locked row
        assert first == rid and second is None
        await s2.commit()
        await s1.commit()
    r = await task_of(maker, rid)
    assert r.matched_transaction_id == t1.id and r.parsed_result["merge"]["merged"] is True


# ------------------------------------------------------------------ statement rows


async def test_statement_row_links_to_an_earlier_receipt(client, user_auth, session, maker):
    h = user_auth["headers"]
    account = await make_account(client, h)
    cat = await leaf_id(client, user_auth, "expenses/lifestyle/subscriptions")
    user = uid(user_auth)
    task = AITask(
        user_id=user, type="receipt", status="completed", confidence=0.9,
        parsed_result={
            "unlinked_reason": "no_account", "filename": "n.jpg", "total_amount": "649.00", "date": "2026-11-07", "currency": "INR",
            "items": [{"description": "Plan", "category_path": "expenses/lifestyle/subscriptions", "category_id": cat, "amount": "649.00"}],
        },
    )
    session.add(task)
    await session.flush()
    await session.commit()
    task_id = task.id

    body = await upload_ok(client, h, account["id"], "s.csv", csv_with(["07/11/26,UPI-NETFLIX-x,649.00,", "09/11/26,UPI-OTHER-y,77.00,"]))
    resp = await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    assert resp.status_code == 200, resp.text

    session.expire_all()
    t = (await session.execute(select(AITask).where(AITask.id == task_id))).scalar_one()
    # A statement row has a date and no time of day, so the receipt can only be a possible match (Phase 18.2).
    assert t.linked_transaction_id is None and t.parsed_result["merge"]["merged"] is False
    assert t.parsed_result["merge"]["why_code"] == "no_printed_time"
    merged_into = (await session.execute(select(Transaction).where(Transaction.id == t.matched_transaction_id))).scalar_one()
    assert merged_into.ai_source == "statement" and D(merged_into.total_amount) == D("649.00")
    all_txs = (await session.execute(select(Transaction))).scalars().all()
    assert len(all_txs) == 2  # the Netflix row and the 77.00 row


# ------------------------------------------------------------------ review round 2


async def _create(maker, user_auth, rid, account_id):
    async with maker() as s:
        return await review.create_from_task(
            s, await s.get(User, uid(user_auth)), rid, review.schemas.CreateFromTask(account_id=uuid.UUID(account_id))
        )


async def test_forward_potential_then_create_is_not_a_reverse_potential(client, user_auth, acct, maker, data_dir):
    sid = await sms(maker, user_auth)
    bank = (await task_of(maker, sid)).linked_transaction_id
    rid = await receipt(maker, user_auth, data_dir, day="2025-12-04", ocr="Fresh Mart\nTotal 250.00")  # no account
    r = await task_of(maker, rid)
    assert r.matched_transaction_id == bank and r.parsed_result["merge"]["merged"] is False  # forward potential
    created = (await _create(maker, user_auth, rid, acct["id"])).transaction.id
    r = await task_of(maker, rid)
    assert r.linked_transaction_id == created
    async with maker() as s:
        assert review._classify(await s.get(AITask, rid)) is None
        items = await review.list_pending(s, uid(user_auth))
        assert rid not in [i.task_id for i in items if i.kind == "potential_match"]
        with pytest.raises(review.ReviewConflict):
            await review.merge_task(s, uid(user_auth), rid)
    async with maker() as s:
        with pytest.raises(review.ReviewConflict):
            await review.dismiss_task(s, uid(user_auth), rid)
    assert (await tx_of(maker, created)) is not None  # the user's transaction survived


async def test_unmerge_then_create_is_not_reviewable_again(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir, ocr=NO_CARD_OCR)  # no own transaction
    await sms(maker, user_auth)
    async with maker() as s:
        await review.unmerge_task(s, uid(user_auth), rid)
    created = (await _create(maker, user_auth, rid, acct["id"])).transaction.id
    async with maker() as s:
        assert review._classify(await s.get(AITask, rid)) is None
        with pytest.raises(review.ReviewConflict):
            await review.dismiss_task(s, uid(user_auth), rid)
    assert (await tx_of(maker, created)) is not None


async def test_edited_or_tagged_or_noted_receipt_transaction_is_never_auto_merged(client, user_auth, acct, maker, data_dir):
    h = user_auth["headers"]
    tag = (await client.post("/tags", json={"name": "keep", "color": "#1ABC9C"}, headers=h)).json()
    other = await leaf_id(client, user_auth, "expenses/miscellaneous/other")
    edits = [
        {"notes": "my note"},
        {"tag_ids": [tag["id"]]},
        {"components": [{"category_id": other, "amount": "250.00", "description": "edited"}]},
    ]
    for n, edit in enumerate(edits):
        rid = await receipt(maker, user_auth, data_dir, name=f"e{n}.jpg")
        own = (await task_of(maker, rid)).linked_transaction_id
        assert (await client.put(f"/transactions/{own}", json=edit, headers=h)).status_code == 200
        sid = await sms(maker, user_auth)
        bank = (await task_of(maker, sid)).linked_transaction_id
        r = await task_of(maker, rid)
        assert r.matched_transaction_id == bank and r.parsed_result["merge"]["merged"] is False, edit
        assert r.linked_transaction_id == own and (await tx_of(maker, own)) is not None
        # clean up so the next round is independent
        async with maker() as s:
            await s.execute(text("DELETE FROM ai_tasks WHERE id IN (:r, :s)"), {"r": rid, "s": sid})
            await s.execute(text("DELETE FROM transactions WHERE id IN (:a,:b)"), {"a": own, "b": bank})
            await s.commit()


async def test_manual_merge_of_reverse_potential_keeps_user_edits_and_undo_restores(client, user_auth, acct, maker, data_dir):
    h = user_auth["headers"]
    tag = (await client.post("/tags", json={"name": "team-outing", "color": "#1ABC9C"}, headers=h)).json()
    dining = await leaf_id(client, user_auth, "expenses/food-and-dining/dining-out")
    rid = await receipt(maker, user_auth, data_dir)
    own = (await task_of(maker, rid)).linked_transaction_id
    patch = {
        "notes": "team lunch",
        "tag_ids": [tag["id"]],
        "components": [{"category_id": dining, "amount": "250.00", "description": "Lunch"}],
    }
    assert (await client.put(f"/transactions/{own}", json=patch, headers=h)).status_code == 200
    sid = await sms(maker, user_auth)
    bank = (await task_of(maker, sid)).linked_transaction_id
    # only the card is actionable: the receipt's own transaction is not a second pending item
    async with maker() as s:
        items = await review.list_pending(s, uid(user_auth))
        assert [i.kind for i in items] == ["potential_match"]
        assert await review.count_pending(s, uid(user_auth)) == 1
    before = await comps(maker, bank)
    async with maker() as s:
        await review.merge_task(s, uid(user_auth), rid)
    assert await comps(maker, bank) == [(dining, D("250.00"), "Lunch")]
    row = await tx_of(maker, bank)
    assert row.notes == "team lunch"
    got = (await client.get(f"/transactions/{bank}", headers=h)).json()
    assert [t["id"] for t in got["tags"]] == [tag["id"]]
    assert (await task_of(maker, rid)).linked_transaction_id is None
    assert await count_tx(maker) == 1
    async with maker() as s:
        await review.unmerge_task(s, uid(user_auth), rid)
    # the bank transaction is back as the SMS made it
    assert await comps(maker, bank) == before
    assert (await tx_of(maker, bank)).notes is None
    got = (await client.get(f"/transactions/{bank}", headers=h)).json()
    assert got["tags"] == []
    # a true undo: the receipt's own transaction is back with the user's edits, and the task is plain-linked
    r = await task_of(maker, rid)
    assert r.linked_transaction_id is not None and r.matched_transaction_id is None
    assert "merge" not in r.parsed_result and "unlinked_reason" not in r.parsed_result
    back = await tx_of(maker, r.linked_transaction_id)
    assert back.ai_source == "receipt" and back.ai_task_id == rid and back.status == "pending_review"
    assert back.notes == "team lunch" and D(back.total_amount) == D("250.00")
    assert await comps(maker, back.id) == [(dining, D("250.00"), "Lunch")]
    got = (await client.get(f"/transactions/{back.id}", headers=h)).json()
    assert [t["id"] for t in got["tags"]] == [tag["id"]]
    assert await count_tx(maker) == 2
    async with maker() as s:
        assert review._classify(await s.get(AITask, rid)) is None
        assert (await get_item(s, uid(user_auth), rid))["outcome"] == "review"


async def test_auto_merge_undo_brings_the_receipt_transaction_back(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir)
    own = await tx_of(maker, (await task_of(maker, rid)).linked_transaction_id)
    own_comps = await comps(maker, own.id)
    sid = await sms(maker, user_auth)
    bank = (await task_of(maker, sid)).linked_transaction_id
    assert await count_tx(maker) == 1
    async with maker() as s:
        await review.unmerge_task(s, uid(user_auth), rid)
    r = await task_of(maker, rid)
    back = await tx_of(maker, r.linked_transaction_id)
    assert back.id != own.id and back.status == "pending_review" and D(back.total_amount) == D("250.00")
    assert back.date == own.date and back.description == own.description and back.source_account_id == own.source_account_id
    assert await comps(maker, back.id) == own_comps
    assert len(await comps(maker, bank)) == 1 and (await tx_of(maker, bank)).status == "confirmed"
    assert await count_tx(maker) == 2


async def test_manual_merge_refuses_when_the_receipt_transaction_has_splits(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir, **YESTERDAY)
    own = (await task_of(maker, rid)).linked_transaction_id
    await set_status(maker, own, "confirmed")
    await sms(maker, user_auth)
    async with maker() as s:
        s.add(Split(transaction_id=own, person_name="Asha", amount=D("50.00"), type="owed_to_me", is_settled=True))
        await s.commit()
    async with maker() as s:
        with pytest.raises(review.ReviewConflict):
            await review.merge_task(s, uid(user_auth), rid)
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(Split).where(Split.transaction_id == own))).scalar_one() == 1
    assert (await tx_of(maker, own)) is not None
    assert (await task_of(maker, rid)).parsed_result["merge"]["merged"] is False


async def test_dismissing_a_reverse_potential_returns_to_a_plain_linked_receipt(client, user_auth, acct, maker, data_dir):
    rid = await receipt(maker, user_auth, data_dir, **YESTERDAY)
    own = (await task_of(maker, rid)).linked_transaction_id
    await sms(maker, user_auth)
    async with maker() as s:
        await review.dismiss_task(s, uid(user_auth), rid)
    r = await task_of(maker, rid)
    assert r.linked_transaction_id == own and r.matched_transaction_id is None
    assert "merge" not in r.parsed_result and "dismissed" not in r.parsed_result
    async with maker() as s:
        assert (await get_item(s, uid(user_auth), rid))["outcome"] == "review"  # its own pending transaction
        items = await review.list_pending(s, uid(user_auth))
        assert [i.kind for i in items] == ["transaction"]  # its own copy is a normal review item again


# ------------------------------------------------------------------ savepoint failure


async def test_lookup_failure_never_blocks_the_sms_transaction(client, user_auth, acct, maker, data_dir, monkeypatch):
    rid = await receipt(maker, user_auth, data_dir)

    async def boom(session, tx):
        raise RuntimeError("boom")

    monkeypatch.setattr(reverse_link, "_candidates", boom)
    sid = await sms(maker, user_auth)
    t = await task_of(maker, sid)
    assert t.status == "completed" and t.linked_transaction_id is not None
    bank = await tx_of(maker, t.linked_transaction_id)
    assert bank.ai_source == "sms" and bank.status == "confirmed"
    r = await task_of(maker, rid)
    assert r.matched_transaction_id is None and "merge" not in r.parsed_result
    assert await count_tx(maker) == 2


async def test_statement_rows_survive_a_failing_lookup(client, user_auth, session, monkeypatch):
    h = user_auth["headers"]
    account = await make_account(client, h)

    async def boom(session, tx):
        raise RuntimeError("boom")

    monkeypatch.setattr(reverse_link, "_candidates", boom)
    body = await upload_ok(
        client, h, account["id"], "s.csv", csv_with(["07/11/26,UPI-A-x,649.00,", "08/11/26,UPI-B-y,77.00,", "09/11/26,UPI-C-z,12.00,"])
    )
    resp = await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["added"] == 3
    assert (await session.execute(select(func.count()).select_from(Transaction))).scalar_one() == 3
