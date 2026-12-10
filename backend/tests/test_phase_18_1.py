"""Phase 18.1 - time of day, evidence, exact duplicate rules, possible duplicates in Review, undo, concurrency."""

import asyncio
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai import duplicates as dup
from app.ai import processing, queue, service as ai_service
from app.ai import transaction_matcher as matcher
from app.ai.llm.mock_provider import MockProvider
from app.ai.parsing import body_time, extract_rrn
from app.ai.sms_parser import regex_parse
from app.ai.worker_main import run_once
from app.config import settings
from app.models import AITask, DuplicatePair, Transaction, TransactionEvidence
from tests import test_release_prep as release_prep
from tests.test_phase_16_2 import csv_with, make_account, upload_ok

IST_OFFSET = timedelta(hours=5, minutes=30)
UPI_DEBIT = "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA swiggy@icici (UPI Ref No 123456789012)"
UPI_REVERSAL = "Rs.250.00 credited to a/c **1234 on 05-12-25 by VPA swiggy@icici (UPI Ref No 123456789012)"
PLAIN_DEBIT = "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA swiggy@icici (UPI Ref No 1)"
RECEIVED = "2025-12-05T10:00:00+00:00"


def card_sms(time="10:30:00", last_four="4321", amount="500.00", merchant="AMAZON"):
    return f"Spent Rs.{amount} On HDFC Bank Card {last_four} At {merchant} On 2025-12-05:{time}"


@pytest.fixture(autouse=True)
def _secrets_key(monkeypatch):
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def acct(client, user_auth):
    return await make_account(client, user_auth["headers"], name="HDFC Savings", last_four_digits="1234", opening_balance="1000.00")


@pytest_asyncio.fixture
async def card(client, user_auth):
    return await make_account(client, user_auth["headers"], type="credit_card", name="HDFC Card", last_four_digits="4321")


def uid(user_auth) -> uuid.UUID:
    return uuid.UUID(user_auth["user"]["id"])


async def sms(maker, user_auth, body=PLAIN_DEBIT, received=RECEIVED, sender="HDFCBK") -> uuid.UUID:
    raw = {"sender": sender, "body": body, "received_at": received}
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type="sms", status="queued", raw_input=json.dumps(raw))
        s.add(task)
        await s.commit()
        return task.id


async def mail(maker, user_auth, body, subject="Alert", **extra) -> uuid.UUID:
    raw = {"from": "alerts@bank.example", "subject": subject, "body": body, "attachments": [], **extra}
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type="email", status="queued", raw_input=json.dumps(raw))
        s.add(task)
        await s.commit()
        return task.id


async def drain(maker, llm=None):
    llm = llm or MockProvider()
    while await run_once(maker, "w1", llm):
        pass
    return llm


async def task_of(maker, task_id) -> AITask:
    async with maker() as s:
        return (await s.execute(select(AITask).where(AITask.id == task_id))).scalar_one()


async def txs(maker) -> list[Transaction]:
    async with maker() as s:
        return list((await s.execute(select(Transaction).order_by(Transaction.created_at, Transaction.id))).scalars())


async def evidence(maker) -> list[TransactionEvidence]:
    async with maker() as s:
        return list((await s.execute(select(TransactionEvidence).order_by(TransactionEvidence.created_at, TransactionEvidence.id))).scalars())


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


# ------------------------------------------------------------------ parsing: time and reference


def test_time_is_read_only_where_the_text_puts_it_next_to_the_date():
    hdfc = regex_parse("Spent Rs.500.00 On HDFC Bank Card 4321 At AMAZON On 2025-12-05:10:30:00")
    assert (str(hdfc.time), hdfc.time_precision) == ("10:30:00", "second")
    axis = regex_parse("INR 1,234.00 debited from A/c no. XX1234 on 05-12-25 12:30:45 at AMAZON. Avl Bal INR 10,000.50 - Axis Bank")
    assert (str(axis.time), axis.time_precision) == ("12:30:45", "second")
    sbi = regex_parse("Dear UPI user A/C X1234 debited by 250.00 on date 05Dec25 trf to SWIGGY Refno 123456789")
    assert sbi.time is None and sbi.time_precision is None
    assert body_time("paid on 05-12-25 at 2:15 PM", date(2025, 12, 5)) == (datetime(2000, 1, 1, 14, 15).time(), "minute")
    assert body_time("paid on 05-12-25 at 25:61", date(2025, 12, 5)) is None  # not a clock time


def test_rrn_only_from_known_labels_and_only_twelve_digits():
    assert extract_rrn("debited (UPI Ref No 123456789012)") == "123456789012"
    assert extract_rrn("trf to SWIGGY Refno 123456789012") == "123456789012"
    assert extract_rrn("Info: UPI: 123456789012.") == "123456789012"
    assert extract_rrn("UPI/P2M/123456789012/SWIGGY") == "123456789012"
    assert extract_rrn("debited (UPI Ref No 1234)") is None
    assert extract_rrn("balance 123456789012 only") is None
    assert extract_rrn("Ref 1234567890123") is None  # thirteen digits: not a 12-digit reference


def test_mobile_number_in_a_payee_slot_is_not_a_reference():
    assert extract_rrn("UPI:919876543210@paytm") is None
    assert extract_rrn("UPI/P2A/919876543210/John") is None
    assert extract_rrn("UPI/P2M/919876543210/SWIGGY") == "919876543210"  # a merchant payment: the slot holds a reference
    assert extract_rrn("UPI Ref No 912345678901") == "912345678901"  # a real reference may start with 91
    assert extract_rrn("UPI:123456789012@paytm") is None  # the digits must end the token


def test_mail_normalisation_strips_forward_headers():
    original = dup.normalise_mail("Alert", "Rs 250 debited at Swiggy.")
    forwarded = dup.normalise_mail(
        "Fwd: Alert",
        "FYI see below\n\n---------- Forwarded message ---------\nFrom: Bank <a@b.com>\nDate: Mon, 8 Dec 2025 at 10:00\n"
        "Subject: Alert\nTo: me@x.com\n\nRs 250 debited   at Swiggy.\n",
    )
    assert original == forwarded
    assert dup.normalise_mail("Alert", "Rs 251 debited at Swiggy.") != original
    assert dup.mail_hash("Alert", "Rs 250 debited at Swiggy.") == dup.mail_hash("FWD: alert", "> Rs 250 debited at   swiggy.")


