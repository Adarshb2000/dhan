"""Phase 22.15 - an upcoming-debit notice (mail or SMS body) is not a spend. Made-up bank wording only."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.ai import debit_notice, debit_notice_job
from app.ai.llm.mock_provider import MockProvider
from app.models import AITask, Transaction
from app.review.service import INFO_ONLY_REASONS
from tests.test_phase_18_1 import _secrets_key, card, drain, mail, maker, sms, task_of, txs, uid  # noqa: F401

D = Decimal

# The fixture templates. Fictional ids and names; the wording follows the common Indian bank shapes.
HDFC = (
    "There is an upcoming E-mandate (Auto payment) of INR 299.00 for Youtube. Amount will be debited from your "
    "HDFC Bank Debit Card ending 4321 on 14/12/2026. SI Hub ID: SI0000000000000."
)
ICICI = "Dear Customer, pre-debit notification: INR 1,200.00 will be debited from your ICICI Bank A/c XX4321 on 05-Jan-27 towards Netflix mandate."
SBI = "Dear Customer, your SBI A/c X4321 is due to be debited for Rs. 5,000.00 on 10/01/27 for SIP (standing instruction). Maintain balance."
AXIS = "Axis Bank: Pre-Debit Notification. Rs 799.00 is scheduled to be debited from your A/c no. XX4321 on 15-12-2026 towards NACH mandate."
NACH = "Reminder: Your NACH mandate for Rs 2,300.00 will be debited from A/c XX4321 on 03-01-2027. Please maintain sufficient balance."
CARD_AUTO = "Your auto-debit of Rs 1,000.00 for Utility on your Zenith Bank Credit Card ending 4321 will be processed on 20-Dec-2026."
NOTICES = [HDFC, ICICI, SBI, AXIS, NACH, CARD_AUTO]

REAL = [
    "INR 299.00 has been debited from your HDFC Bank Debit Card ending 4321 on 14/12/2026 towards Youtube E-mandate.",
    "Rs 450.00 spent on your Zenith Bank Credit Card ending 4321 at Corner Shop on 05-12-26.",
    "Rs 120.00 debited from A/c XX4321 on 05-12-26 via UPI to shop@bank. UPI Ref 123456789012.",
    "Your NACH debit of Rs 2,300.00 from A/c XX4321 was successful on 03-01-2027.",
    "INR 299.00 was debited from your account XX4321 for the Youtube mandate.",
    "Txn of Rs 799.00 on card ending 4321 at Netflix. Pre-debit notification was sent earlier.",
    "Rs 299.00 debited from A/c XX4321 today for E-mandate. Your next mandate will be debited on 14/01/2027.",
    "Rs 5,000.00 credited to A/c XX4321 on 05-12-26.",
    "",
]
# A real debit that also names the next one, or a footer about upcoming mandates: hiding these would hide a spend.
PAST_AND_FUTURE = [
    "Mandate debit of Rs 299 processed. Next installment will be debited on 14/01/2027",
    "NACH debit of Rs.5,000.00 done on 13-12-2026 towards LIC. Next will be debited on 13-01-2027",
    "Your autopay of Rs 299 for Netflix has been processed. Your upcoming autopay is on 13-01-2027",
    "Debit INR 500.00 A/c no. XX4321 13-12-26 10:00:00 SI/Netflix. Next scheduled for debit on 13-01-27",
    "Thank you for using your Bank Card XX4321 for Rs. 299.00 at Netflix on 2026-12-13. View upcoming auto-pay in app",
    "Amt Sent Rs.299 from A/c 4321. Manage your upcoming mandates in the app",
    "Rs 1,000.00 transferred from A/c 4321 on 13-12-26 by standing instruction. Next amount will be debited on 13-01-27",
    "Your A/C XXXXX4321 has a debit by NACH of Rs 5,000.00 on 13Dec26. Next upcoming NACH on 13Jan27",
    "Purchase of INR 299 on Card x4321 at Netflix on 13-12-26. Upcoming autopay reminders will be sent",
    "Your SIP of Rs 5,000 has been processed. Next instalment will be debited on 13-01-2027",
    "Thanks for subscribing! Order total Rs 149. Rs 149 will be charged to your card every month",
    "Your E-mandate (Auto payment) of INR 299.00 for Youtube is executed on Debit Card ending 4321. Next will be debited on 14/01/2027",
    "Your HDFC Bank Card 4321 was charged INR 299 for Youtube. Next upcoming e-mandate on 14/01/2027",
]
HDFC_FULL = (
    "Dear Customer, " + HDFC + " To manage your E-mandates, please visit the SI Hub. Note: Recurring payments will "
    "continue even if Online Transactions are turned off on your card. Warm Regards"
)
SUBJECT = "Upcoming E-mandate on your HDFC Bank Debit Card"


def read(amount="299.00", type_="debit", merchant="Youtube"):
    return {"amount": amount, "type": type_, "last_four_digits": "4321", "merchant": merchant, "date": "2026-12-14", "currency": "INR"}


async def run(maker, user_auth, body, subject=SUBJECT, llm=None):
    tid = await mail(maker, user_auth, body, subject=subject)
    await drain(maker, llm or MockProvider({"": read()}))
    return tid


async def second_user(client):
    resp = await client.post(
        "/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"}
    )
    assert resp.status_code == 201, resp.text
    return uuid.UUID(resp.json()["user"]["id"]), {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def item_of(client, user_auth, tid):
    items = (await client.get("/ai/tasks", headers=user_auth["headers"])).json()
    return next(i for i in (items["items"] if isinstance(items, dict) else items) if i["id"] == str(tid))


# ------------------------------------------------------------------ the rule


@pytest.mark.parametrize("text", NOTICES)
def test_bank_templates_match(text):
    assert debit_notice.is_upcoming_debit_notice(text)


@pytest.mark.parametrize("text", REAL)
def test_real_debits_credits_and_empty_do_not_match(text):
    assert not debit_notice.is_upcoming_debit_notice(text)


@pytest.mark.parametrize("text", PAST_AND_FUTURE)
def test_a_past_debit_naming_the_next_one_is_a_spend(text):
    assert not debit_notice.is_upcoming_debit_notice(text)


def test_the_full_hdfc_footer_does_not_veto_it():
    assert debit_notice.is_upcoming_debit_notice(HDFC_FULL)


def test_the_reason_is_information_only():
    assert debit_notice.REASON in INFO_ONLY_REASONS


# ------------------------------------------------------------------ mail and SMS bodies


async def test_notice_mail_is_set_aside_with_the_info_reason(client, maker, user_auth, card):
    tid = await run(maker, user_auth, HDFC)
    task = await task_of(maker, tid)
    assert task.status == "completed" and task.linked_transaction_id is None
    assert task.parsed_result["unlinked_reason"] == "upcoming_debit_notice" and task.parsed_result["amount"] == "299.00"
    assert await txs(maker) == []
    assert (await client.get("/review/pending", headers=user_auth["headers"])).json() == []
    item = await item_of(client, user_auth, tid)
    assert item["outcome"] == "info" and item["reason"] == "Reminder of a future debit, not a spend"
    assert "not_statement" in item["actions"]


async def test_notice_sms_is_set_aside_too(client, maker, user_auth, card):
    tid = await sms(maker, user_auth, body=HDFC, sender="HDFCBK")
    await drain(maker, MockProvider({"": read()}))
    task = await task_of(maker, tid)
    assert task.parsed_result["unlinked_reason"] == "upcoming_debit_notice" and await txs(maker) == []


async def test_real_debit_still_books(client, maker, user_auth, card):
    tid = await run(maker, user_auth, REAL[0], "Debit alert")
    assert (await task_of(maker, tid)).linked_transaction_id is not None
    assert len(await txs(maker)) == 1


async def test_a_credit_read_is_never_a_notice(client, maker, user_auth, card):
    tid = await run(maker, user_auth, HDFC, llm=MockProvider({"": read("100.00", "credit", "Refund")}))
    assert (await task_of(maker, tid)).linked_transaction_id is not None


async def test_notice_then_real_debit_is_one_transaction_not_a_pair(client, maker, user_auth, card):
    await run(maker, user_auth, HDFC)
    real = await run(maker, user_auth, REAL[0], "Debit alert")
    (tx,) = await txs(maker)
    assert (await task_of(maker, real)).linked_transaction_id == tx.id
    assert (await task_of(maker, real)).parsed_result.get("duplicate_of") is None


async def test_override_books_it_and_is_owner_only(client, maker, user_auth, card):
    tid = await run(maker, user_auth, HDFC)
    _, headers = await second_user(client)
    assert (await client.post(f"/ai/tasks/{tid}/not-statement", headers=headers)).status_code == 404
    r = await client.post(f"/ai/tasks/{tid}/not-statement", headers=user_auth["headers"])
    assert r.status_code == 200, r.text
    task = await task_of(maker, tid)
    assert task.linked_transaction_id is not None and "unlinked_reason" not in task.parsed_result
    (tx,) = await txs(maker)
    assert tx.total_amount == D("299.00") and tx.ai_task_id == tid
    assert (await client.post(f"/ai/tasks/{tid}/not-statement", headers=user_auth["headers"])).status_code == 409


# ------------------------------------------------------------------ the sweep


async def waiting(maker, user_id, description, *, status="pending_review", source="email", merchant="Youtube", body=None, account=None):
    async with maker() as s:
        task = AITask(
            user_id=user_id, type=source, status="completed",
            raw_input=json.dumps({"sender": "HDFCBK", "body": body}) if body is not None else None,
            parsed_result={"merchant": merchant, "amount": "299.00", "type": "debit", "last_four": "4321"},
        )
        s.add(task)
        await s.flush()
        tx = Transaction(
            user_id=user_id, date=datetime(2026, 12, 14, tzinfo=timezone.utc), description=description, total_amount=D("299.00"),
            currency="INR", type="expense", source_account_id=uuid.UUID(account["id"]) if account else None, status=status,
            ai_source=source, ai_task_id=task.id, time_precision="day",
        )
        s.add(tx)
        await s.flush()
        task.linked_transaction_id = tx.id
        await s.commit()
        return task.id, tx.id


async def state(maker, task_id, tx_id):
    async with maker() as s:
        tx = (await s.execute(select(Transaction).where(Transaction.id == tx_id))).scalar_one()
        task = (await s.execute(select(AITask).where(AITask.id == task_id))).scalar_one()
        return tx.status, task.parsed_result.get("unlinked_reason")


async def test_sweep_discards_pending_notices_once_and_spares_the_rest(client, maker, user_auth, card, caplog):
    me = uid(user_auth)
    other_id, _ = await second_user(client)
    by_subject = await waiting(maker, me, SUBJECT, account=card)  # a mail whose subject was the stored description
    by_sms = await waiting(maker, me, "Youtube", source="sms", body=HDFC, account=card)  # an SMS keeps its body
    approved = await waiting(maker, me, SUBJECT, status="confirmed", account=card)
    approved_sms = await waiting(maker, me, "Youtube", status="confirmed", source="sms", body=HDFC, account=card)
    real_sms = await waiting(maker, me, "Youtube", source="sms", body=REAL[0], account=card)
    plain = await waiting(maker, me, "Corner Shop", merchant="Corner Shop", account=card)
    theirs = await waiting(maker, other_id, SUBJECT)

    with caplog.at_level("INFO", logger="ai-worker.debit-notice"):
        assert await debit_notice_job.run_if_due(maker) is True
    assert "upcoming debit notices: 3 discarded" in caplog.text
    assert await state(maker, *by_subject) == ("discarded", "upcoming_debit_notice")
    assert await state(maker, *by_sms) == ("discarded", "upcoming_debit_notice")
    assert await state(maker, *theirs) == ("discarded", "upcoming_debit_notice")  # each owner is swept on its own rows
    assert await state(maker, *approved) == ("confirmed", None)
    assert await state(maker, *approved_sms) == ("confirmed", None)
    assert await state(maker, *real_sms) == ("pending_review", None)
    assert await state(maker, *plain) == ("pending_review", None)

    assert await debit_notice_job.run_if_due(maker) is False  # once per IST day
    later = datetime.now(timezone.utc) + timedelta(days=2)
    assert await debit_notice_job.run_if_due(maker, now=later) is False  # everyone was done: finished for good
    for user_id in (me, other_id):
        async with maker() as s:
            assert await debit_notice_job.sweep_user(s, user_id) == (0, True)  # idempotent


async def test_a_notice_the_owner_booked_is_never_swept(client, maker, user_auth, card):
    tid = await run(maker, user_auth, HDFC)
    assert (await client.post(f"/ai/tasks/{tid}/not-statement", headers=user_auth["headers"])).status_code == 200
    task = await task_of(maker, tid)
    async with maker() as s:  # the booked description now reads like a notice (e.g. the mail subject)
        tx = (await s.execute(select(Transaction).where(Transaction.id == task.linked_transaction_id))).scalar_one()
        tx.description = SUBJECT
        await s.commit()
    async with maker() as s:
        assert await debit_notice_job.sweep_user(s, uid(user_auth)) == (0, True)
    assert await state(maker, tid, task.linked_transaction_id) == ("pending_review", None)


async def test_swept_item_shows_as_information_with_the_removed_line(client, maker, user_auth, card):
    task_id, _ = await waiting(maker, uid(user_auth), SUBJECT, account=card)
    assert await debit_notice_job.run_if_due(maker) is True
    item = await item_of(client, user_auth, task_id)
    assert item["outcome"] == "info"
    assert item["reason"] == "Reminder of a future debit, not a spend. Removed from Review; add it by hand if it was a spend."
    assert "not_statement" not in item["actions"]


async def test_sweep_resumes_after_a_timeout_and_skips_later_rows(client, maker, user_auth, card, monkeypatch):
    me = uid(user_auth)
    first = await waiting(maker, me, SUBJECT, account=card)
    monkeypatch.setattr(debit_notice_job, "MAX_USERS", 0)  # a run that reaches no owner
    assert await debit_notice_job.run_if_due(maker) is True
    assert await state(maker, *first) == ("pending_review", None)
    monkeypatch.setattr(debit_notice_job, "MAX_USERS", 100)
    assert await debit_notice_job.run_if_due(maker) is False  # same IST day
    later = datetime.now(timezone.utc) + timedelta(days=1)
    assert await debit_notice_job.run_if_due(maker, now=later) is True
    assert await state(maker, *first) == ("discarded", "upcoming_debit_notice")
    newer = await waiting(maker, me, SUBJECT, account=card)  # created after the cutoff: caught as it is read
    assert await debit_notice_job.run_if_due(maker, now=later + timedelta(days=1)) is False
    assert await state(maker, *newer) == ("pending_review", None)


async def test_inbox_chip_of_a_set_aside_notice(client, maker, user_auth, card):
    from app.mail.service import summary_of

    tid = await run(maker, user_auth, HDFC)
    assert summary_of("message", "processed", await task_of(maker, tid)) == "An upcoming debit notice"
