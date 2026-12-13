"""Phase 22.7 - FD debits from statements, card statements are not receipts, Review by sender.

Mocked providers only. The adversarial cases: two deposits of one amount, a rival debit, another user's deposit, an
invoice that merely says "statement", a group approved with a stale id list, imported mail trying to become trusted."""

import uuid
from decimal import Decimal

import json

import pytest
from sqlalchemy import select

from sqlalchemy import update

from app.ai import card_statement, deposits
from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.worker_main import run_once
from app.mail import importer
from app.models import AITask, FixedDeposit, Transaction, TrustedSender
from tests.test_phase_16_2 import csv_with, make_account, other_user, upload_ok
from tests.test_phase_19_1 import H, all_txs, book, ist, uid
from tests.test_phase_19_2 import (  # noqa: F401
    NO_WORDS, REAL_OCR, _secrets_key, advice, bank, data_dir, fds, maker, numbered, pending,
)
from tests.test_phase_22_5 import acct, send_mail, send_sms, task_of, tx_of  # noqa: F401
from tests.test_receipt_flow import llm_for as receipt_llm

D = Decimal


async def statement(client, user_auth, bank, rows):
    """Upload and apply one CSV statement of the account; returns the applied import."""
    h = H(user_auth)
    first = await upload_ok(client, h, bank["id"], f"s{uuid.uuid4().hex[:6]}.csv", csv_with(rows))
    resp = await client.post(f"/statements/imports/{first['id']}/apply", headers=h)
    assert resp.status_code == 200, resp.text
    return resp.json()


FD_ROW = "2026-10-04,FD THROUGH MOBILE,360000.00,"


# ------------------------------------------------------------------ 1. FD from statements