# ------------------------------------------------------------------ time of day and the IST day


async def test_sms_body_time_is_kept_in_ist_to_the_second(maker, user_auth, acct, card):
    task_id = await sms(maker, user_auth, card_sms())
    await drain(maker)
    (tx,) = await txs(maker)
    assert tx.date == utc(2025, 12, 5, 5, 0, 0)  # 10:30:00 IST
    assert (tx.time_precision, tx.time_source) == ("second", "sms_body")
    (ev,) = await evidence(maker)
    assert (ev.kind, ev.link, ev.task_id, ev.direction, ev.amount) == ("sms", "primary", task_id, "debit", Decimal("500.00"))
    assert ev.occurred_at == tx.date and ev.account_id == tx.source_account_id and ev.last_four == "4321"
    assert ev.content_hash and len(ev.content_hash) == 64 and ev.rrn is None


async def test_ist_midnight_purchase_lands_on_the_right_day(client, maker, user_auth, acct):
    # 00:20 IST on 9 December is 18:50 UTC on the 8th: the text says the 9th.
    await sms(maker, user_auth, UPI_DEBIT.replace("05-12-25", "09-12-25"), received="2025-12-08T18:50:00+00:00")
    await drain(maker)
    (tx,) = await txs(maker)
    assert tx.date == utc(2025, 12, 8, 18, 50)
    assert (tx.time_precision, tx.time_source) == ("minute", "sms_received")
    assert (tx.date + IST_OFFSET).date() == date(2025, 12, 9)
    assert matcher._utc_date(tx.date) == date(2025, 12, 9)
    receipt = matcher.ReceiptFacts(Decimal("250.00"), date(2025, 12, 9), datetime(2025, 12, 9, 0, 10, tzinfo=matcher.IST))
    here = matcher.MatchCandidate(tx.id, Decimal("250.00"), tx.date, False, tx.time_precision)
    assert matcher.decide(receipt, [here]).action == "auto_merge"  # the same Indian day, 10 minutes before the payment
    shown = (await client.get(f"/transactions/{tx.id}", headers=user_auth["headers"])).json()
    assert shown["time_precision"] == "minute" and shown["time_source"] == "sms_received"


async def test_a_date_without_a_time_on_another_day_is_noon_ist(maker, user_auth, acct):
    await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-07T10:00:00+00:00")  # the text says the 5th
    await drain(maker)
    (tx,) = await txs(maker)
    assert tx.date == utc(2025, 12, 5, 6, 30)  # noon IST: the same calendar day in UTC and in IST
    assert (tx.time_precision, tx.time_source) == ("day", "sms_body")


async def test_mail_without_a_body_time_uses_its_date_header_at_minute_precision(maker, user_auth, acct):
    await mail(maker, user_auth, "Rs 250 debited at Swiggy", sent_at="2025-12-05T08:31:40+00:00")
    await drain(maker)
    (tx,) = await txs(maker)
    assert tx.date == utc(2025, 12, 5, 8, 31)
    assert (tx.time_precision, tx.time_source) == ("minute", "mail_date")


async def test_statement_rows_are_day_precision_at_noon_ist(client, user_auth, acct, session):
    h = user_auth["headers"]
    body = await upload_ok(client, h, acct["id"], "s.csv", csv_with(["05/12/2025,UPI-SOME SHOP-GPAY,100.00,"]))
    assert (await client.post(f"/statements/imports/{body['id']}/apply", headers=h)).status_code == 200
    (tx,) = (await session.execute(select(Transaction))).scalars().all()
    assert tx.date == utc(2025, 12, 5, 6, 30) and (tx.time_precision, tx.time_source) == ("day", "statement")
    (ev,) = (await session.execute(select(TransactionEvidence))).scalars().all()
    assert ev.kind == "statement_row" and ev.link == "primary" and ev.statement_import_id == uuid.UUID(body["id"])


# ------------------------------------------------------------------ rule 1: identical SMS


async def test_forwarder_retry_identical_sms_books_once(client, maker, user_auth, acct):
    first = await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:00+00:00")
    second = await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:03+00:00")
    await drain(maker)
    (tx,) = await txs(maker)
    t2 = await task_of(maker, second)
    assert t2.status == "completed" and t2.linked_transaction_id == tx.id
    record = t2.parsed_result["duplicate_of"]
    assert record["transaction_id"] == str(tx.id) and record["rule"] == "identical_sms" and record["auto"] is True
    rows = await evidence(maker)
    assert [(r.task_id, r.link) for r in rows] == [(first, "primary"), (second, "duplicate")]
    items = {i["id"]: i for i in (await client.get("/ai/tasks", headers=user_auth["headers"])).json()}
    item = items[str(second)]
    assert item["outcome"] == "duplicate" and item["transaction_id"] == str(tx.id)
    assert item["reason"].startswith("Same as ") and "same message" in item["reason"]
    assert "undo_duplicate" in item["actions"] and "reprocess" not in item["actions"]
    assert items[str(first)]["outcome"] == "transaction"


async def test_identical_sms_three_minutes_apart_is_only_a_possible_duplicate(client, maker, user_auth, acct):
    await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:00+00:00")
    second = await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:03:00+00:00")
    await drain(maker)
    first_tx, twin = await txs(maker)
    assert first_tx.status == "confirmed" and twin.status == "pending_review"  # never merged on its own
    t2 = await task_of(maker, second)
    assert "duplicate_of" not in t2.parsed_result and t2.parsed_result["possible_duplicate_of"] == str(first_tx.id)
    pending = (await client.get("/review/pending", headers=user_auth["headers"])).json()
    (card_item,) = [i for i in pending if i["kind"] == "possible_duplicate"]
    assert card_item["id"] == str(twin.id) and not [i for i in pending if i["kind"] == "transaction"]
    assert card_item["duplicate"]["other"]["transaction_id"] == str(first_tx.id)
    assert (await client.get("/review/count", headers=user_auth["headers"])).json() == {"pending": 1}


