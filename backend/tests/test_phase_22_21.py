"""Phase 22.21 - order mails match their payment; accounts take senders.

Mocked providers only. Made-up names and ids.

An order mail (a debit mail that names no card or account) is read like a receipt: it merges into the bank, card or wallet
transaction of its payment when that is obvious, waits in Review as a possible match when it is plausible, and waits as
``awaiting_payment`` (never in Needs account, never in the badge count) while its payment has not arrived."""

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.ai.llm.mock_provider import MockProvider
from app.models import Account, AccountSender, AITask, MailImport, Transaction, TransactionComponent
from app.ai import sender_links, service
from app.trusted import service as trusted
from tests.test_phase_16_2 import make_account
from tests.test_phase_18_1 import PLAIN_DEBIT, _secrets_key, acct, card, drain, maker, sms, task_of, txs, uid  # noqa: F401
from tests.test_phase_22_18 import GROUP, GROUP_KEY, assign, unl, unl_at
from tests.test_review import register_other

SENDER = "Swiggy <orders@swiggy.example>"
PAY_SENDER = "Pay Wallet <no-reply@amazonpay.example>"
PAY_ADDRESS = "no-reply@amazonpay.example"
DEBIT_DAY = "2025-12-05"
BANK_AT = "2025-12-05T09:58:00+00:00"  # 15:28 IST
MAIL_AT = "2025-12-05T10:00:00+00:00"  # 15:30 IST, two minutes after the bank's message
_N = iter(range(10_000))


def H(user_auth):
    return user_auth["headers"]


@pytest_asyncio.fixture
async def wallet(client, user_auth):
    return await make_account(client, H(user_auth), type="wallet", name="Pay Wallet", opening_balance="5000.00")


def read_for(amount="250.00", day=DEBIT_DAY, merchant="Swiggy", **over):
    return {"amount": amount, "type": "debit", "last_four_digits": None, "merchant": merchant, "date": day, "currency": "INR", **over}


async def order_mail(
    maker, user_auth, *, amount="250.00", day=DEBIT_DAY, at=MAIL_AT, sender=SENDER, dkim=False, imported=False, merchant="Swiggy", **over
) -> uuid.UUID:
    """A live (or imported) mail with no card or account number, read by the mock model, processed by the worker."""
    token = f"ORD{next(_N):06d}"
    raw = {
        "from": sender, "subject": "Your order", "attachments": [], "received_at": at,
        "body": f"Your {merchant} order {token} is confirmed. Bill total Rs {amount}"
        + (f". Card XX{over['last_four_digits']}" if over.get("last_four_digits") else ""),  # a number counts when printed (22.27)
    }
    if dkim:
        raw.update(dkim_aligned=True, dkim_d=sender.split("@")[-1].rstrip(">"))
    async with maker() as s:
        import_id = None
        if imported:
            imp = MailImport(user_id=uid(user_auth), status="done", total=1)
            s.add(imp)
            await s.flush()
            import_id = imp.id
        task = AITask(user_id=uid(user_auth), type="email", status="queued", raw_input=json.dumps(raw), mail_import_id=import_id)
        s.add(task)
        await s.commit()
        task_id = task.id
    await drain(maker, MockProvider({token: read_for(amount=amount, day=day, merchant=merchant, **over)}))
    return task_id


async def debit(maker, user_auth, *, amount="250.00", at=BANK_AT):
    """The bank's own UPI debit message (regex read, account ending 1234)."""
    await sms(maker, user_auth, PLAIN_DEBIT.replace("250.00", amount), received=at)
    await drain(maker)


async def children(maker) -> list[AITask]:
    async with maker() as s:
        rows = (await s.execute(select(AITask).where(AITask.type == "receipt").order_by(AITask.created_at, AITask.id))).scalars()
        return [t for t in rows if (t.parsed_result or {}).get("order_mail")]


async def child_of(maker, mail_task_id) -> AITask:
    parent = await task_of(maker, mail_task_id)
    return await task_of(maker, uuid.UUID(parent.parsed_result["order_receipt_id"]))


async def components(maker, tx_id) -> list[tuple[D, str | None]]:
    async with maker() as s:
        rows = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == tx_id))).scalars()
        return sorted((c.amount, c.description) for c in rows)


