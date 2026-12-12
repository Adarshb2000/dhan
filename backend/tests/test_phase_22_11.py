"""Phase 22.11 - a card statement notice (mail or SMS body) is not a purchase. Made-up bank wording only."""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.ai import card_notice_job, card_statement
from app.ai.llm.mock_provider import MockProvider
from app.models import AITask, Transaction
from app.review.service import INFO_ONLY_REASONS
from tests.test_phase_18_1 import _secrets_key, card, drain, mail, maker, sms, task_of, txs, uid  # noqa: F401

D = Decimal


def notice(bank="Zenith", period="October 13, 2026 to November 12, 2026", total="22,985.29", minimum="1,150.00"):
    return (
        f"Dear Customer, your {bank} Bank Credit Card ending 4321 statement is ready.\n"
        f"Statement for the period {period}.\nTotal Amount Due: Rs {total}\nMinimum Amount Due: Rs {minimum}\n"
        "Please pay by the due date."
    )


SUBJECT = "Zenith Bank Credit Card Statement for the period October 13, 2026 to November 12, 2026"
SPEND = "Rs 450.00 spent on your Zenith Bank Credit Card ending 4321 at Corner Shop on 05-12-26."
PAID = "Payment of Rs 22,985.29 received towards your Zenith Bank Credit Card ending 4321. Thank you."


def read(amount="22985.29", type_="debit", merchant="Zenith"):
    return {"amount": amount, "type": type_, "last_four_digits": "4321", "merchant": merchant, "date": "2026-11-12", "currency": "INR"}


async def pending_ids(client, user_auth):
    return (await client.get("/review/pending", headers=user_auth["headers"])).json()


async def run(maker, user_auth, body, subject, llm=None):
    tid = await mail(maker, user_auth, body, subject=subject)
    await drain(maker, llm or MockProvider({"": read()}))
    return tid


async def second_user(client):
    resp = await client.post(
        "/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"}
    )
    assert resp.status_code == 201, resp.text
    return uuid.UUID(resp.json()["user"]["id"]), {"Authorization": f"Bearer {resp.json()['access_token']}"}


# ------------------------------------------------------------------ the rule


@pytest.mark.parametrize(
    "bank,period", [("Zenith", "October 13, 2026 to November 12, 2026"), ("Orchid", "01-Oct-2026 to 31-Oct-2026"), ("Maple", "Sep 2026")]
)
def test_statement_notice_wordings_match(bank, period):
    assert card_statement.is_card_notice(notice(bank, period))
    assert card_statement.is_card_notice(f"{bank} Credit Card Statement for the period {period}\nTotal Amount Due Rs 100, Minimum Amount Due Rs 10")


def test_spend_alert_and_payment_received_do_not_match():
    assert not card_statement.is_card_notice(SPEND)
    assert not card_statement.is_card_notice(PAID)
    assert not card_statement.is_card_notice("")


FALSE_POSITIVES = [
    "INR 2,500 spent on ICICI Bank Credit Card XX1234 at Corner Shop. Your statement date is 15th. Total amount due will reflect it.",
    "INR 2,500 spent on ICICI Bank Credit Card XX1234. Statement date 15th. Total amount due Rs 9,000, minimum amount due Rs 450.",
    "Payment of Rs 10,000 received on your Credit Card XX1234. Statement date 12 Nov. Total amount due now Rs 0.",
    "Mobile XXXXXX1234 statement period 1 Oct to 31 Oct. Total amount due Rs 900. Minimum amount due Rs 900.",
    "Electricity account XXXX1234. Statement date 12 Nov. Total amount due Rs 900. Minimum amount due Rs 900.",
    "Your loan account XXXX5678 statement for the period Oct to Nov. Total amount due Rs 5,000. Minimum amount due Rs 5,000.",
    "Your electricity bill for the period Oct 1 to Oct 31: total amount due Rs 900",
]
TRUE_SMS = [
    "Statement for HDFC Bank Credit Card XX1234: Total due Rs 22,985.29, Min due Rs 1,150.00. Pay by 05-Dec.",
    "SBI Card statement for Nov: Total Amt Due Rs 22,985.29, Min Amt Due Rs 1,150.00.",
]


@pytest.mark.parametrize("text", FALSE_POSITIVES)
def test_alerts_and_other_bills_are_not_notices(text):
    assert not card_statement.is_card_notice(text)


@pytest.mark.parametrize("text", TRUE_SMS)
def test_notice_sms_shapes_match(text):
    assert card_statement.is_card_notice(text)


def test_total_and_minimum_due_are_both_required():
    assert not card_statement.is_card_notice("Zenith Credit Card Statement for the period Oct. Total Amount Due Rs 100")
    assert not card_statement.is_card_notice("Zenith Credit Card Statement for the period Oct. Minimum Amount Due Rs 100")