async def test_a_duplicate_sms_does_not_run_the_receipt_link_twice(maker, user_auth, acct, monkeypatch):
    calls = []
    real = ai_service.reverse_link.link_receipts

    async def counting(session, tx):
        calls.append(tx.id)
        return await real(session, tx)

    monkeypatch.setattr(ai_service.reverse_link, "link_receipts", counting)
    await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:00+00:00")
    await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:03+00:00")
    await drain(maker)
    assert len(calls) == 1 and len(await txs(maker)) == 1


# ------------------------------------------------------------------ rule 3: UPI key


@pytest.mark.parametrize("sms_first", [True, False])
async def test_sms_and_mail_with_the_same_rrn_are_one_transaction_in_either_order(client, maker, user_auth, acct, sms_first):
    llm = MockProvider({"UPI Ref": {"amount": "250.00", "type": "debit", "last_four_digits": "1234", "merchant": "Swiggy", "date": "2025-12-05", "currency": "INR"}})

    async def add_sms():
        return await sms(maker, user_auth, UPI_DEBIT)

    async def add_mail():
        return await mail(maker, user_auth, "Rs 250.00 debited from a/c 1234. UPI Ref No 123456789012.")

    first = await (add_sms() if sms_first else add_mail())
    await drain(maker, llm)
    second = await (add_mail() if sms_first else add_sms())
    await drain(maker, llm)
    (tx,) = await txs(maker)
    t2 = await task_of(maker, second)
    assert t2.linked_transaction_id == tx.id and t2.parsed_result["duplicate_of"]["rule"] == "upi_ref"
    assert "same UPI ref 1234...012" in t2.parsed_result["duplicate_of"]["reason"]
    assert (await task_of(maker, first)).linked_transaction_id == tx.id
    rows = await evidence(maker)
    assert sorted(r.link for r in rows) == ["duplicate", "primary"] and {r.rrn for r in rows} == {"123456789012"}
    item = (await client.get(f"/ai/tasks/{second}", headers=user_auth["headers"])).json()
    assert item["outcome"] == "duplicate" and "same UPI ref" in item["reason"]


async def test_a_reversal_with_the_same_rrn_is_not_merged(maker, user_auth, acct):
    await sms(maker, user_auth, UPI_DEBIT)
    await sms(maker, user_auth, UPI_REVERSAL, received="2025-12-05T10:02:00+00:00")
    await drain(maker)
    debit, credit = await txs(maker)
    assert (debit.type, credit.type) == ("expense", "income")
    assert debit.status == "confirmed" and credit.status == "confirmed"  # not even flagged: another direction
    rows = await evidence(maker)
    assert [r.link for r in rows] == ["primary", "primary"]
    assert [r.rrn for r in rows] == ["123456789012", "123456789012"]  # the unique key includes the direction


async def test_same_rrn_other_amount_is_a_different_payment(maker, user_auth, acct):
    await sms(maker, user_auth, UPI_DEBIT)
    await sms(maker, user_auth, UPI_DEBIT.replace("250.00", "260.00"), received="2025-12-05T10:30:00+00:00")
    await drain(maker)
    assert len(await txs(maker)) == 2


# ------------------------------------------------------------------ rule 4: card key and twins


async def test_card_sms_and_mail_with_the_same_second_are_one_transaction(maker, user_auth, card):
    llm = MockProvider({"Card 4321": {"amount": "500.00", "type": "debit", "last_four_digits": "4321", "merchant": "AMAZON", "date": "2025-12-05", "currency": "INR"}})
    await sms(maker, user_auth, card_sms("10:30:00"))
    second = await mail(maker, user_auth, "Card 4321 spent Rs 500.00 at AMAZON on 2025-12-05 10:30:25")
    await drain(maker, llm)
    (tx,) = await txs(maker)
    t2 = await task_of(maker, second)
    assert t2.parsed_result["duplicate_of"]["rule"] == "card_time" and t2.linked_transaction_id == tx.id
    assert "same card, amount and time 10:30:25" in t2.parsed_result["duplicate_of"]["reason"]


async def test_card_twins_five_minutes_apart_go_to_review_not_auto(client, maker, user_auth, card):
    await sms(maker, user_auth, card_sms("10:30:00"))
    await sms(maker, user_auth, card_sms("10:35:00"), received="2025-12-05T05:06:00+00:00")
    await drain(maker)
    a, b = await txs(maker)
    assert (a.status, b.status) == ("confirmed", "pending_review")
    pending = (await client.get("/review/pending", headers=user_auth["headers"])).json()
    (item,) = [i for i in pending if i["kind"] == "possible_duplicate"]
    info = item["duplicate"]
    assert "5 minutes apart" in info["reason"] and "nothing in the texts tells them apart" in info["reason"]
    assert info["this"]["source"] == "sms" and info["this"]["time_precision"] == "second"
    assert info["this"]["last_four"] == "4321" and info["this"]["merchant"] == "AMAZON" and info["other"]["transaction_id"] == str(a.id)


async def test_twins_more_than_ten_minutes_apart_are_not_flagged(maker, user_auth, card):
    await sms(maker, user_auth, card_sms("10:30:00"))
    await sms(maker, user_auth, card_sms("10:45:00"), received="2025-12-05T05:16:00+00:00")
    await drain(maker)
    assert [t.status for t in await txs(maker)] == ["confirmed", "confirmed"]


async def test_add_on_card_twins_with_different_last_four_are_distinct(client, maker, user_auth, card):
    await make_account(client, user_auth["headers"], type="credit_card", name="Add-on", last_four_digits="8765")
    await sms(maker, user_auth, card_sms("10:30:00", last_four="4321"))
    await sms(maker, user_auth, card_sms("10:30:00", last_four="8765"), received="2025-12-05T05:01:00+00:00")
    await drain(maker)
    assert [t.status for t in await txs(maker)] == ["confirmed", "confirmed"]
    assert all(r.link == "primary" and r.possible_of is None for r in await evidence(maker))


async def test_two_different_references_say_the_payments_differ(maker, user_auth, acct):
    await sms(maker, user_auth, UPI_DEBIT)
    await sms(maker, user_auth, UPI_DEBIT.replace("123456789012", "123456789099"), received="2025-12-05T10:01:00+00:00")
    await drain(maker)
    assert [t.status for t in await txs(maker)] == ["confirmed", "confirmed"]  # no flag: a key decided