async def pending(client, user_auth):
    return (await client.get("/review/pending", headers=H(user_auth))).json()


async def count(client, user_auth) -> int:
    return (await client.get("/review/count", headers=H(user_auth))).json()["pending"]


# ------------------------------------------------------------------ the order mail finds its payment


async def test_an_order_mail_merges_into_its_timed_same_day_payment_and_undo_restores(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    (bank,) = await txs(maker)
    old_description, old_components = bank.description, await components(maker, bank.id)
    mail = await order_mail(maker, user_auth)
    parent = await task_of(maker, mail)
    assert parent.parsed_result["order_state"] == "merged" and parent.linked_transaction_id is None
    assert "unlinked_reason" not in parent.parsed_result
    (child,) = await children(maker)
    merge = child.parsed_result["merge"]
    assert merge["merged"] is True and merge["auto"] is True and child.matched_transaction_id == bank.id
    (only,) = await txs(maker)  # the mail is evidence on the payment, never a second transaction
    assert only.description == "Swiggy" and old_description != "Swiggy"
    # listed under auto-merged, with its source mail, and undone from there
    (item,) = (await client.get("/review/auto-merged?days=30", headers=H(user_auth))).json()
    assert item["task_id"] == str(child.id) and item["receipt"]["order_mail"] is True
    assert (await client.post(f"/review/tasks/{child.id}/unmerge", headers=H(user_auth))).status_code == 200
    (back,) = await txs(maker)
    assert back.description == old_description and await components(maker, back.id) == old_components
    waiting = (await task_of(maker, child.id)).parsed_result
    assert waiting["unlinked_reason"] == "awaiting_payment"  # an unmerged order mail waits for its payment again
    assert await count(client, user_auth) == 0 or all(i["reason"] != "awaiting_payment" for i in await pending(client, user_auth))


async def test_a_description_the_owner_wrote_is_never_replaced(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    (bank,) = await txs(maker)
    resp = await client.put(f"/transactions/{bank.id}", json={"description": "Dinner with Asha"}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    await order_mail(maker, user_auth)
    (tx,) = await txs(maker)
    assert tx.description == "Dinner with Asha"


async def test_the_next_day_is_a_possible_match_in_review(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    mail = await order_mail(maker, user_auth, day="2025-12-04", at="2025-12-04T10:00:00+00:00")
    assert (await task_of(maker, mail)).parsed_result["order_state"] == "possible"
    child = await child_of(maker, mail)
    assert child.parsed_result["merge"]["merged"] is False and child.parsed_result["merge"]["day_gap"] == 1
    items = [i for i in await pending(client, user_auth) if i["kind"] == "potential_match"]
    assert [i["task_id"] for i in items] == [str(child.id)] and items[0]["source"] == "receipt"
    assert items[0]["receipt_task_id"] is None  # no file to view: the mail is the source
    assert items[0]["origin"]["kind"] == "mail"
    assert await count(client, user_auth) == 1
    (bank,) = await txs(maker)
    assert bank.description != "Swiggy"  # nothing is renamed until the owner merges


async def test_a_cod_order_a_little_under_the_payment_is_a_possible_match_and_merges_with_a_rounding_line(client, user_auth, maker, acct):
    await debit(maker, user_auth, amount="114.00")
    # an old imported read keeps only its day: a Rs 0.43 gap with no time of day is never silent (a timed one rounds, see below)
    read = await unl_at(maker, user_auth, imported=True, date=DEBIT_DAY, created_at="2026-01-02T10:00:00+00:00", amount="113.57")
    assert (await client.post("/review/recheck", headers=H(user_auth))).json()["matched"] == 1
    assert (await task_of(maker, uuid.UUID(read))).parsed_result["order_state"] == "possible"
    child = await child_of(maker, uuid.UUID(read))
    resp = await client.post(f"/review/tasks/{child.id}/merge", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    (tx,) = await txs(maker)
    assert tx.total_amount == D("114.00") and tx.description == "Stream Box"
    assert (D("0.43"), "Tax/fees/rounding") in await components(maker, tx.id)
    assert sum(a for a, _ in await components(maker, tx.id)) == D("114.00")


async def test_a_timed_order_within_rounding_of_a_timed_payment_merges_on_its_own(client, user_auth, maker, acct):
    await debit(maker, user_auth, amount="114.00")
    mail = await order_mail(maker, user_auth, amount="113.60")
    assert (await task_of(maker, mail)).parsed_result["order_state"] == "merged"  # the 22.19 rounding rule, unchanged


# ------------------------------------------------------------------ no payment yet: awaiting_payment


async def test_an_order_mail_with_no_payment_waits_outside_needs_account_and_the_badge(client, user_auth, maker, acct):
    mail = await order_mail(maker, user_auth)
    parent = await task_of(maker, mail)
    assert parent.parsed_result["order_state"] == "waiting" and "unlinked_reason" not in parent.parsed_result
    child = await child_of(maker, mail)
    assert child.parsed_result["unlinked_reason"] == "awaiting_payment"
    assert await count(client, user_auth) == 0
    (item,) = [i for i in await pending(client, user_auth) if i["task_id"] == str(child.id)]
    assert item["kind"] == "unlinked" and item["reason"] == "awaiting_payment"
    assert "joins its payment" in item["reason_text"]
    assert item["parsed"]["sender_group"]["label"] == "swiggy.example"  # the section groups by sender


async def test_the_payment_arriving_later_picks_up_a_waiting_order_mail(client, user_auth, maker, acct):
    mail = await order_mail(maker, user_auth)
    await debit(maker, user_auth)
    child = await child_of(maker, mail)
    assert child.parsed_result["merge"]["merged"] is True and child.parsed_result["merge"]["auto"] is True
    (tx,) = await txs(maker)
    assert child.matched_transaction_id == tx.id and tx.description == "Swiggy"
    assert "unlinked_reason" not in child.parsed_result
    assert await pending(client, user_auth) == [] or all(i["reason"] != "awaiting_payment" for i in await pending(client, user_auth))


async def test_a_payment_booked_from_review_picks_up_a_waiting_order_mail(client, user_auth, maker, acct):
    mail = await order_mail(maker, user_auth)
    stored = str(await unl(maker, user_auth, amount="250.00", clock="15:28:00", merchant="swiggy@icici", group=None))
    # a bank mail with no number the owner books by hand: it is a payment, so the order mail joins it
    async with maker() as s:
        task = await s.get(AITask, uuid.UUID(stored))
        task.parsed_result = {**task.parsed_result, "date": DEBIT_DAY}
        await s.commit()
    resp = await client.post(f"/review/tasks/{stored}/create", json={"account_id": acct["id"]}, headers=H(user_auth))
    assert resp.status_code == 201, resp.text
    child = await child_of(maker, mail)
    assert child.matched_transaction_id is not None
    assert child.parsed_result.get("merge", {}).get("merged") is True or child.parsed_result["merge"]["merged"] is False


async def test_the_order_mail_waiting_can_be_booked_on_an_account_or_dismissed(client, user_auth, maker, wallet):
    one = await child_of(maker, await order_mail(maker, user_auth))
    two = await child_of(maker, await order_mail(maker, user_auth, amount="99.00"))
    resp = await assign(client, user_auth, wallet["id"], [str(one.id)])
    assert resp.status_code == 200 and resp.json()["booked"] == 1, resp.text
    assert (await client.post(f"/review/tasks/{two.id}/dismiss", headers=H(user_auth))).status_code == 200
    assert [i for i in await pending(client, user_auth) if i["reason"] == "awaiting_payment"] == []


# ------------------------------------------------------------------ what is not an order mail


async def test_a_read_with_a_number_no_account_has_still_needs_an_account(client, user_auth, maker, acct):
    mail = await order_mail(maker, user_auth, last_four_digits="9999")
    parent = await task_of(maker, mail)
    assert parent.parsed_result["unlinked_reason"] == "no_account_match" and "order_state" not in parent.parsed_result
    assert await children(maker) == []
    assert await count(client, user_auth) == 1


async def test_a_refund_mail_with_no_number_is_unchanged(client, user_auth, maker, acct):
    mail = await order_mail(maker, user_auth, type="credit")
    parent = await task_of(maker, mail)
    assert parent.parsed_result["unlinked_reason"] == "no_account_match" and await children(maker) == []


# ------------------------------------------------------------------ the one-off re-check of old reads


async def test_the_recheck_moves_an_old_no_number_read_to_its_payment_or_to_waiting(client, user_auth, maker, acct):
    # three old Needs-account reads that name no number: no payment (waits), a live mail that arrived on the day of its
    # payment (merges), an imported mail that knows only its day (a possible match: Review decides)
    waiting_id = await unl_at(maker, user_auth, date="2025-11-20", created_at="2025-11-20T10:00:00+00:00", imported=False, amount="75.00")
    live_id = await unl_at(maker, user_auth, date=DEBIT_DAY, created_at=MAIL_AT, imported=False, amount="250.00")
    imported_id = await unl_at(maker, user_auth, date=DEBIT_DAY, created_at="2026-01-02T10:00:00+00:00", imported=True, amount="300.00")
    await debit(maker, user_auth)
    await debit(maker, user_auth, amount="300.00")
    resp = await client.post("/review/recheck", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json()["matched"] == 3
    for task_id, state in ((waiting_id, "waiting"), (live_id, "merged"), (imported_id, "possible")):
        parent = await task_of(maker, uuid.UUID(task_id))
        assert parent.parsed_result["order_state"] == state and "unlinked_reason" not in parent.parsed_result
    assert await count(client, user_auth) == 1  # the possible match counts; the merged and the waiting one do not
    assert not [i for i in await pending(client, user_auth) if i["reason"] == "no_account_match"]
    assert (await client.post("/review/recheck", headers=H(user_auth))).json()["matched"] == 0  # idempotent



async def test_reads_with_a_number_that_still_find_no_account_never_crowd_out_the_old_order_reads(client, user_auth, maker, acct, monkeypatch):
    from app.ai import processing

    monkeypatch.setattr(processing, "RECHECK_CAP", 2)
    old = await unl_at(maker, user_auth, date="2025-11-20", created_at="2025-11-20T10:00:00+00:00", imported=False, amount="75.00")
    for _ in range(3):  # newer, and they stay: no account has 9999
        await unl(maker, user_auth, group=None, last_four="9999")
    assert (await client.post("/review/recheck", headers=H(user_auth))).json()["matched"] == 1
    assert (await task_of(maker, uuid.UUID(old))).parsed_result["order_state"] == "waiting"


async def test_the_order_reads_are_walked_past_one_that_stays(client, user_auth, maker, acct, monkeypatch):
    from app.ai import processing

    monkeypatch.setattr(processing, "RECHECK_BATCH", 1)
    stuck = await unl_at(maker, user_auth, date="2025-11-22", created_at="2025-11-22T10:00:00+00:00", imported=False, amount="75.00")
    older = await unl_at(maker, user_auth, date="2025-11-20", created_at="2025-11-20T10:00:00+00:00", imported=False, amount="60.00")
    real = service.rematch_task

    async def refuse_one(session, task):
        if str(task.id) == stuck:
            return "no_account_match"  # as if it still could not be filed
        return await real(session, task)

    monkeypatch.setattr(service, "rematch_task", refuse_one)
    assert (await client.post("/review/recheck", headers=H(user_auth))).json()["matched"] == 1
    assert (await task_of(maker, uuid.UUID(older))).parsed_result["order_state"] == "waiting"
    assert (await task_of(maker, uuid.UUID(stuck))).parsed_result["unlinked_reason"] == "no_account_match"


def test_a_fallback_description_is_replaced_only_while_nobody_edited_it():
    from app.ai import order_mail as om

    tx = Transaction(ai_source="sms", description="Dinner with Asha")
    assert om.describes_bank_words(tx, False, edited=False) is True  # the subject a message with no merchant got
    assert om.describes_bank_words(tx, False, edited=True) is False  # the owner typed it
    assert om.describes_bank_words(tx, True, edited=False) is False  # the bank named a merchant: keep it
    assert om.describes_bank_words(Transaction(ai_source="sms", description="UPI-swiggy@icici"), True, edited=True) is True
    assert om.describes_bank_words(Transaction(ai_source="manual", description="UPI-x@y"), False, edited=False) is False


async def test_undoing_a_duplicate_lets_a_waiting_order_mail_join_the_restored_payment(client, user_auth, maker, acct):
    await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:00+00:00")
    second = await sms(maker, user_auth, PLAIN_DEBIT, received="2025-12-05T10:00:04+00:00")
    await drain(maker)
    (first,) = await txs(maker)  # the second text was the same payment: merged away
    taken = await child_of(maker, await order_mail(maker, user_auth))
    assert taken.matched_transaction_id == first.id  # the first order mail joins the only payment
    waiting = await child_of(maker, await order_mail(maker, user_auth, merchant="Zomato"))
    assert waiting.parsed_result["unlinked_reason"] == "awaiting_payment"  # that payment already carries one
    resp = await client.post(f"/ai/tasks/{second}/undo-duplicate", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    restored = next(t for t in await txs(maker) if t.id != first.id)
    assert (await task_of(maker, waiting.id)).matched_transaction_id == restored.id


async def test_a_link_holding_one_key_and_another_holding_the_other_both_on_the_account_is_idempotent(client, user_auth, maker, wallet):
    sender, group = sender_links.mail_address(PAY_ADDRESS)
    async with maker() as s:
        s.add(AccountSender(user_id=uid(user_auth), account_id=uuid.UUID(wallet["id"]), kind="mail", sender_hash=sender.hash, label="x"))
        s.add(AccountSender(user_id=uid(user_auth), account_id=uuid.UUID(wallet["id"]), kind="mail", group_hash=group.hash, label="x"))
        await s.commit()
    await add_address(client, user_auth, wallet["id"])
    async with maker() as s:
        assert len((await s.execute(select(AccountSender))).scalars().all()) == 2


# ------------------------------------------------------------------ account senders


def group_key(address=PAY_ADDRESS) -> dict:
    return trusted.group_sender_of("email", {"from": address}).as_dict()


async def add_address(client, user_auth, account_id, address=PAY_ADDRESS, expect=201):
    resp = await client.post(f"/accounts/{account_id}/senders", json={"address": address}, headers=H(user_auth))
    assert resp.status_code == expect, resp.text
    return resp.json()


async def test_an_address_is_added_hashed_and_labelled_by_its_domain(client, user_auth, maker, wallet):
    made = await add_address(client, user_auth, wallet["id"], "  No-Reply@AmazonPay.example ")
    assert made["label"] == "amazonpay.example" and made["kind"] == "mail" and made["booked"] == 0
    async with maker() as s:
        (row,) = (await s.execute(select(AccountSender))).scalars().all()
    assert row.group_hash == group_key()["hash"] and row.sender_hash == trusted.mail_sender(PAY_ADDRESS).hash
    assert "no-reply" not in json.dumps([row.label, row.group_hash, row.sender_hash])  # the address is never stored
    again = await add_address(client, user_auth, wallet["id"])
    assert again["id"] == made["id"]
    listed = (await client.get(f"/accounts/{wallet['id']}/senders", headers=H(user_auth))).json()
    assert [x["id"] for x in listed] == [made["id"]]
    await add_address(client, user_auth, wallet["id"], "not an address", expect=422)
    await add_address(client, user_auth, wallet["id"], "someone@gmail.com", expect=422)  # a webmail address is many people


async def test_live_mail_needs_its_signature_and_imported_mail_does_not(client, user_auth, maker, wallet):
    await add_address(client, user_auth, wallet["id"])
    unsigned = await order_mail(maker, user_auth, sender=PAY_SENDER)
    assert (await task_of(maker, unsigned)).linked_transaction_id is None  # a spoofed live From never books
    assert (await task_of(maker, unsigned)).parsed_result["order_state"] == "waiting"
    signed = await order_mail(maker, user_auth, sender=PAY_SENDER, dkim=True, amount="51.00")
    imported = await order_mail(maker, user_auth, sender=PAY_SENDER, imported=True, amount="52.00")
    by_task = {t.ai_task_id: t for t in await txs(maker)}
    for task_id in (signed, imported):
        assert by_task[task_id].source_account_id == uuid.UUID(wallet["id"])
        assert (await task_of(maker, task_id)).parsed_result["linked_by_sender"] is True
    assert unsigned not in by_task


async def test_a_number_beats_a_sender_link(client, user_auth, maker, wallet, card):
    await add_address(client, user_auth, wallet["id"])
    task_id = await order_mail(maker, user_auth, sender=PAY_SENDER, imported=True, last_four_digits="4321")
    (tx,) = [t for t in await txs(maker) if t.ai_task_id == task_id]
    assert tx.source_account_id == uuid.UUID(card["id"])


async def test_adding_a_link_books_the_reads_waiting_for_that_sender(client, user_auth, maker, wallet):
    day = dict(date=DEBIT_DAY, created_at="2026-01-02T10:00:00+00:00")
    other = await unl_at(maker, user_auth, imported=True, sender_group=group_key("alerts@other.example"), amount="11.00", **day)
    mine = [await unl_at(maker, user_auth, imported=True, sender_group=group_key(), amount=str(10 + i), **day) for i in range(3)]
    signed = await unl_at(  # a live mail whose DKIM proof checked out (it keeps its verified sender)
        maker, user_auth, imported=False, sender_group=group_key(), amount="20.00", date=DEBIT_DAY, created_at=MAIL_AT,
        verified_sender={"kind": "mail", "hash": "c" * 64, "label": "amazonpay.example"},
    )
    unsigned = await unl_at(maker, user_auth, imported=False, sender_group=group_key(), amount="21.00", date=DEBIT_DAY, created_at=MAIL_AT)
    waiting_order = await order_mail(maker, user_auth, sender=PAY_SENDER, imported=True, amount="77.00")
    made = await add_address(client, user_auth, wallet["id"])
    assert made["booked"] == 5  # three imported reads, one signed live read, and one order mail that waited for its payment
    booked = {t.ai_task_id for t in await txs(maker)}
    assert {uuid.UUID(i) for i in mine} | {uuid.UUID(signed), waiting_order} == booked
    assert uuid.UUID(other) not in booked and uuid.UUID(unsigned) not in booked  # another sender; an unsigned live mail
    assert (await task_of(maker, uuid.UUID(unsigned))).parsed_result["unlinked_reason"] == "no_account_match"
    assert await children(maker) == []  # the waiting receipt of the order mail was set aside
    assert [t for t in await txs(maker) if t.ai_task_id == waiting_order][0].source_account_id == uuid.UUID(wallet["id"])


async def test_a_link_is_refused_for_a_deposit_cash_or_splits_account_and_for_another_user(client, user_auth, maker, wallet):
    for kind in ("deposit", "cash"):
        made = await make_account(client, H(user_auth), type=kind, name=f"{kind} account")
        await add_address(client, user_auth, made["id"], expect=422)
    async with maker() as s:  # a splits account is made by the app itself, never through the API
        splits = Account(user_id=uid(user_auth), name="Splits", type="splits", currency="INR", opening_balance=0, is_active=True)
        s.add(splits)
        await s.commit()
    await add_address(client, user_auth, str(splits.id), expect=422)
    stranger = await register_other(client)
    assert (await client.post(f"/accounts/{wallet['id']}/senders", json={"address": PAY_ADDRESS}, headers=stranger)).status_code == 404
    first = await add_address(client, user_auth, wallet["id"])
    assert (await client.delete(f"/accounts/{wallet['id']}/senders/{first['id']}", headers=stranger)).status_code == 404
    other = await make_account(client, H(user_auth), type="wallet", name="Other Wallet")
    await add_address(client, user_auth, other["id"], expect=409)  # one sender, one account
    assert (await client.delete(f"/accounts/{wallet['id']}/senders/{first['id']}", headers=H(user_auth))).status_code == 204
    after = await order_mail(maker, user_auth, sender=PAY_SENDER, imported=True)
    assert (await task_of(maker, after)).parsed_result["order_state"] == "waiting"  # removed: it stops applying


# ------------------------------------------------------------------ assign all, with and without "always use"


async def test_assign_all_with_the_checkbox_links_the_sender_and_without_it_does_not(client, user_auth, maker, wallet):
    a = await unl(maker, user_auth, amount="10.00")
    resp = await assign(client, user_auth, wallet["id"], [a], group=GROUP_KEY)
    assert resp.status_code == 200 and resp.json()["linked_sender"] is False
    async with maker() as s:
        assert (await s.execute(select(AccountSender))).scalars().all() == []
    b = await unl(maker, user_auth, amount="20.00", clock="10:00:00")
    left = await unl_at(maker, user_auth, imported=True, date=DEBIT_DAY, created_at="2026-01-02T10:00:00+00:00", amount="30.00")  # not selected
    body = {"account_id": wallet["id"], "task_ids": [b], "from_sender_group": GROUP_KEY, "always_use": True}
    resp = await client.post("/review/assign-many", json=body, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["linked_sender"] is True and data["booked"] == 1 and data["linked_booked"] == 1
    async with maker() as s:
        (row,) = (await s.execute(select(AccountSender))).scalars().all()
    assert row.group_hash == GROUP["hash"] and row.sender_hash is None and row.label == GROUP["label"]
    assert (await task_of(maker, uuid.UUID(left))).linked_transaction_id is not None  # the new link booked the rest


async def test_the_checkbox_needs_a_group_and_a_mail_sender(client, user_auth, maker, wallet):
    a = await unl(maker, user_auth)
    body = {"account_id": wallet["id"], "task_ids": [a], "always_use": True}
    assert (await client.post("/review/assign-many", json=body, headers=H(user_auth))).status_code == 422
    body["from_sender_group"] = "sms:" + "b" * 64
    assert (await client.post("/review/assign-many", json=body, headers=H(user_auth))).status_code == 422


# ------------------------------------------------------------------ the two groups of one domain


async def test_two_addresses_of_one_domain_carry_distinct_local_parts(client, user_auth, maker, wallet):
    a = await order_mail(maker, user_auth, sender="Pay <no-reply@amazonpay.example>")
    b = await order_mail(maker, user_auth, sender="Pay <statements@amazonpay.example>", amount="90.00")
    ga = (await task_of(maker, a)).parsed_result["sender_group"]
    gb = (await task_of(maker, b)).parsed_result["sender_group"]
    assert ga["label"] == gb["label"] == "amazonpay.example" and ga["hash"] != gb["hash"]
    assert (ga["local"], gb["local"]) == ("no-reply", "statements")


# ------------------------------------------------------------------ migration 0024


async def test_migration_0024_keeps_old_links_and_round_trips(monkeypatch):
    from tests import test_release_prep as rp

    monkeypatch.setattr(rp, "SCRATCH_DB", "paisa_migration_scratch_r2221")
    db = await rp._scratch_db(create=True)
    try:
        p = rp._alembic(db, "upgrade", "0023"); assert p.returncode == 0, p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        u, a, old = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await c.execute("INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1,'x','n','INR','u1')", u)
        await c.execute("INSERT INTO accounts (id,user_id,name,type,currency,opening_balance,is_active) VALUES ($1,$2,'A','wallet','INR',0,true)", a, u)
        await c.execute("INSERT INTO account_senders (id,user_id,account_id,kind,sender_hash,label) VALUES ($1,$2,$3,'mail','h','x')", old, u, a)
        await c.close()
        p = rp._alembic(db, "upgrade", "head"); assert p.returncode == 0, p.stderr
        p = rp._alembic(db, "check"); assert p.returncode == 0, p.stdout + p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        assert await c.fetchval("SELECT sender_hash FROM account_senders WHERE id=$1", old) == "h"  # an old link is kept as it was
        assert await c.fetchval("SELECT group_hash FROM account_senders WHERE id=$1", old) is None
        await c.execute("INSERT INTO account_senders (id,user_id,account_id,kind,group_hash,label) VALUES ($1,$2,$3,'mail','g','y')", uuid.uuid4(), u, a)
        with pytest.raises(Exception):  # one group key, one account
            await c.execute("INSERT INTO account_senders (id,user_id,account_id,kind,group_hash,label) VALUES ($1,$2,$3,'mail','g','z')", uuid.uuid4(), u, a)
        with pytest.raises(Exception):  # a link needs one key at least
            await c.execute("INSERT INTO account_senders (id,user_id,account_id,kind,label) VALUES ($1,$2,$3,'mail','z')", uuid.uuid4(), u, a)
        await c.close()
        p = rp._alembic(db, "downgrade", "0023"); assert p.returncode == 0, p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        assert await c.fetchval("SELECT count(*) FROM account_senders") == 1  # the group-only link goes, the old one stays
        assert await c.fetchval("SELECT count(*) FROM information_schema.columns WHERE column_name='group_hash'") == 0
        await c.close()
        p = rp._alembic(db, "upgrade", "head"); assert p.returncode == 0, p.stderr
        p = rp._alembic(db, "downgrade", "base"); assert p.returncode == 0, p.stderr
    finally:
        await rp._scratch_db(create=False)
