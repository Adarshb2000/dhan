"""Phase 17.4 - why a message was dismissed, and overriding it (mocked providers only)."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai import processing
from app.ai.llm.mock_provider import MockProvider
from app.ai.sms_parser import parse_sms
from app.ai.worker_main import run_once
from app.documents import service as documents
from app.models import Account, AITask, Receipt, Transaction
from tests.test_ai_worker import add_task, all_txns, reload_task
from tests.test_phase_8_1 import NETFLIX
from tests.test_receipt_flow import add_receipt
from tests.test_review import acct, register_other, uid  # noqa: F401

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

ICICI_USING = (
    "INR 1,250.00 spent using ICICI Bank Card XX3005 on 08-Dec-26 on AMAZON. Avl Limit: INR 98,750.00. "
    "If not you, call 1800 2662/SMS BLOCK 3005 to 9215676766."
)
ICICI_ON = (
    "Rs 25,219.00 spent on ICICI Bank Card XX3005 on 08-Dec-26 at MERCHANT NAME. Avl Lmt: Rs 74,781.00. "
    "If not you, call 1800 2662/SMS BLOCK 3005 to 9215676766."
)


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


# ------------------------------------------------------------------ regex


@pytest.mark.parametrize(
    "body,amount,merchant",
    [(ICICI_USING, "1250.00", "AMAZON"), (ICICI_ON, "25219.00", "MERCHANT NAME")],
)
async def test_icici_card_spend_regex(body, amount, merchant):
    llm = MockProvider()
    parsed = await parse_sms("ICICIB", body, NOW, llm)
    assert parsed.source == "regex" and llm.calls == []
    assert parsed.amount == Decimal(amount)  # the spend, never the available limit
    assert parsed.type == "debit"
    assert parsed.last_four == "3005"
    assert parsed.merchant == merchant
    assert parsed.date.isoformat() == "2026-12-08"
    assert parsed.balance_after is None  # "Avl Limit" is not a balance


async def test_icici_card_footer_alone_is_not_a_transaction():
    llm = MockProvider()
    parsed = await parse_sms("ICICIB", "If not you, call 1800 2662/SMS BLOCK 3005 to 9215676766.", NOW, llm)
    assert parsed.source != "regex"


# ------------------------------------------------------------------ fail-safe


def verdict(**over):
    return {"Message:": {**NETFLIX["Message:"], **over}}


async def test_icici_spend_without_account_goes_to_review_unlinked(client, maker, user_auth):
    tid = await add_task(maker, uid(user_auth), body=ICICI_ON, sender="ICICIB")
    await run_once(maker, "w1", MockProvider())
    task = await reload_task(maker, tid)
    assert task.parsed_result["unlinked_reason"] == "no_account_match"
    assert "dismissed" not in task.parsed_result
    pending = (await client.get("/review/pending", headers=user_auth["headers"])).json()
    assert [i["task_id"] for i in pending] == [str(tid)]


async def test_model_doubt_with_amount_and_money_word_and_no_account_goes_to_review(client, maker, user_auth, acct):
    tid = await add_task(maker, uid(user_auth), body="INR 899.00 spent on Card XX9999")
    await run_once(maker, "w1", MockProvider(verdict(last_four_digits="9999")))
    task = await reload_task(maker, tid)
    assert task.parsed_result["unlinked_reason"] == "no_account_match"
    assert task.parsed_result["model_said_not_transaction"] is True
    assert "dismissed" not in task.parsed_result
    assert task.status == "completed" and await all_txns(maker) == []
    item = (await client.get(f"/ai/tasks/{tid}", headers=user_auth["headers"])).json()
    assert item["outcome"] == "review"
    assert item["reason"].startswith("No account ends in 9999")


async def test_promo_with_amount_but_no_money_word_is_still_dismissed(maker, user_auth, acct):
    tid = await add_task(maker, uid(user_auth), body="Great offer: flat Rs 500 off on your next order. T&C apply")
    await run_once(maker, "w1", MockProvider(verdict(last_four_digits="9999")))
    task = await reload_task(maker, tid)
    assert task.parsed_result["dismissed"] is True
    assert task.parsed_result["dismissed_by"] == "auto" and task.parsed_result["dismiss_reason"] == "not_transaction"


async def test_amount_free_message_is_dismissed(maker, user_auth, acct):
    tid = await add_task(maker, uid(user_auth), body="You have spent a lot this month, check your offers")
    await run_once(maker, "w1", MockProvider({"Message:": {"is_transaction": False}}))
    task = await reload_task(maker, tid)
    assert task.parsed_result["dismissed"] is True and task.parsed_result["dismissed_by"] == "auto"


async def test_otp_is_dismissed_with_reason(maker, user_auth, acct):
    llm = MockProvider()
    tid = await add_task(maker, uid(user_auth), body="OTP: 482913 for FLIPKART, Card ending 1234")
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, tid)
    assert llm.calls == []
    assert task.parsed_result["dismissed_by"] == "auto" and task.parsed_result["dismiss_reason"] == "otp"


# ------------------------------------------------------------------ who dismissed


async def test_user_dismiss_in_review_records_user(client, maker, user_auth):
    tid = await add_task(maker, uid(user_auth), body=ICICI_ON, sender="ICICIB")
    await run_once(maker, "w1", MockProvider())
    h = user_auth["headers"]
    assert (await client.post(f"/review/tasks/{tid}/dismiss", headers=h)).status_code == 200
    task = await reload_task(maker, tid)
    assert task.parsed_result["dismissed_by"] == "user" and task.parsed_result["dismiss_reason"] == "user"
    item = (await client.get(f"/ai/tasks/{tid}", headers=h)).json()
    assert item["outcome"] == "dismissed" and item["reason"] == "Dismissed by you"


async def test_user_discard_of_locked_document_records_user(maker, user_auth, tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    tid = await add_receipt(maker, uid(user_auth), tmp_path)
    async with maker() as s:
        await s.execute(update(Receipt).where(Receipt.ai_task_id == tid).values(needs_password=True))
        await s.commit()
    async with maker() as s:
        await documents.discard_receipt(s, uid(user_auth), tid)
    task = await reload_task(maker, tid)
    assert task.parsed_result["dismissed_by"] == "user" and task.parsed_result["dismiss_reason"] == "user"


async def test_legacy_dismissed_row_reads_as_before(client, maker, user_auth):
    async with maker() as s:
        t = AITask(user_id=uid(user_auth), type="sms", status="completed", raw_input="{}",
                   parsed_result={"unlinked_reason": "not_transaction", "dismissed": True})
        s.add(t)
        await s.commit()
        tid = t.id
    item = (await client.get(f"/ai/tasks/{tid}", headers=user_auth["headers"])).json()
    assert item["outcome"] == "dismissed" and item["reason"] == "Dismissed in Review"


# ------------------------------------------------------------------ details never leak content


SECRET_BODY = "INR 899.00 spent on Card XX9999 at SECRETSHOP 4242 hush-hush-body"


async def test_details_have_parsed_fields_only(client, maker, user_auth):
    tid = await add_task(maker, uid(user_auth), body=SECRET_BODY)
    await run_once(maker, "w1", MockProvider(verdict(last_four_digits="9999")))
    async with maker() as s:  # plant content that must never be echoed
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        task.parsed_result = {**task.parsed_result, "body": "RAWBODY", "sealed": "SEALED", "ocr_text": "OCRTEXT", "subject": "SUBJ"}
        task.ocr_text = "OCRTEXT"
        await s.commit()
    item = (await client.get(f"/ai/tasks/{tid}", headers=user_auth["headers"])).json()
    details = item["details"]
    assert Decimal(details["amount"]) == Decimal("899") and details["last_four"] == "9999" and details["source"] == "llm"
    assert "confidence" in details and details["reason"]
    dump = json.dumps(details)
    for leaked in ("RAWBODY", "SEALED", "OCRTEXT", "SUBJ", "hush-hush-body"):
        assert leaked not in dump
    assert set(details) <= {"amount", "type", "last_four", "merchant", "date", "currency", "source", "confidence",
                            "dismissed_by", "reason"}


async def test_mail_origin_details_hide_content(client, maker, user_auth):
    async with maker() as s:
        t = AITask(user_id=uid(user_auth), type="email", status="completed", raw_input=None,
                   parsed_result={"amount": "10.00", "attachments": [{"filename": "secret.pdf", "path": "/x"}],
                                  "unlinked_reason": "no_account_match", "last_four": "1111"})
        s.add(t)
        await s.commit()
        tid = t.id
    item = (await client.get(f"/ai/tasks/{tid}", headers=user_auth["headers"])).json()
    assert "secret.pdf" not in json.dumps(item["details"])
    assert item["actions"] == ["add_account"] and item["add_account_last_four"] == "1111"


# ------------------------------------------------------------------ overrides


async def dismissed_task(maker, user_auth, client):
    tid = await add_task(maker, uid(user_auth), body="INR 899.00 spent on Card XX9999")
    await run_once(maker, "w1", MockProvider(verdict(last_four_digits="9999", amount="899")))
    return tid


async def test_to_review_clears_dismissal_and_appears_in_review(client, maker, user_auth, acct):
    h = user_auth["headers"]
    tid = await add_task(maker, uid(user_auth), body="Flat Rs 500 off on your order")
    await run_once(maker, "w1", MockProvider(verdict(last_four_digits="9999")))
    assert (await reload_task(maker, tid)).parsed_result["dismissed"] is True
    item = (await client.get(f"/ai/tasks/{tid}", headers=h)).json()
    assert "to_review" in item["actions"]
    resp = await client.post(f"/ai/tasks/{tid}/to-review", headers=h)
    assert resp.status_code == 200 and resp.json()["outcome"] == "review"
    parsed = (await reload_task(maker, tid)).parsed_result
    assert "dismissed" not in parsed and "dismissed_by" not in parsed and parsed["unlinked_reason"]
    pending = (await client.get("/review/pending", headers=h)).json()
    assert [i["task_id"] for i in pending] == [str(tid)]
    # now it is in Review, not dismissed: a second call is a conflict
    assert (await client.post(f"/ai/tasks/{tid}/to-review", headers=h)).status_code == 409


async def test_to_review_refusals(client, maker, user_auth, acct):
    h = user_auth["headers"]
    async with maker() as s:
        linked = AITask(user_id=uid(user_auth), type="sms", status="completed", raw_input="{}",
                        parsed_result={"dismissed": True}, linked_transaction_id=None)
        page = AITask(user_id=uid(user_auth), type="statement_page", status="completed", parsed_result={})
        queued = AITask(user_id=uid(user_auth), type="sms", status="queued", raw_input="{}")
        s.add_all([linked, page, queued])
        await s.commit()
    assert (await client.post(f"/ai/tasks/{page.id}/to-review", headers=h)).status_code == 409
    assert (await client.post(f"/ai/tasks/{queued.id}/to-review", headers=h)).status_code == 409
    assert (await client.post(f"/ai/tasks/{uuid.uuid4()}/to-review", headers=h)).status_code == 404
    other = await register_other(client)
    assert (await client.post(f"/ai/tasks/{linked.id}/to-review", headers=other)).status_code == 404
    assert (await client.post(f"/ai/tasks/{linked.id}/reprocess", headers=other)).status_code == 404
    assert (await client.post(f"/ai/tasks/{linked.id}/to-review")).status_code == 401


async def test_to_review_refused_with_transaction(client, maker, user_auth, acct):
    h = user_auth["headers"]
    tid = await add_task(maker, uid(user_auth), body="INR 50.00 debited from a/c **1234 on 05-12-25 to VPA shop@upi")
    await run_once(maker, "w1", MockProvider())
    assert (await reload_task(maker, tid)).linked_transaction_id is not None
    assert (await client.post(f"/ai/tasks/{tid}/to-review", headers=h)).status_code == 409
    assert (await client.post(f"/ai/tasks/{tid}/reprocess", headers=h)).status_code == 409


async def test_reprocess_requeues_from_stored_input_and_keeps_priority(client, maker, user_auth, acct):
    h = user_auth["headers"]
    tid = await add_task(maker, uid(user_auth), body="Flat Rs 500 off on your order")
    await run_once(maker, "w1", MockProvider(verdict(last_four_digits="9999")))
    async with maker() as s:
        await s.execute(update(AITask).where(AITask.id == tid).values(priority=1))
        await s.commit()
    resp = await client.post(f"/ai/tasks/{tid}/reprocess", headers=h)
    assert resp.status_code == 200 and resp.json()["status"] == "queued"
    task = await reload_task(maker, tid)
    assert task.status == "queued" and task.priority == 1 and task.model == "text"
    assert task.parsed_result is None and task.confidence is None and task.processed_at is None
    assert task.raw_input is not None
    # the worker picks it up and finishes it again
    await run_once(maker, "w1", MockProvider({"Message:": {"is_transaction": False}}))
    assert (await reload_task(maker, tid)).status == "completed"


async def test_reprocess_refusals(client, maker, user_auth, acct):
    h = user_auth["headers"]
    async with maker() as s:
        erased = AITask(user_id=uid(user_auth), type="email", status="completed", raw_input=None,
                        parsed_result={"unlinked_reason": "no_account_match"})
        page = AITask(user_id=uid(user_auth), type="statement_page", status="completed", raw_input="{}", parsed_result={})
        chained = AITask(user_id=uid(user_auth), type="email", status="completed", raw_input="{}",
                         parsed_result={"receipt_task_ids": [str(uuid.uuid4())]})
        failed = AITask(user_id=uid(user_auth), type="sms", status="failed", raw_input="{}")
        s.add_all([erased, page, chained, failed])
        await s.commit()
    for t in (erased, page, chained, failed):
        assert (await client.post(f"/ai/tasks/{t.id}/reprocess", headers=h)).status_code == 409


async def test_reprocess_shares_the_retry_limit(client, maker, user_auth, acct, monkeypatch):
    h = user_auth["headers"]
    monkeypatch.setattr(processing, "RETRY_LIMIT", 2)
    ids = []
    for _ in range(3):
        async with maker() as s:
            t = AITask(user_id=uid(user_auth), type="sms", status="completed", raw_input='{"sender":"X","body":"hi","received_at":"2026-12-01T00:00:00+00:00"}',
                       parsed_result={"unlinked_reason": "no_account_match", "last_four": "9999"})
            s.add(t)
            await s.commit()
            ids.append(t.id)
    failed = AITask(user_id=uid(user_auth), type="sms", status="failed", raw_input="{}", error_message="x")
    async with maker() as s:
        s.add(failed)
        await s.commit()
    assert (await client.post(f"/ai/tasks/{ids[0]}/reprocess", headers=h)).status_code == 200
    assert (await client.post(f"/ai/tasks/{failed.id}/retry", headers=h)).status_code == 200  # shares the window
    assert (await client.post(f"/ai/tasks/{ids[1]}/reprocess", headers=h)).status_code == 429
    assert (await reload_task(maker, ids[1])).status == "completed"


# ------------------------------------------------------------------ recheck on account change


async def make_unmatched(maker, user_auth, last_four="3005", *, days_old=1, dismissed=None, reason="no_account_match",
                         type_="sms", raw='{"sender":"X","body":"b","received_at":"2026-12-01T00:00:00+00:00"}'):
    parsed = {
        "unlinked_reason": reason, "last_four": last_four, "amount": "100.00", "type": "debit", "merchant": "Corner Shop",
        "date": "2026-12-01", "currency": "INR", "confidence": 0.98, "source": "regex", "is_transaction": True,
    }
    if dismissed == "auto":
        parsed.update(unlinked_reason="not_transaction", dismissed=True, dismissed_by="auto", dismiss_reason="not_transaction")
    elif dismissed == "user":
        parsed.update(dismissed=True, dismissed_by="user", dismiss_reason="user")
    elif dismissed == "otp":
        parsed.update(unlinked_reason="not_transaction", dismissed=True, dismissed_by="auto", dismiss_reason="otp")
    async with maker() as s:
        t = AITask(user_id=uid(user_auth), type=type_, status="completed", raw_input=raw, parsed_result=parsed,
                   created_at=datetime.now(timezone.utc) - timedelta(days=days_old))
        s.add(t)
        await s.commit()
        return t.id


async def add_card(client, user_auth, last_four="3005"):
    resp = await client.post(
        "/accounts", json={"name": "ICICI Card", "type": "credit_card", "last_four_digits": last_four},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_account_create_rematches_waiting_items(client, maker, user_auth):
    plain = await make_unmatched(maker, user_auth)
    auto = await make_unmatched(maker, user_auth, dismissed="auto")
    user_dismissed = await make_unmatched(maker, user_auth, dismissed="user")
    otp = await make_unmatched(maker, user_auth, dismissed="otp")
    other_digits = await make_unmatched(maker, user_auth, last_four="1111")
    old = await make_unmatched(maker, user_auth, days_old=400)  # Phase 22.9: no time limit
    erased = await make_unmatched(maker, user_auth, raw=None)  # nor does it need the message text
    await add_card(client, user_auth)
    for tid in (plain, old, erased):
        t = await reload_task(maker, tid)
        assert t.status == "completed" and t.linked_transaction_id is not None
        assert "unlinked_reason" not in t.parsed_result
    for tid in (auto, user_dismissed, otp, other_digits):  # dismissed ones are never brought back
        t = await reload_task(maker, tid)
        assert t.status == "completed" and t.linked_transaction_id is None


async def test_account_create_with_other_users_tasks_untouched(client, maker, user_auth):
    other = await register_other(client)
    mine = await make_unmatched(maker, user_auth)
    await add_card(client, user_auth)
    assert (await reload_task(maker, mine)).linked_transaction_id is not None
    # another user's card with the same digits does not touch mine
    again = await make_unmatched(maker, user_auth)
    r = await client.post("/accounts", json={"name": "C", "type": "credit_card", "last_four_digits": "3005"}, headers=other)
    assert r.status_code == 201
    assert (await reload_task(maker, again)).linked_transaction_id is None


async def test_last_four_change_rematches_and_unrelated_edit_does_not(client, maker, user_auth):
    h = user_auth["headers"]
    card = await add_card(client, user_auth, "1111")
    tid = await make_unmatched(maker, user_auth)
    assert (await client.put(f"/accounts/{card['id']}", json={"name": "Renamed"}, headers=h)).status_code == 200
    assert (await reload_task(maker, tid)).linked_transaction_id is None
    assert (await client.put(f"/accounts/{card['id']}", json={"last_four_digits": "3005"}, headers=h)).status_code == 200
    assert (await reload_task(maker, tid)).linked_transaction_id is not None


async def test_recheck_is_bounded_and_idempotent(client, maker, user_auth, monkeypatch):
    ids = [await make_unmatched(maker, user_auth) for _ in range(5)]
    # an account that is not there yet: the items stay as they are
    monkeypatch.setattr(processing, "RECHECK_CAP", 3)
    monkeypatch.setattr(processing, "RECHECK_BATCH", 2)
    async with maker() as s:
        assert await processing.recheck_review(s, uid(user_auth), ["3005"]) == 0
    async with maker() as s:  # the account arrives without going through the account endpoints
        s.add(Account(user_id=uid(user_auth), name="C", type="credit_card", currency="INR", last_four_digits="3005"))
        await s.commit()
    async with maker() as s:
        assert await processing.recheck_review(s, uid(user_auth), ["3005"]) == 3
    async with maker() as s:
        assert await processing.recheck_review(s, uid(user_auth), ["3005"]) == 2  # the rest, never the same ones
    async with maker() as s:
        assert await processing.recheck_review(s, uid(user_auth), ["3005"]) == 0
    for i in ids:
        assert (await reload_task(maker, i)).linked_transaction_id is not None
    assert len(await all_txns(maker)) == 5


async def test_recheck_swallows_internal_errors(maker, user_auth, monkeypatch):
    async with maker() as s:
        async def fail(*a, **k):
            raise RuntimeError("db hiccup")

        monkeypatch.setattr(s, "execute", fail)
        assert await processing.recheck_review(s, uid(user_auth), ["3005"]) == 0


async def test_requeued_message_books_a_transaction_once_the_account_exists(client, maker, user_auth):
    tid = await add_task(maker, uid(user_auth), body=ICICI_ON, sender="ICICIB")
    await run_once(maker, "w1", MockProvider())
    assert (await reload_task(maker, tid)).parsed_result["unlinked_reason"] == "no_account_match"
    await add_card(client, user_auth)  # the Review item is matched again at once, from its stored fields
    task = await reload_task(maker, tid)
    assert task.status == "completed" and task.linked_transaction_id is not None
    (tx,) = await all_txns(maker)
    assert tx.total_amount == Decimal("25219.00")


# ------------------------------------------------------------------ review round 1


@pytest.mark.parametrize(
    "body",
    [
        "Rs 500 cashback credited on your next purchase",
        "flat Rs 200 off on payment of Rs 999",
        "You have received Rs 50 Paytm cashback",
    ],
)
async def test_promos_with_money_words_are_still_dismissed_without_a_card_reference(maker, user_auth, acct, body):
    tid = await add_task(maker, uid(user_auth), body=body)
    await run_once(maker, "w1", MockProvider(verdict(last_four_digits=None, amount="500")))
    task = await reload_task(maker, tid)
    assert task.parsed_result["dismissed"] is True and task.parsed_result["dismissed_by"] == "auto"
    assert await all_txns(maker) == []


async def test_recheck_skips_tasks_with_chained_work(client, maker, user_auth):
    plain = await make_unmatched(maker, user_auth)
    async with maker() as s:
        for extra in ({"receipt_task_ids": [str(uuid.uuid4())]}, {"investment_document": True}, {"holdings_statement": True}):
            t = AITask(user_id=uid(user_auth), type="email", status="completed", raw_input="{}",
                       parsed_result={"unlinked_reason": "no_account_match", "last_four": "3005", **extra})
            s.add(t)
        await s.commit()
    async with maker() as s:  # the account does not exist yet: nothing matches, nothing changes
        assert await processing.recheck_review(s, uid(user_auth), ["3005"]) == 0
    await add_card(client, user_auth)
    assert (await reload_task(maker, plain)).linked_transaction_id is not None


async def test_add_account_offer_disappears_once_the_account_exists(client, maker, user_auth):
    h = user_auth["headers"]
    async with maker() as s:  # mail-origin: input erased, so the recheck can never requeue it
        t = AITask(user_id=uid(user_auth), type="email", status="completed", raw_input=None,
                   parsed_result={"amount": "10.00", "unlinked_reason": "no_account_match", "last_four": "3005"})
        s.add(t)
        await s.commit()
        tid = t.id
    item = (await client.get(f"/ai/tasks/{tid}", headers=h)).json()
    assert item["actions"] == ["add_account"] and item["reason"].startswith("No account ends in 3005")
    await add_card(client, user_auth)
    item = (await client.get(f"/ai/tasks/{tid}", headers=h)).json()
    assert item["actions"] == []
    assert item["reason"] == "An account ending 3005 was added later. Process again, or create it in Review."


async def test_deleted_transaction_reads_as_deleted_and_cannot_be_reprocessed(client, maker, user_auth):
    async with maker() as s:
        t = AITask(user_id=uid(user_auth), type="sms", status="completed", raw_input="{}",
                   parsed_result={"amount": "10.00", "last_four": "1234", "source": "regex"})
        s.add(t)
        await s.commit()
        tid = t.id
    h = user_auth["headers"]
    item = (await client.get(f"/ai/tasks/{tid}", headers=h)).json()
    assert item["outcome"] == "none" and item["reason"] == "Its transaction was deleted"
    assert "to_review" in item["actions"] and "reprocess" not in item["actions"]
    assert (await client.post(f"/ai/tasks/{tid}/reprocess", headers=h)).status_code == 409


async def test_to_review_names_the_missing_account(client, maker, user_auth):
    h = user_auth["headers"]
    tid = await make_unmatched(maker, user_auth, dismissed="auto")
    resp = await client.post(f"/ai/tasks/{tid}/to-review", headers=h)
    assert resp.status_code == 200
    parsed = (await reload_task(maker, tid)).parsed_result
    assert parsed["unlinked_reason"] == "no_account_match"
    assert resp.json()["actions"].count("add_account") == 1
    pending = (await client.get("/review/pending", headers=h)).json()
    assert "account" in pending[0]["reason_text"].lower()


async def test_otp_rows_hide_confidence_and_overrides(client, maker, user_auth, acct):
    tid = await add_task(maker, uid(user_auth), body="OTP: 482913 for FLIPKART, Card ending 1234")
    await run_once(maker, "w1", MockProvider())
    h = user_auth["headers"]
    item = (await client.get(f"/ai/tasks/{tid}", headers=h)).json()
    assert "confidence" not in item["details"]
    assert item["actions"] == []
    assert (await client.post(f"/ai/tasks/{tid}/to-review", headers=h)).status_code == 409
    assert (await client.post(f"/ai/tasks/{tid}/reprocess", headers=h)).status_code == 409