# ------------------------------------------------------------------ rule 2: mail


async def test_hand_forwarded_mail_twice_is_one_transaction_and_text_is_never_stored(client, maker, user_auth, acct):
    uid_ = uid(user_auth)
    original = await ai_service.build_email_task(uid_, "alerts@bank.example", "Alert", "Rs 250.00 debited at Swiggy on 2025-12-05 10:30:25.", [], encrypt=True)
    forwarded = await ai_service.build_email_task(
        uid_, "me@example.com", "Fwd: Alert",
        "see below\n\n---------- Forwarded message ---------\nFrom: Bank <alerts@bank.example>\nDate: Mon, 8 Dec 2025\n"
        "Subject: Alert\nTo: me@example.com\n\nRs 250.00 debited at Swiggy on 2025-12-05 10:30:25.\n", [], encrypt=True,
    )
    async with maker() as s:
        s.add(original)
        await s.commit()
    await drain(maker)
    async with maker() as s:
        s.add(forwarded)
        await s.commit()
    await drain(maker)
    (tx,) = await txs(maker)
    t2 = await task_of(maker, forwarded.id)
    assert t2.parsed_result["duplicate_of"]["rule"] == "identical_mail" and t2.linked_transaction_id == tx.id
    assert t2.raw_input is None  # erased on completion, as for every mail-origin task
    rows = await evidence(maker)
    assert all(r.content_hash and "swiggy" not in r.content_hash.lower() for r in rows)
    assert rows[0].content_hash == rows[1].content_hash
    item = (await client.get(f"/ai/tasks/{forwarded.id}", headers=user_auth["headers"])).json()
    assert item["outcome"] == "duplicate" and "forwarded or repeated copy" in item["reason"]


async def test_different_mail_text_is_not_a_copy(maker, user_auth, acct):
    await mail(maker, user_auth, "Rs 250.00 debited at Swiggy")
    await mail(maker, user_auth, "Rs 250.00 debited at Zomato")
    await drain(maker)
    assert len(await txs(maker)) == 2  # no rule decided; the 10-minute twin check needs minutes both sides


# ------------------------------------------------------------------ statement rows


async def test_statement_row_with_the_rrn_of_an_sms_transaction_is_a_duplicate(client, maker, user_auth, acct, session):
    h = user_auth["headers"]
    await sms(maker, user_auth, UPI_DEBIT)
    await drain(maker)
    (tx,) = await txs(maker)
    body = await upload_ok(client, h, acct["id"], "s.csv", csv_with(["05/12/2025,UPI-SWIGGY-123456789012-PAY,250.00,"]))
    assert body["counts"]["duplicate"] == 1 and body["duplicates"][0]["duplicate_of"] == str(tx.id)
    assert (await client.post(f"/statements/imports/{body['id']}/apply", headers=h)).status_code == 200
    rows = await evidence(maker)
    assert sorted((r.kind, r.link) for r in rows) == [("sms", "primary"), ("statement_row", "duplicate")]
    assert len(await txs(maker)) == 1


async def test_statement_row_matches_a_mail_transaction_whose_text_is_erased(client, maker, user_auth, acct):
    """The mail text is gone after processing; only the evidence reference ties the statement row to it."""
    h = user_auth["headers"]
    task = await ai_service.build_email_task(
        uid(user_auth), "alerts@bank.example", "Alert", "Rs 250.00 debited at Swiggy. UPI Ref No 123456789012", [], encrypt=True
    )
    async with maker() as s:
        s.add(task)
        await s.commit()
    await drain(maker)
    (tx,) = await txs(maker)
    body = await upload_ok(client, h, acct["id"], "s.csv", csv_with(["05/12/2025,UPI-NOBODY-123456789012,250.00,"]))
    assert body["duplicates"] and body["duplicates"][0]["duplicate_of"] == str(tx.id)


async def test_sms_after_a_statement_import_matches_by_rrn(client, maker, user_auth, acct):
    h = user_auth["headers"]
    body = await upload_ok(client, h, acct["id"], "s.csv", csv_with(["05/12/2025,UPI-SWIGGY-123456789012-PAY,250.00,"]))
    assert (await client.post(f"/statements/imports/{body['id']}/apply", headers=h)).status_code == 200
    (ev,) = await evidence(maker)
    assert ev.rrn == "123456789012" and ev.kind == "statement_row"
    second = await sms(maker, user_auth, UPI_DEBIT)
    await drain(maker)
    (tx,) = await txs(maker)
    assert (await task_of(maker, second)).linked_transaction_id == tx.id


# ------------------------------------------------------------------ Review: Same / Different / Not a purchase


async def twin_pair(maker, user_auth):
    await sms(maker, user_auth, card_sms("10:30:00"))
    second = await sms(maker, user_auth, card_sms("10:35:00"), received="2025-12-05T05:06:00+00:00")
    await drain(maker)
    a, b = await txs(maker)
    return a, b, second