def test_statement_pdf_text_keeps_the_22_7_rule():
    text = "Zenith Credit Card Statement\nStatement Date: 12-11-2026\nMinimum Amount Due 1,150.00\nCard number xxxx 4321"
    assert card_statement.is_card_statement(text)
    assert not card_statement.is_card_statement("Your phone bill. Billing period Oct. Amount due 500.")


def test_the_notice_reason_is_information_only():
    assert "card_statement_notice" in INFO_ONLY_REASONS


# ------------------------------------------------------------------ mail and SMS bodies


async def test_notice_mail_is_set_aside_with_the_info_reason(client, maker, user_auth, card):
    tid = await run(maker, user_auth, notice(), SUBJECT)
    task = await task_of(maker, tid)
    assert task.status == "completed" and task.linked_transaction_id is None
    assert task.parsed_result["unlinked_reason"] == "card_statement_notice" and task.parsed_result["amount"] == "22985.29"
    assert await txs(maker) == []
    assert await pending_ids(client, user_auth) == []
    items = (await client.get("/ai/tasks", headers=user_auth["headers"])).json()
    item = next(i for i in (items["items"] if isinstance(items, dict) else items) if i["id"] == str(tid))
    assert item["reason"] == "A card statement notice, not a purchase. Import the statement under Statements."
    assert "not_statement" in item["actions"]


async def test_notice_sms_is_set_aside_too(client, maker, user_auth, card):
    tid = await sms(maker, user_auth, body=notice(), sender="ZENBNK")
    await drain(maker, MockProvider({"": read()}))
    task = await task_of(maker, tid)
    assert task.parsed_result["unlinked_reason"] == "card_statement_notice" and await txs(maker) == []


async def test_spend_alert_and_payment_confirmation_still_book(client, maker, user_auth, card):
    spend = await run(maker, user_auth, SPEND, "Card alert", MockProvider({"": read("450.00", merchant="Corner Shop")}))
    paid = await run(maker, user_auth, PAID, "Payment received", MockProvider({"": read("22985.29", "credit", merchant="Payment")}))
    for tid in (spend, paid):
        assert (await task_of(maker, tid)).linked_transaction_id is not None
    assert len(await txs(maker)) == 2


async def test_not_a_statement_override_books_it_through_the_normal_path(client, maker, user_auth, card):
    tid = await run(maker, user_auth, notice(), SUBJECT)
    r = await client.post(f"/ai/tasks/{tid}/not-statement", headers=user_auth["headers"])
    assert r.status_code == 200, r.text
    task = await task_of(maker, tid)
    assert task.linked_transaction_id is not None and "unlinked_reason" not in task.parsed_result
    (tx,) = await txs(maker)
    assert tx.total_amount == D("22985.29") and tx.ai_task_id == tid
    assert (await client.post(f"/ai/tasks/{tid}/not-statement", headers=user_auth["headers"])).status_code == 409


async def test_override_is_owner_only(client, maker, user_auth, card):
    tid = await run(maker, user_auth, notice(), SUBJECT)
    _, headers = await second_user(client)
    assert (await client.post(f"/ai/tasks/{tid}/not-statement", headers=headers)).status_code == 404
    assert (await task_of(maker, tid)).parsed_result["unlinked_reason"] == "card_statement_notice"


# ------------------------------------------------------------------ the sweep