async def test_a_statement_row_funds_the_waiting_deposit(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    (fd,) = await fds(maker)
    assert fd.status == "awaiting_source"
    done = await statement(client, user_auth, bank, [FD_ROW, "2026-10-05,SWIGGY,250.00,"])
    assert done["deposits"] == 1 and done["added"] == 2
    (fd,) = await fds(maker)
    assert fd.status == "open" and fd.funding_tx_id is not None and fd.source_account_id == uuid.UUID(bank["id"])
    by = {t.description: t for t in await all_txs(maker)}
    assert [t.type for t in by.values()].count("transfer") == 1
    funded = next(t for t in by.values() if t.id == fd.funding_tx_id)
    assert funded.type == "transfer" and funded.destination_account_id == fd.account_id and funded.status == "pending_review"
    assert [t.type for t in by.values() if t.id != fd.funding_tx_id] == ["expense"]


async def test_the_accounts_list_says_the_funding_debit_still_waits(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    await statement(client, user_auth, bank, [FD_ROW])
    (fd,) = await fds(maker)
    shown = next(a for a in (await client.get("/accounts", headers=H(user_auth))).json() if a["id"] == str(fd.account_id))
    assert shown["deposit"]["funding_pending"] is True and D(shown["balance"]) == 0
    async with maker() as s:
        await s.execute(update(Transaction).where(Transaction.id == fd.funding_tx_id).values(status="confirmed"))
        await s.commit()
    shown = next(a for a in (await client.get("/accounts", headers=H(user_auth))).json() if a["id"] == str(fd.account_id))
    assert shown["deposit"]["funding_pending"] is False and D(shown["balance"]) == fd.principal


async def test_a_statement_credit_pays_the_deposit_out(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, NO_WORDS)
    await statement(client, user_auth, bank, [FD_ROW])
    (fd,) = await fds(maker)
    assert fd.status == "open"
    done = await statement(client, user_auth, bank, [f"2028-04-04,FD MATURITY,,{fd.maturity_amount}"])
    assert done["deposits"] == 1
    (fd,) = await fds(maker)
    assert fd.status == "matured" and fd.maturity_tx_id is not None
    types = sorted(t.type for t in await all_txs(maker))
    assert types == ["income", "transfer", "transfer"]  # the interest, the funding, the principal back
    interest = next(t for t in await all_txs(maker) if t.type == "income")
    assert interest.statement_import_id is not None and interest.status == "pending_review"
    r = await client.post(f"/statements/imports/{interest.statement_import_id}/approve-all", headers=H(user_auth))
    assert r.status_code == 200
    mine = [t for t in await all_txs(maker) if t.statement_import_id == interest.statement_import_id]
    assert len(mine) == 2 and {t.status for t in mine} == {"confirmed"}  # the interest is not left alone in Review


async def test_approve_all_confirms_a_pairings_reward_income_too(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, NO_WORDS)
    await statement(client, user_auth, bank, [FD_ROW])
    (fd,) = await fds(maker)
    done = await statement(client, user_auth, bank, [f"2028-04-04,FD MATURITY,,{fd.maturity_amount}"])
    interest = next(t for t in await all_txs(maker) if t.type == "income")
    async with maker() as s:  # an interest line that lost its import link (made before this phase)
        await s.execute(update(Transaction).where(Transaction.id == interest.id).values(statement_import_id=None))
        await s.commit()
    assert (await client.post(f"/statements/imports/{done['id']}/approve-all", headers=H(user_auth))).status_code == 200
    assert {t.status for t in await all_txs(maker) if t.type != "transfer" or t.id != fd.funding_tx_id} == {"confirmed"}


async def test_a_row_the_model_read_from_a_scanned_page_never_funds_a_deposit_alone(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    tx_id, _ = await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD THROUGH MOBILE", status="pending_review", source="statement", settle=False)
    async with maker() as s:
        await s.execute(update(Transaction).where(Transaction.id == tx_id).values(ai_confidence=D("0.4")))
        await s.commit()
    await statement(client, user_auth, bank, ["2026-10-09,SWIGGY,250.00,"])
    assert (await fds(maker))[0].status == "awaiting_source"
    found = await client.post(f"/deposits/{(await fds(maker))[0].id}/find-debit", headers=H(user_auth))
    assert found.json()["funded"] is False


async def test_the_worker_sweeps_only_when_a_deposit_waits(client, maker, user_auth, bank, data_dir):
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD", status="confirmed", source="statement", settle=False)
    await deposits.sweep_if_waiting(maker, uid(user_auth))  # nothing waits: no-op
    await advice(maker, user_auth, data_dir, REAL_OCR)  # books it at once (one candidate), nothing left waiting
    assert (await fds(maker))[0].status == "open"
    async with maker() as s:
        await s.execute(update(FixedDeposit).values(status="awaiting_source", funding_tx_id=None))
        await s.execute(update(Transaction).values(type="expense", destination_account_id=None, pair_snapshot=None))
        await s.commit()
    await deposits.sweep_if_waiting(maker, uid(user_auth))
    assert (await fds(maker))[0].status == "open"


async def test_two_deposits_of_one_amount_convert_nothing_from_a_statement(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, numbered(REAL_OCR, "50300001111"))
    await advice(maker, user_auth, data_dir, numbered(REAL_OCR, "50300002222"))
    done = await statement(client, user_auth, bank, [FD_ROW])
    assert done["deposits"] == 0
    assert {f.status for f in await fds(maker)} == {"awaiting_source"}
    (tx,) = await all_txs(maker)
    assert tx.type == "expense"


async def test_two_debits_of_the_amount_convert_nothing(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    done = await statement(client, user_auth, bank, [FD_ROW, "2026-10-04,ANOTHER,360000.00,"])
    assert done["deposits"] == 0
    assert (await fds(maker))[0].status == "awaiting_source" and {t.type for t in await all_txs(maker)} == {"expense"}


async def test_a_debit_to_a_card_account_is_not_a_funding(client, maker, user_auth, bank, data_dir):
    card = await make_account(client, H(user_auth), type="credit_card", name="HDFC Card", last_four_digits="9999")
    await advice(maker, user_auth, data_dir, REAL_OCR)
    done = await statement(client, user_auth, card, [FD_ROW])
    assert done["deposits"] == 0 and (await fds(maker))[0].status == "awaiting_source"


async def test_the_sweep_after_apply_funds_a_deposit_whose_debit_came_earlier(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    # a debit imported before this phase: nothing ever looked for it again
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD THROUGH MOBILE", status="pending_review", source="statement", settle=False)
    assert (await fds(maker))[0].status == "awaiting_source"
    done = await statement(client, user_auth, bank, ["2026-10-09,SWIGGY,250.00,"])
    assert done["deposits"] == 0  # funded, but by a row of another import: not this statement's to count
    assert (await fds(maker))[0].status == "open"


async def test_the_sweep_after_a_mail_import_funds_it_too(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD THROUGH MOBILE", status="confirmed", source="statement", settle=False)
    assert (await fds(maker))[0].status == "awaiting_source"
    await importer._sweep_deposits(maker, uid(user_auth))
    assert (await fds(maker))[0].status == "open"


async def test_the_sweep_never_touches_another_users_deposit(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    other = await other_user(client)
    other_bank = await make_account(client, other, name="Other")
    await statement_for(client, other, other_bank, [FD_ROW])
    assert (await fds(maker))[0].status == "awaiting_source"


async def statement_for(client, headers, account, rows):
    first = await upload_ok(client, headers, account["id"], "o.csv", csv_with(rows))
    return (await client.post(f"/statements/imports/{first['id']}/apply", headers=headers)).json()


async def test_find_debit_endpoint(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    (fd,) = await fds(maker)
    h = H(user_auth)
    none = await client.post(f"/deposits/{fd.id}/find-debit", headers=h)
    assert none.status_code == 200 and none.json()["funded"] is False and none.json()["reason"]
    assert none.json()["deposit"]["status"] == "awaiting_source"
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD THROUGH MOBILE", status="confirmed", source="statement", settle=False)
    found = await client.post(f"/deposits/{fd.id}/find-debit", headers=h)
    assert found.status_code == 200 and found.json()["funded"] is True and found.json()["reason"] is None
    assert found.json()["deposit"]["status"] == "open"
    again = await client.post(f"/deposits/{fd.id}/find-debit", headers=h)
    assert again.status_code == 409  # no longer waiting


async def test_find_debit_says_when_more_than_one_fits(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    (fd,) = await fds(maker)
    for n in range(2):
        await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026, hour=10 + n), f"FD {n}", status="confirmed", source="statement", settle=False)
    resp = await client.post(f"/deposits/{fd.id}/find-debit", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json()["funded"] is False and "More than one" in resp.json()["reason"]


async def test_find_debit_of_another_users_deposit_is_404(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    (fd,) = await fds(maker)
    other = await other_user(client)
    assert (await client.post(f"/deposits/{fd.id}/find-debit", headers=other)).status_code == 404
    assert (await client.post(f"/deposits/{uuid.uuid4()}/find-debit", headers=H(user_auth))).status_code == 404
    assert (await fds(maker))[0].status == "awaiting_source"


# ------------------------------------------------------------------ 2. card statements are not receipts

OWNERS = """Amazon Pay ICICI Bank Credit Card Statement for the period 12 Oct 2026 to 11 Nov 2026
Statement Date 11 Nov 2026
Total Amount Due Rs 23,544.64
Minimum Amount Due Rs 1,180.00
Payment Due Date 01 Dec 2026"""
INVOICE = "Fresh Mart Tax Invoice\nNote: your statement of account is sent monthly\nMilk 100.00\nBread 120.00\nTotal 250.00\nTime 20:40"


HDFC = """HDFC Bank Credit Cards
Statement Date 11/11/2026
Card No: 4000 XXXX XXXX 1234
Total Dues 23,544.64
Minimum Amount Due 1,180.00
Payment Due Date 01/12/2026"""
BANK = "Statement of Account\nSavings Account No XXXXXX1234 IFSC HDFC0001234\nDate Narration Withdrawal Deposit\nOpening Balance 10,000.00\nClosing Balance 12,500.00"

# Real bills with a billing period and an amount due. They are expenses: receipts.
BILLS = {
    "electricity": "State Electricity Board\nBilling period 01 Oct 2026 to 31 Oct 2026\nStatement date 05 Nov 2026\nTotal amount due Rs 2,310.00\nDue date 20 Nov 2026",
    "jio postpaid": "Jio Postpaid Bill\nBill for the period 01 Oct - 31 Oct 2026\nTotal amount due Rs 799.00\nBill date 01 Nov 2026",
    "broadband": "ACT Broadband invoice\nBilling period 1 Oct to 31 Oct\nStatement date 02 Nov\nTotal amount due 1,180.00\nMinimum amount due 1,180.00",
    "aws": "Amazon Web Services invoice\nBilling period Oct 1 - Oct 31, 2026\nStatement for the period shown\nTotal amount due $42.10",
    "saas": "Acme SaaS\nInvoice for the period 01 Oct 2026 - 31 Oct 2026\nStatement date: 01 Nov 2026\nTotal amount due Rs 4,999.00\nPaid by credit card",
}


AXIS = """Axis Bank Credit Card Statement
Card No: 534680******1234
Statement Period 01/10/2026 - 31/10/2026
Total Payment Due Rs 8,200.00
Minimum Payment Due Rs 410.00"""
AMEX = """American Express
Card Number XXXX-XXXXXX-X1005
Statement Period 01 Oct 2026 to 31 Oct 2026
Total Balance Rs 12,000.00
Minimum Payment Rs 600.00"""
GAS = "Statement of Account\nIndane Gas\nAccount No 12345678\nOpening Balance 0.00\nClosing Balance 1,040.00\nCredit note applied 0.00"
HOTEL = "Hotel Residency folio\nStatement of account\nAccount number 4411\nOpening balance 0.00\nDebit room 8,000.00\nClosing balance 8,000.00"


@pytest.mark.parametrize("body", [OWNERS, HDFC, BANK, AXIS, AMEX])
def test_card_and_bank_statement_wording(body):
    assert card_statement.is_card_statement(body)


@pytest.mark.parametrize("body", [GAS, HOTEL])
def test_a_balance_statement_without_a_bank_account_is_not_a_statement(body):
    assert not card_statement.is_card_statement(body)


@pytest.mark.parametrize("name", list(BILLS))
def test_a_real_bill_is_not_a_statement(name):
    assert not card_statement.is_card_statement(BILLS[name])


@pytest.mark.parametrize(
    "body",
    [
        INVOICE,
        "",
        "Statement of account\nTotal 250.00",
        "Invoice for the period of your stay\nTotal 250.00",  # a period alone is no statement
        "Total amount due on delivery 250.00",  # an amount due alone is no statement
        "Fresh Mart\nTotal 250.00",
    ],
)
def test_ordinary_text_is_not_a_card_statement(body):
    assert not card_statement.is_card_statement(body)


async def test_a_card_statement_makes_no_transaction_and_no_review_item(client, maker, user_auth, bank, data_dir):
    tid = await advice(maker, user_auth, data_dir, OWNERS, llm=receipt_llm(total="23544.64"))
    task = await task_of(maker, tid)
    assert task.status == "completed" and task.parsed_result["not_receipt"] == "card_statement"
    assert not task.parsed_result.get("unlinked_reason") and task.linked_transaction_id is None
    assert await all_txs(maker) == []
    assert await pending(client, user_auth) == []
    items = (await client.get("/ai/tasks", headers=H(user_auth))).json()
    item = next(i for i in (items["items"] if isinstance(items, dict) else items) if i["id"] == str(tid))
    assert item["reason"] == "A card statement, not a purchase: import it under Statements"


async def test_not_a_statement_reads_it_as_a_receipt(client, maker, user_auth, bank, data_dir):
    tid = await advice(maker, user_auth, data_dir, OWNERS, llm=receipt_llm(total="23544.64"))
    items = (await client.get("/ai/tasks", headers=H(user_auth))).json()
    item = next(i for i in (items["items"] if isinstance(items, dict) else items) if i["id"] == str(tid))
    assert "not_statement" in item["actions"]
    r = await client.post(f"/ai/tasks/{tid}/not-statement", headers=H(user_auth))
    assert r.status_code == 200, r.text
    while await run_once(maker, "w1", receipt_llm(total="23544.64"), MockOCRProvider(OWNERS)):
        pass
    task = await task_of(maker, tid)
    assert "not_receipt" not in task.parsed_result and task.parsed_result["total_amount"] == "23544.64"
    assert (await client.post(f"/ai/tasks/{tid}/not-statement", headers=H(user_auth))).status_code == 409  # no longer set aside
    other = await other_user(client)
    assert (await client.post(f"/ai/tasks/{tid}/not-statement", headers=other)).status_code == 404


async def test_an_invoice_that_mentions_a_statement_is_still_a_receipt(client, maker, user_auth, bank, data_dir):
    tid = await advice(maker, user_auth, data_dir, INVOICE, llm=receipt_llm())
    task = await task_of(maker, tid)
    assert "not_receipt" not in task.parsed_result and task.parsed_result["total_amount"] == "250.00"


# ------------------------------------------------------------------ 3. Review by sender


async def groups(client, user_auth, headers=None):
    resp = await client.get("/review/model-reads/groups", headers=headers or H(user_auth))
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_groups_by_sender_with_counts_samples_and_ids(client, maker, user_auth, acct):
    for n in range(4):
        await send_sms(maker, user_auth, n, sender="VM-HDFCBK")
    for n in range(4, 6):
        await send_sms(maker, user_auth, n, sender="AX-ICICIB-S")
    await send_sms(maker, user_auth, 6, sender="vm-hdfcbk-s")  # the same sender as the first four
    for n in range(7, 9):
        await send_mail(maker, user_auth, n, dkim=False)  # imported mail has no signature
    body = await groups(client, user_auth)
    assert body["count"] == 9
    assert [(g["kind"], g["label"], g["count"]) for g in body["groups"]] == [
        ("sms", "HDFCBK", 5), ("sms", "ICICIB", 2), ("mail", "bank.example", 2),
    ]
    big = body["groups"][0]
    assert len(big["ids"]) == 5 and len(big["samples"]) == 3
    assert set(s["id"] for s in big["samples"]) <= set(big["ids"])
    newest = [s["description"] for s in big["samples"]]
    assert newest == ["Shop6", "Shop3", "Shop2"]  # newest three, newest first
    assert big["samples"][0]["total_amount"] == "106.00" and big["samples"][0]["account_name"] == "HDFC Savings"
    assert sorted(body["ids"]) == sorted(i for g in body["groups"] for i in g["ids"])
    assert body["groups"][0]["key"].startswith("sms:") and len(body["groups"][0]["key"]) == 4 + 64


async def test_flagged_items_are_never_in_a_group(client, maker, user_auth, acct):
    flagged = await send_sms(maker, user_auth, 0)
    await send_sms(maker, user_auth, 1)
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == flagged))).scalar_one()
        task.parsed_result = {**task.parsed_result, "model_said_not_transaction": True}
        await s.commit()
    body = await groups(client, user_auth)
    assert body["count"] == 1 and body["groups"][0]["count"] == 1
    await send_sms(maker, user_auth, 2, sender="VM-HDFCBK", amount="101.00")  # a possible duplicate of Shop1
    again = await groups(client, user_auth)
    assert again["count"] == len(again["ids"]) <= 2


async def test_reads_made_before_senders_were_recorded(client, maker, user_auth, acct):
    sms = await send_sms(maker, user_auth, 0, sender="VM-HDFCBK")
    mail = await send_mail(maker, user_auth, 1, dkim=False)
    async with maker() as s:  # the state of a read made before this phase
        for task_id in (sms, mail):
            task = (await s.execute(select(AITask).where(AITask.id == task_id))).scalar_one()
            parsed = dict(task.parsed_result)
            parsed.pop("sender_group", None)
            task.parsed_result = parsed
        await s.commit()
    body = await groups(client, user_auth)
    assert sorted((g["kind"], g["label"]) for g in body["groups"]) == [("mail", "Mail · HDFC Savings (sender not recorded)"), ("sms", "HDFCBK")]


async def test_a_phone_number_is_never_a_group_or_stored(client, maker, user_auth, acct):
    task_id = await send_sms(maker, user_auth, 0, sender="+919876543210")
    assert "sender_group" not in (await task_of(maker, task_id)).parsed_result
    (g,) = (await groups(client, user_auth))["groups"]  # no stored sender: grouped by account instead
    assert g["key"].startswith("acct:") and g["kind"] == "sms"


async def test_stored_group_has_only_a_hash_and_a_label(client, maker, user_auth, acct):
    task_id = await send_mail(maker, user_auth, 0, dkim=False)
    stored = (await task_of(maker, task_id)).parsed_result["sender_group"]
    assert set(stored) == {"kind", "hash", "label", "local"} and stored["label"] == "bank.example"
    assert stored["local"] == "alerts" and "@" not in str(stored)  # 22.21: the part before the "@" tells two senders of one domain apart
    assert "sender" not in (await task_of(maker, task_id)).parsed_result  # unsigned mail: never a trust key


async def test_approve_a_group(client, maker, user_auth, acct):
    for n in range(3):
        await send_sms(maker, user_auth, n, sender="VM-HDFCBK")
    for n in range(3, 5):
        await send_sms(maker, user_auth, n, sender="VM-ICICIB")
    body = await groups(client, user_auth)
    first, second = body["groups"]
    h = H(user_auth)
    stale = {"ids": first["ids"][:-1], "group": first["key"]}
    assert (await client.post("/review/model-reads/approve", json=stale, headers=h)).status_code == 409
    mixed = {"ids": first["ids"] + second["ids"], "group": first["key"]}
    assert (await client.post("/review/model-reads/approve", json=mixed, headers=h)).status_code == 409
    nope = {"ids": first["ids"], "group": "sms:" + "0" * 64}
    assert (await client.post("/review/model-reads/approve", json=nope, headers=h)).status_code == 409
    ok = await client.post("/review/model-reads/approve", json={"ids": first["ids"], "group": first["key"]}, headers=h)
    assert ok.status_code == 200 and ok.json()["approved"] == 3
    left = await groups(client, user_auth)
    assert [g["label"] for g in left["groups"]] == ["ICICIB"] and left["count"] == 2
    async with maker() as s:
        statuses = [t.status for t in (await s.execute(select(Transaction).order_by(Transaction.created_at))).scalars()]
    assert statuses.count("confirmed") == 3 and statuses.count("pending_review") == 2
    # the existing approve-all still works on what is left
    assert (await client.post("/review/model-reads/approve", json={"ids": left["ids"]}, headers=h)).json()["approved"] == 2


async def test_a_group_counts_once_toward_trust(client, maker, user_auth, acct):
    for n in range(4):
        await send_sms(maker, user_auth, n, sender="VM-HDFCBK")
    (g,) = (await groups(client, user_auth))["groups"]
    await client.post("/review/model-reads/approve", json={"ids": g["ids"], "group": g["key"]}, headers=H(user_auth))
    async with maker() as s:
        (row,) = (await s.execute(select(TrustedSender))).scalars().all()
    assert row.clean_approvals == 1 and row.trusted is False  # four reads in one click are one count


async def test_imported_mail_approved_as_a_group_never_makes_a_sender_trusted(client, maker, user_auth, acct):
    for n in range(7):
        await send_mail(maker, user_auth, n, dkim=False)
    (g,) = (await groups(client, user_auth))["groups"]
    assert g["count"] == 7
    r = await client.post("/review/model-reads/approve", json={"ids": g["ids"], "group": g["key"]}, headers=H(user_auth))
    assert r.status_code == 200 and r.json()["approved"] == 7
    async with maker() as s:
        assert (await s.execute(select(TrustedSender))).scalars().all() == []
    # more of the same mail still waits in Review
    later = await send_mail(maker, user_auth, 8, dkim=False)
    assert (await tx_of(maker, later)).status == "pending_review"


async def test_groups_are_scoped_to_the_user(client, maker, user_auth, acct):
    await send_sms(maker, user_auth, 0)
    other = await other_user(client)
    assert (await groups(client, user_auth, other))["groups"] == []
    mine = (await groups(client, user_auth))["groups"][0]
    r = await client.post("/review/model-reads/approve", json={"ids": mine["ids"], "group": mine["key"]}, headers=other)
    assert r.status_code == 409
    async with maker() as s:
        assert (await s.execute(select(Transaction.status))).scalar_one() == "pending_review"


async def test_old_reads_group_by_account_and_kind_and_count_for_no_sender(client, maker, user_auth, acct):
    other = await make_account(client, H(user_auth), name="HDFC Salary", last_four_digits="5555")
    old = []
    for n in range(3):  # signed mail: it has a trust sender key, but no group key (made before 22.7)
        old.append(await send_mail(maker, user_auth, n, dkim=True))
    old.append(await send_sms(maker, user_auth, 3, sender="+919876543210"))
    old.append(await send_sms(maker, user_auth, 4, sender="+919876543210", last_four_digits="5555"))
    async with maker() as s:
        for task_id in old:
            task = (await s.execute(select(AITask).where(AITask.id == task_id))).scalar_one()
            task.parsed_result = {k: v for k, v in task.parsed_result.items() if k != "sender_group"}
        await s.commit()
    body = await groups(client, user_auth)
    got = {(g["key"].split(":")[0], g["kind"], g["label"], g["count"]) for g in body["groups"]}
    assert got == {
        ("acct", "mail", "Mail · HDFC Savings (sender not recorded)", 3),
        ("acct", "sms", "SMS · HDFC Savings (sender not recorded)", 1),
        ("acct", "sms", "SMS · HDFC Salary (sender not recorded)", 1),
    }
    assert body["groups"][0]["key"] == f"acct:{acct['id']}:mail"
    mail = body["groups"][0]
    r = await client.post("/review/model-reads/approve", json={"ids": mail["ids"], "group": mail["key"]}, headers=H(user_auth))
    assert r.status_code == 200 and r.json()["approved"] == 3
    async with maker() as s:
        assert (await s.execute(select(TrustedSender))).scalars().all() == []  # counts for no sender
    assert other["id"] in [g["key"].split(":")[1] for g in (await groups(client, user_auth))["groups"]]


async def test_a_read_with_no_account_stays_unknown(client, maker, user_auth, acct):
    task_id = await send_sms(maker, user_auth, 0, sender="+919876543210")
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == task_id))).scalar_one()
        task.parsed_result = {k: v for k, v in task.parsed_result.items() if k != "sender_group"}
        tx = (await s.execute(select(Transaction).where(Transaction.ai_task_id == task_id))).scalar_one()
        tx.source_account_id = None
        tx.type = "income"
        await s.commit()
    (g,) = (await groups(client, user_auth))["groups"]
    assert g["key"] == "unknown" and g["label"] == "Sender not recorded"


async def test_two_groups_never_show_one_label_and_webmail_says_one_sender(client, maker, user_auth, acct):
    await send_mail(maker, user_auth, 0, sender="ann@gmail.com", dkim=False)
    await send_mail(maker, user_auth, 1, sender="bob@gmail.com", dkim=False)
    await send_mail(maker, user_auth, 2, sender="alerts@bank.example", dkim=False)
    await send_mail(maker, user_auth, 3, sender="offers@bank.example", dkim=False)
    labels = [g["label"] for g in (await groups(client, user_auth))["groups"]]
    assert len(labels) == len(set(labels)) == 4
    assert sorted(labels) == [
        "bank.example (1)", "bank.example (2)", "gmail.com (one sender) (1)", "gmail.com (one sender) (2)",
    ]


async def test_groups_say_whether_approving_counts_toward_trust(client, maker, user_auth, acct):
    await send_sms(maker, user_auth, 0, sender="VM-HDFCBK")  # an operator header: counts
    await send_mail(maker, user_auth, 1, dkim=False)  # imported-style mail: never
    await send_mail(maker, user_auth, 2, sender="x@other.example", dkim=True)  # signed: counts
    body = {g["label"]: g["counts_for_trust"] for g in (await groups(client, user_auth))["groups"]}
    assert body == {"HDFCBK": True, "bank.example": False, "other.example": True}


async def test_the_two_overrides_keep_each_others_flag(client, maker, user_auth, bank, data_dir):
    from app.ai import service as ai_service
    from app.deposits import service as deposit_service

    tid = await advice(maker, user_auth, data_dir, OWNERS, llm=receipt_llm(total="23544.64"))
    async with maker() as s:  # "Not a deposit" was said earlier
        await s.execute(update(AITask).where(AITask.id == tid).values(raw_input=json.dumps({"skip_deposit": True})))
        await s.commit()
    assert (await client.post(f"/ai/tasks/{tid}/not-statement", headers=H(user_auth))).status_code == 200
    assert json.loads((await task_of(maker, tid)).raw_input) == {"skip_deposit": True, "skip_card_statement": True}
    async with maker() as s:  # and "Not a deposit" again keeps "Not a statement"
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        await deposit_service._put_back(s, uid(user_auth), task, "skip_deposit", None)
        await s.commit()
    assert ai_service.stored_flags((await task_of(maker, tid)).raw_input) == {"skip_deposit": True, "skip_card_statement": True}