async def test_same_removes_the_copy_and_moves_its_evidence(client, maker, user_auth, card):
    h = user_auth["headers"]
    a, b, second = await twin_pair(maker, user_auth)
    resp = await client.post(f"/review/duplicates/{b.id}/same", headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["transaction"]["id"] == str(a.id)
    (left,) = await txs(maker)
    assert left.id == a.id
    rows = await evidence(maker)
    assert sorted(r.link for r in rows) == ["duplicate", "primary"] and {r.transaction_id for r in rows} == {a.id}
    t2 = await task_of(maker, second)
    assert t2.linked_transaction_id == a.id and t2.parsed_result["duplicate_of"]["auto"] is False
    assert (await client.get("/review/count", headers=h)).json() == {"pending": 0}
    again = await client.post(f"/review/duplicates/{b.id}/same", headers=h)
    assert again.status_code == 404


async def test_different_is_remembered_and_confirms(client, maker, user_auth, card):
    h = user_auth["headers"]
    a, b, _ = await twin_pair(maker, user_auth)
    resp = await client.post(f"/review/duplicates/{b.id}/different", headers=h)
    assert resp.status_code == 200 and resp.json()["transaction"]["status"] == "confirmed"
    async with maker() as s:
        pairs = (await s.execute(select(DuplicatePair))).scalars().all()
        assert [(p.tx_low, p.tx_high) for p in pairs] == [tuple(sorted((a.id, b.id)))]
    assert all(r.possible_of is None for r in await evidence(maker))
    assert (await client.get("/review/count", headers=h)).json() == {"pending": 0}
    assert len(await txs(maker)) == 2


async def test_not_a_purchase_discards_the_copy(client, maker, user_auth, card):
    h = user_auth["headers"]
    a, b, _ = await twin_pair(maker, user_auth)
    resp = await client.post(f"/review/duplicates/{b.id}/not-a-purchase", headers=h)
    assert resp.status_code == 200 and resp.json()["transaction"]["status"] == "discarded"
    assert [t.status for t in await txs(maker)] == ["confirmed", "discarded"]
    assert (await client.get("/review/count", headers=h)).json() == {"pending": 0}


async def test_another_users_possible_duplicate_is_404(client, maker, user_auth, card):
    a, b, _ = await twin_pair(maker, user_auth)
    other = await client.post("/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"})
    h2 = {"Authorization": f"Bearer {other.json()['access_token']}"}
    for action in ("same", "different", "not-a-purchase"):
        assert (await client.post(f"/review/duplicates/{b.id}/{action}", headers=h2)).status_code == 404


# ------------------------------------------------------------------ undo


async def test_undo_of_an_automatic_merge_restores_the_separate_transaction(client, maker, user_auth, acct):
    h = user_auth["headers"]
    await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:00+00:00")
    second = await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:04+00:00")
    await drain(maker)
    (a,) = await txs(maker)
    resp = await client.post(f"/ai/tasks/{second}/undo-duplicate", headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["outcome"] == "review"  # a pending transaction of its own again
    first_tx, restored = await txs(maker)
    assert first_tx.id == a.id and restored.id != a.id and restored.status == "pending_review"
    assert restored.ai_task_id == second and restored.total_amount == a.total_amount and restored.date == utc(2025, 12, 5, 10, 0)
    assert restored.source_account_id == a.source_account_id
    t2 = await task_of(maker, second)
    assert t2.linked_transaction_id == restored.id and "duplicate_of" not in t2.parsed_result and t2.parsed_result["duplicate_undone"] is True
    rows = await evidence(maker)
    mine = next(r for r in rows if r.task_id == second)
    assert mine.link == "primary" and mine.separated is True and mine.transaction_id == restored.id and mine.merge is None
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(DuplicatePair))).scalar_one() == 1
    again = await client.post(f"/ai/tasks/{second}/undo-duplicate", headers=h)
    assert again.status_code == 409  # nothing left to undo
    cats = (await client.get(f"/transactions/{restored.id}", headers=h)).json()
    assert cats["components"][0]["category_id"] is not None


async def test_undo_of_a_manual_same_restores_the_copy_with_its_evidence(client, maker, user_auth, card):
    h = user_auth["headers"]
    a, b, second = await twin_pair(maker, user_auth)
    await client.post(f"/review/duplicates/{b.id}/same", headers=h)
    ev = next(r for r in await evidence(maker) if r.task_id == second)
    resp = await client.post(f"/review/duplicates/{ev.id}/undo", headers=h)
    assert resp.status_code == 200, resp.text
    first_tx, restored = await txs(maker)
    assert restored.status == "pending_review" and restored.time_precision == "second" and restored.date == b.date
    rows = {r.task_id: r for r in await evidence(maker)}
    assert rows[second].transaction_id == restored.id and rows[second].separated is True
    # the pair is remembered, so the restored copy is not offered as a possible duplicate again
    assert (await client.get("/review/pending", headers=h)).json()[0]["kind"] == "transaction"


async def test_undo_refuses_when_nothing_to_undo(client, user_auth, maker, acct):
    h = user_auth["headers"]
    await sms(maker, user_auth)
    await drain(maker)
    (ev,) = await evidence(maker)
    assert (await client.post(f"/review/duplicates/{ev.id}/undo", headers=h)).status_code == 404  # a primary row
    assert (await client.post(f"/review/duplicates/{uuid.uuid4()}/undo", headers=h)).status_code == 404


# ------------------------------------------------------------------ Processing: reprocess and recheck


async def test_a_duplicate_task_is_not_reprocessed_or_rechecked(client, maker, user_auth, acct):
    h = user_auth["headers"]
    await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:00+00:00")
    second = await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:03+00:00")
    await drain(maker)
    assert (await client.post(f"/ai/tasks/{second}/reprocess", headers=h)).status_code == 409
    assert (await client.post(f"/ai/tasks/{second}/to-review", headers=h)).status_code == 409
    async with maker() as s:
        assert await processing.recheck_unmatched(s, uid(user_auth), "1234") == 0
    assert (await task_of(maker, second)).status == "completed"


async def test_reprocess_after_the_target_was_deleted_leaves_no_stale_evidence(client, maker, user_auth, acct):
    h = user_auth["headers"]
    await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:00+00:00")
    second = await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:03+00:00")
    await drain(maker)
    (tx,) = await txs(maker)
    assert (await client.delete(f"/transactions/{tx.id}", headers=h)).status_code in (200, 204)
    assert await evidence(maker) == []  # the evidence goes with its transaction
    t2 = await task_of(maker, second)
    assert t2.linked_transaction_id is None
    item = (await client.get(f"/ai/tasks/{second}", headers=h)).json()
    assert item["outcome"] == "none" and item["reason"] == "Its transaction was deleted"
    # processing it again from scratch (as an operator would) books it, with no leftover copy-evidence
    async with maker() as s:
        t = (await s.execute(select(AITask).where(AITask.id == second))).scalar_one()
        t.status, t.parsed_result, t.linked_transaction_id = "queued", None, None
        await s.commit()
    await drain(maker)
    (new,) = await txs(maker)
    assert (await task_of(maker, second)).linked_transaction_id == new.id
    assert [r.link for r in await evidence(maker)] == ["primary"]


# ------------------------------------------------------------------ concurrency