async def waiting(maker, user_id, description, *, status="pending_review", source="email", merchant="Zenith", account=None):
    async with maker() as s:
        task = AITask(
            user_id=user_id, type=source, status="completed",
            parsed_result={"merchant": merchant, "amount": "22985.29", "type": "debit", "last_four": "4321"},
        )
        s.add(task)
        await s.flush()
        tx = Transaction(
            user_id=user_id, date=datetime(2026, 11, 12, tzinfo=timezone.utc), description=description, total_amount=D("22985.29"),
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


async def test_sweep_discards_waiting_notice_is_idempotent_and_spares_the_rest(client, maker, user_auth, card):
    me = uid(user_auth)
    other_id, _ = await second_user(client)
    notice_ids = await waiting(maker, me, SUBJECT, account=card)
    approved = await waiting(maker, me, SUBJECT, status="confirmed", account=card)
    spend = await waiting(maker, me, "Corner Shop", merchant="Corner Shop", account=card)
    plain_statement = await waiting(maker, me, "Statement of your electricity bill", account=card)
    by_sms = await waiting(maker, me, SUBJECT, source="sms", account=card)
    theirs = await waiting(maker, other_id, SUBJECT)

    assert await card_notice_job.run_if_due(maker) is True
    assert await state(maker, *notice_ids) == ("discarded", "card_statement_notice")
    assert await state(maker, *by_sms) == ("discarded", "card_statement_notice")
    assert await state(maker, *approved) == ("confirmed", None)
    assert await state(maker, *spend) == ("pending_review", None)
    assert await state(maker, *plain_statement) == ("pending_review", None)
    assert await state(maker, *theirs) == ("discarded", "card_statement_notice")  # each owner is swept on its own rows

    assert await card_notice_job.run_if_due(maker) is False  # once per IST day
    later = datetime.now(timezone.utc) + timedelta(days=2)
    assert await card_notice_job.run_if_due(maker, now=later) is False  # everyone was done: finished for good
    for user_id in (me, other_id):
        async with maker() as s:
            assert await card_notice_job.sweep_user(s, user_id) == (0, True)  # idempotent: nothing left to do


async def test_sweep_for_one_owner_leaves_another_alone(client, maker, user_auth, card):
    other_id, _ = await second_user(client)
    theirs = await waiting(maker, other_id, SUBJECT)
    mine = await waiting(maker, uid(user_auth), SUBJECT, account=card)
    async with maker() as s:
        assert await card_notice_job.sweep_user(s, uid(user_auth)) == (1, True)
    assert await state(maker, *theirs) == ("pending_review", None)
    assert await state(maker, *mine) == ("discarded", "card_statement_notice")


async def test_a_notice_the_owner_booked_is_never_swept(client, maker, user_auth, card):
    tid = await run(maker, user_auth, notice(), SUBJECT)
    assert (await client.post(f"/ai/tasks/{tid}/not-statement", headers=user_auth["headers"])).status_code == 200
    task = await task_of(maker, tid)
    async with maker() as s:  # a booked description that reads like a notice (e.g. the mail subject)
        tx = (await s.execute(select(Transaction).where(Transaction.id == task.linked_transaction_id))).scalar_one()
        tx.description = SUBJECT
        await s.commit()
    async with maker() as s:
        assert await card_notice_job.sweep_user(s, uid(user_auth)) == (0, True)
    assert await state(maker, tid, task.linked_transaction_id) == ("pending_review", None)


async def test_swept_item_shows_as_information_with_the_removed_line(client, maker, user_auth, card):
    task_id, tx_id = await waiting(maker, uid(user_auth), SUBJECT, account=card)
    assert await card_notice_job.run_if_due(maker) is True
    items = (await client.get("/ai/tasks", headers=user_auth["headers"])).json()
    item = next(i for i in (items["items"] if isinstance(items, dict) else items) if i["id"] == str(task_id))
    assert item["outcome"] == "info"
    assert item["reason"].endswith("Removed from Review; add it by hand if it was a purchase.")
    assert "not_statement" not in item["actions"]


async def test_set_aside_notice_has_info_outcome_not_review(client, maker, user_auth, card):
    tid = await run(maker, user_auth, notice(), SUBJECT)
    items = (await client.get("/ai/tasks", headers=user_auth["headers"])).json()
    item = next(i for i in (items["items"] if isinstance(items, dict) else items) if i["id"] == str(tid))
    assert item["outcome"] == "info" and not item["reason"].startswith("In Review")


async def test_a_credit_read_is_never_a_notice(client, maker, user_auth, card):
    tid = await run(maker, user_auth, notice(), SUBJECT, MockProvider({"": read("100.00", "credit", merchant="Refund")}))
    assert (await task_of(maker, tid)).linked_transaction_id is not None


async def test_sweep_is_once_only_and_resumes_after_a_cap_or_timeout(client, maker, user_auth, card, monkeypatch):
    me = uid(user_auth)
    first = await waiting(maker, me, SUBJECT, account=card)
    monkeypatch.setattr(card_notice_job, "MAX_USERS", 0)  # a run that gets to no owner (as a timeout would)
    assert await card_notice_job.run_if_due(maker) is True
    assert await state(maker, *first) == ("pending_review", None)
    monkeypatch.setattr(card_notice_job, "MAX_USERS", 100)
    assert await card_notice_job.run_if_due(maker) is False  # same IST day
    later = datetime.now(timezone.utc) + timedelta(days=1)
    assert await card_notice_job.run_if_due(maker, now=later) is True  # retried: the first run did not reach everyone
    assert await state(maker, *first) == ("discarded", "card_statement_notice")
    newer = await waiting(maker, me, SUBJECT, account=card)  # created after the cutoff: caught as it is read, never swept
    assert await card_notice_job.run_if_due(maker, now=later + timedelta(days=1)) is False
    assert await state(maker, *newer) == ("pending_review", None)


async def test_inbox_chip_of_a_swept_notice_does_not_say_transaction_created(client, maker, user_auth, card):
    from app.mail.service import summary_of

    task_id, _ = await waiting(maker, uid(user_auth), SUBJECT, account=card)
    assert await card_notice_job.run_if_due(maker) is True
    task = await task_of(maker, task_id)
    assert task.linked_transaction_id is not None
    assert summary_of("message", "processed", task) == "A card statement notice"


def test_axis_style_total_payment_due_is_a_notice():
    body = (
        "Your Axis Bank Credit Card XX4321 statement for the period 13 Oct 2026 to 12 Nov 2026 is ready. "
        "Total Payment Due: Rs 8,450.00. Min Payment Due: Rs 420.00. Payment due date: 2 Dec 2026."
    )
    assert card_statement.is_card_notice(body)