async def test_two_copies_processed_at_the_same_moment_book_one_transaction(maker, user_auth, acct):
    first = await sms(maker, user_auth, UPI_DEBIT, received="2025-12-05T10:00:00+00:00")
    second = await sms(maker, user_auth, UPI_DEBIT, received="2025-12-05T10:00:10+00:00")
    llm = MockProvider()
    results = await asyncio.gather(run_once(maker, "wa", llm), run_once(maker, "wb", llm))
    assert results == [True, True]
    assert len(await txs(maker)) == 1
    assert sorted(r.link for r in await evidence(maker)) == ["duplicate", "primary"]
    assert {(await task_of(maker, t)).status for t in (first, second)} == {"completed"}


async def test_statement_import_and_worker_racing_book_the_reference_once(client, maker, user_auth, acct):
    h = user_auth["headers"]
    body = await upload_ok(client, h, acct["id"], "s.csv", csv_with(["05/12/2025,UPI-SWIGGY-123456789012-PAY,250.00,"]))
    await sms(maker, user_auth, UPI_DEBIT)
    llm = MockProvider()
    apply_resp, worked = await asyncio.gather(
        client.post(f"/statements/imports/{body['id']}/apply", headers=h), run_once(maker, "wa", llm)
    )
    assert apply_resp.status_code == 200 and worked is True
    assert len(await txs(maker)) == 1  # one of the two saw the other under the user's lock
    assert sorted(r.link for r in await evidence(maker)) == ["duplicate", "primary"]


async def test_the_unique_key_is_the_backstop_for_one_live_primary_per_reference(maker, user_auth, acct):
    await sms(maker, user_auth, UPI_DEBIT)
    await drain(maker)
    (tx,) = await txs(maker)
    (ev,) = await evidence(maker)
    from sqlalchemy.exc import IntegrityError

    async with maker() as s:
        s.add(
            TransactionEvidence(
                user_id=uid(user_auth), transaction_id=tx.id, kind="email", link="primary", amount=ev.amount, currency="INR",
                direction=ev.direction, occurred_at=ev.occurred_at, time_precision="day", rrn=ev.rrn,
            )
        )
        with pytest.raises(IntegrityError):
            await s.commit()


# ------------------------------------------------------------------ migration


async def test_migration_0009_backfills_evidence_and_round_trips(monkeypatch):
    monkeypatch.setattr(release_prep, "SCRATCH_DB", "paisa_migration_scratch_181")
    db_url = await release_prep._scratch_db(create=True)
    try:
        assert release_prep._alembic(db_url, "upgrade", "0008").returncode == 0
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            user, bank, card_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            await conn.execute("INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1, 'x', 'n', 'INR', 'u1')", user)
            await conn.execute(
                "INSERT INTO accounts (id, user_id, name, type, currency, opening_balance, last_four_digits, is_active)"
                " VALUES ($1, $2, 'Bank', 'bank', 'INR', 0, '1234', true)", bank, user,
            )
            sms_task, email_task = uuid.uuid4(), uuid.uuid4()
            body = json.dumps({"sender": "X", "body": "Rs 250 debited (UPI Ref No 123456789012)", "received_at": "2025-12-05T10:00:00+00:00"})
            await conn.execute("INSERT INTO ai_tasks (id, user_id, type, status, model, raw_input) VALUES ($1, $2, 'sms', 'completed', 'text', $3)", sms_task, user, body)
            await conn.execute("INSERT INTO ai_tasks (id, user_id, type, status, model) VALUES ($1, $2, 'email', 'completed', 'text')", email_task, user)
            rows = [
                ("sms", "expense", sms_task, utc(2025, 12, 5), None),
                ("sms", "expense", sms_task, utc(2025, 12, 5), None),  # a second SMS-origin row: the reference is not reused
                ("email", "income", email_task, utc(2025, 12, 6), None),
                ("statement", "expense", None, utc(2025, 12, 7), "UPI-X-999988887777\nRef 999988887777"),
                ("manual", "expense", None, utc(2025, 12, 8), None),
            ]
            for source, kind, task, when, notes in rows:
                await conn.execute(
                    "INSERT INTO transactions (id, user_id, date, description, total_amount, currency, exchange_rate, type, source_account_id,"
                    " destination_account_id, status, ai_source, ai_task_id, notes) VALUES (gen_random_uuid(), $1, $2, 'd', 250, 'INR', 1,"
                    " $3::transaction_type, $4, $5, 'confirmed', $6::ai_source, $7, $8)",
                    user, when, kind, bank if kind == "expense" else None, bank if kind == "income" else None, source, task, notes,
                )
        finally:
            await conn.close()
        for args in (("upgrade", "head"), ("check",)):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            got = await conn.fetch("SELECT kind, direction, rrn, last_four, time_precision, link FROM transaction_evidence ORDER BY occurred_at, kind")
            assert [(r["kind"], r["direction"], r["rrn"], r["last_four"], r["time_precision"], r["link"]) for r in got] == [
                ("sms", "debit", "123456789012", "1234", "day", "primary"),
                ("sms", "debit", None, "1234", "day", "primary"),
                ("email", "credit", None, "1234", "day", "primary"),
                ("statement_row", "debit", "999988887777", "1234", "day", "primary"),
            ]
            assert await conn.fetchval("SELECT bool_and(time_precision = 'day') FROM transactions") is True
            assert await conn.fetchval("SELECT count(*) FROM transactions WHERE time_source = 'statement'") == 1
            assert await conn.fetchval("SELECT count(*) FROM transactions WHERE time_source = 'manual'") == 1
            with pytest.raises(Exception):
                await conn.execute("UPDATE transactions SET time_precision = 'hour'")
        finally:
            await conn.close()
        for args in (("downgrade", "0008"), ("upgrade", "head"), ("check",)):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
    finally:
        await release_prep._scratch_db(create=False)


# ------------------------------------------------------------------ review round: wrong-merge paths


CHAI = "Rs.40.00 spent on your SBI Credit Card ending 4321 at CHAI POINT on 05/12/25. Trxn. not done by you? Report at sbicard.com"
CHAI_LLM = {"CHAI POINT": {"amount": "40.00", "type": "debit", "last_four_digits": "4321", "merchant": "CHAI POINT", "date": "2025-12-05", "currency": "INR"}}


async def test_r1_two_real_purchases_with_identical_texts_are_not_merged(client, maker, user_auth, card):
    await sms(maker, user_auth, CHAI, received="2025-12-05T10:00:00+00:00", sender="SBICRD")
    await sms(maker, user_auth, CHAI, received="2025-12-05T10:01:30+00:00", sender="SBICRD")
    await drain(maker, MockProvider(CHAI_LLM))
    first, second = await txs(maker)
    ev = await evidence(maker)
    assert [e.link for e in ev] == ["primary", "primary"]
    assert [e.possible_of for e in ev] == [None, first.id]  # flagged for the user, never merged
    pending = (await client.get("/review/pending", headers=user_auth["headers"])).json()
    assert sorted(i["kind"] for i in pending) == ["possible_duplicate", "transaction"]  # the model-read first one waits too


async def test_r1_identical_texts_with_a_balance_figure_are_one_message(maker, user_auth, acct):
    body = PLAIN_DEBIT + " Avl Bal Rs 750.00"
    await sms(maker, user_auth, body, received="2025-12-05T10:00:00+00:00")
    second = await sms(maker, user_auth, body, received="2025-12-05T10:01:30+00:00")
    await drain(maker)
    (tx,) = await txs(maker)
    assert (await task_of(maker, second)).linked_transaction_id == tx.id


async def test_r2_a_monthly_identical_mail_is_not_absorbed(client, maker, user_auth, acct):
    body = "Your autopay of Rs 649.00 for NETFLIX from a/c **1234 was successful."
    llm = MockProvider({"NETFLIX": {"amount": "649.00", "type": "debit", "last_four_digits": "1234", "merchant": "NETFLIX", "date": None, "currency": "INR"}})
    await mail(maker, user_auth, body, subject="Autopay", received_at="2025-11-05T10:00:00+00:00")
    await drain(maker, llm)
    await mail(maker, user_auth, body, subject="Autopay", received_at="2025-12-05T10:00:00+00:00")
    await drain(maker, llm)
    first, second = await txs(maker)
    ev = await evidence(maker)
    assert [e.link for e in ev] == ["primary", "primary"]
    assert [e.possible_of for e in ev] == [None, None]  # a month apart: not even a possible duplicate


async def test_r2_identical_mail_without_a_key_is_only_a_possible_duplicate(client, maker, user_auth, acct):
    uid_ = uid(user_auth)
    sent = datetime(2025, 12, 5, 8, 31, tzinfo=timezone.utc)
    one = await ai_service.build_email_task(uid_, "alerts@bank.example", "Alert", "Rs 250.00 debited at Swiggy.", [], encrypt=True, sent_at=sent)
    two = await ai_service.build_email_task(
        uid_, "alerts@bank.example", "Alert", "Rs 250.00 debited at Swiggy.", [], encrypt=True, sent_at=sent + timedelta(minutes=2)
    )
    for task in (one, two):
        async with maker() as s:
            s.add(task)
            await s.commit()
        await drain(maker)
    first, second = await txs(maker)
    ev = await evidence(maker)
    assert [e.link for e in ev] == ["primary", "primary"]
    assert [e.possible_of for e in ev] == [None, first.id]


async def test_r4_a_double_swipe_on_one_channel_is_two_purchases(client, maker, user_auth, card):
    await sms(maker, user_auth, card_sms("10:30:00"))
    await sms(maker, user_auth, card_sms("10:30:34"), received="2025-12-05T05:01:00+00:00")
    await drain(maker)
    first, second = await txs(maker)
    assert (first.status, second.status) == ("confirmed", "pending_review")
    assert [e.link for e in await evidence(maker)] == ["primary", "primary"]


async def test_r3_a_vpa_mobile_number_is_never_a_reference(maker, user_auth, acct):
    text = "Rs.40.00 debited from a/c **1234 on {d}-12-25 UPI:919876543210@paytm"
    await sms(maker, user_auth, text.format(d="05"), received="2025-12-05T10:00:00+00:00")
    await sms(maker, user_auth, text.format(d="07"), received="2025-12-07T10:00:00+00:00")
    await drain(maker)
    assert len(await txs(maker)) == 2
    assert [e.rrn for e in await evidence(maker)] == [None, None]


async def test_r3_the_same_reference_days_apart_is_not_the_same_payment(maker, user_auth, acct):
    await sms(maker, user_auth, UPI_DEBIT, received="2025-12-05T10:00:00+00:00")
    await sms(maker, user_auth, UPI_DEBIT.replace("05-12-25", "10-12-25"), received="2025-12-10T10:00:00+00:00")
    await drain(maker)
    assert len(await txs(maker)) == 2
    assert [e.link for e in await evidence(maker)] == ["primary", "primary"]


async def test_h2_same_keeps_the_undo_of_an_earlier_merged_copy(client, maker, user_auth, card):
    h = user_auth["headers"]
    await sms(maker, user_auth, card_sms("10:30:00"))
    await sms(maker, user_auth, card_sms("10:35:00"), received="2025-12-05T05:06:00+00:00")
    await drain(maker)
    a, b = await txs(maker)
    third = await sms(maker, user_auth, card_sms("10:35:00"), received="2025-12-05T05:06:02+00:00")  # a retry of the second
    await drain(maker)
    assert (await task_of(maker, third)).linked_transaction_id == b.id
    resp = await client.post(f"/review/duplicates/{b.id}/same", headers=h)
    assert resp.status_code == 200 and resp.json()["evidence_id"]
    t3 = await task_of(maker, third)
    assert t3.linked_transaction_id == a.id and t3.parsed_result["duplicate_of"]["transaction_id"] == str(a.id)
    ev3 = next(e for e in await evidence(maker) if e.task_id == third)
    assert ev3.transaction_id == a.id and ev3.merge["snapshot"] and ev3.merge["duplicate_of"] == str(a.id)
    undo = await client.post(f"/ai/tasks/{third}/undo-duplicate", headers=h)
    assert undo.status_code == 200, undo.text
    assert len(await txs(maker)) == 2


async def test_h1_undo_racing_the_worker_does_not_deadlock(client, maker, user_auth, acct):
    h = user_auth["headers"]
    await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:00+00:00")
    second = await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:02+00:00")
    await drain(maker)
    await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:03+00:00")
    llm = MockProvider()
    undone, worked = await asyncio.wait_for(
        asyncio.gather(client.post(f"/ai/tasks/{second}/undo-duplicate", headers=h), run_once(maker, "wa", llm)), 30
    )
    assert undone.status_code == 200 and worked is True
    assert {(await task_of(maker, second)).status} == {"completed"}


async def test_m3_worker_puts_the_task_back_when_the_lock_stays_busy(maker, user_auth, acct, monkeypatch):
    monkeypatch.setattr(dup, "WORKER_LOCK_TIMEOUT", "200ms")
    task_id = await sms(maker, user_auth, PLAIN_DEBIT)
    holder = maker()
    try:
        await dup.lock_user(holder, uid(user_auth))  # a long statement apply holds it
        assert await run_once(maker, "wa", MockProvider()) is True
        t = await task_of(maker, task_id)
        assert t.status == "queued" and t.claimed_by is None and t.error_message is None
        # pushed back: it cannot be claimed again at once (each claim would wait out the same lock)
        assert t.queued_at > datetime.now(timezone.utc) + timedelta(seconds=20)
        async with maker() as s:
            assert await queue.claim_next(s, "wb") is None
        async with maker() as s:
            await s.execute(update(AITask).where(AITask.id == task_id).values(queued_at=func.now()))
            await s.commit()
    finally:
        await holder.rollback()
        await holder.close()
    await drain(maker)
    assert (await task_of(maker, task_id)).status == "completed" and len(await txs(maker)) == 1


async def test_evidence_list_for_a_transaction(client, maker, user_auth, acct):
    h = user_auth["headers"]
    await sms(maker, user_auth, UPI_DEBIT)
    await sms(maker, user_auth, UPI_DEBIT, received="2025-12-05T10:00:02+00:00")
    await drain(maker)
    (tx,) = await txs(maker)
    got = (await client.get(f"/review/duplicates/evidence/{tx.id}", headers=h)).json()
    assert [(e["kind"], e["link"], e["undoable"]) for e in got] == [("sms", "primary", False), ("sms", "duplicate", True)]
    assert got[0]["reference"] == "1234...012" and got[1]["reason"]
    assert (await client.get(f"/review/duplicates/evidence/{uuid.uuid4()}", headers=h)).json() == []


# ------------------------------------------------------------------ the Indian day in ranges


async def test_a_00_20_ist_purchase_counts_on_its_ist_day(client, maker, user_auth, acct):
    h = user_auth["headers"]
    await sms(maker, user_auth, UPI_DEBIT.replace("05-12-25", "09-12-25"), received="2025-12-08T18:50:00+00:00")
    await drain(maker)
    for params, expected in (("date_from=2025-12-09&date_to=2025-12-09", 1), ("date_from=2025-12-08&date_to=2025-12-08", 0)):
        page = (await client.get(f"/transactions?{params}", headers=h)).json()
        assert page["total"] == expected, params
    tree = (await client.get("/categories/tree/aggregated?from=2025-12-09&to=2025-12-09", headers=h)).json()
    assert any(Decimal(n["spent"]) == Decimal("250.00") for n in tree)


KOTAK_LABEL = "Sent Rs.40.00 from Kotak Bank AC X1234 to merchant@upi on 05-12-25. For Avl Bal give missed call to 18002700"


def test_a_balance_label_without_a_figure_is_not_a_distinguishing_token():
    from app.ai.service import _FIGURE

    assert not _FIGURE.search("For Avl Bal give missed call to 18002700")
    assert not _FIGURE.search("Check your balance anytime at hdfcbank.com")
    assert not _FIGURE.search("For bal give missed call for bal 18002700")  # a helpline number is not money
    assert not _FIGURE.search("credit limit 50000 call 1800")
    assert _FIGURE.search("Avl Bal Rs 750.00") and _FIGURE.search("Avl Lmt: INR 90,000") and _FIGURE.search("Bal: 1,234.50")


async def test_r1b_a_label_with_no_figure_does_not_merge_identical_texts(client, maker, user_auth, acct):
    await sms(maker, user_auth, KOTAK_LABEL, received="2025-12-05T10:00:00+00:00", sender="KOTAKB")
    await sms(maker, user_auth, KOTAK_LABEL, received="2025-12-05T10:01:30+00:00", sender="KOTAKB")
    await drain(maker)
    first, second = await txs(maker)
    ev = await evidence(maker)
    assert [e.link for e in ev] == ["primary", "primary"] and ev[1].possible_of == first.id


async def test_a_balance_read_by_the_model_is_never_a_key(maker, user_auth, acct):
    llm = MockProvider({"Rs 40 spent": {"amount": "40.00", "type": "debit", "last_four_digits": "1234", "merchant": "Chai", "date": "2025-12-05", "currency": "INR", "balance_after": "500.00"}})
    text = "Rs 40 spent at Chai on acct 1234 05-12-25"
    await sms(maker, user_auth, text, received="2025-12-05T10:00:00+00:00")
    await sms(maker, user_auth, text, received="2025-12-05T10:01:30+00:00")
    await drain(maker, llm)
    assert [e.link for e in await evidence(maker)] == ["primary", "primary"]


async def test_r2b_hand_forwarded_mail_two_days_later_is_a_possible_duplicate(client, maker, user_auth, acct):
    uid_ = uid(user_auth)
    sent = datetime(2025, 12, 5, 8, 31, tzinfo=timezone.utc)
    for when in (sent, sent + timedelta(days=2)):
        task = await ai_service.build_email_task(uid_, "alerts@bank.example", "Alert", "Rs 250.00 debited at Swiggy.", [], encrypt=True, sent_at=when)
        async with maker() as s:
            s.add(task)
            await s.commit()
        await drain(maker)
    first, second = await txs(maker)
    ev = await evidence(maker)
    assert [e.link for e in ev] == ["primary", "primary"] and ev[1].possible_of == first.id
    assert ev[1].possible_reason == "Same mail text, nothing dates it."
    pending = (await client.get("/review/pending", headers=user_auth["headers"])).json()
    assert "possible_duplicate" in [i["kind"] for i in pending]
