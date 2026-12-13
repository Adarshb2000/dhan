"""Phase 22.16 - accounts linked to senders (a wallet's mails carry no account number) and the cross-account twin rule.

Made-up names and ids only. Phase 22.19: the twin window is the Indian day, and one timed counterpart within 10 minutes
merges by itself (see test_phase_22_19); these tests keep the pairs in Review by putting them more than 10 minutes apart. A linked read is booked to its account at once; the card or bank debit that paid for it is a
possible duplicate (rule ``linked_twin``), in either order, never merged on its own."""

import json
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.ai import parsing
from app.ai.llm.mock_provider import MockProvider
from app.models import AccountSender, AITask, TransactionEvidence
from tests.test_phase_16_2 import make_account, other_user
from tests.test_phase_18_1 import _secrets_key, card, drain, maker, sms, task_of, txs, uid  # noqa: F401

D = Decimal
SENDER = "Pay Wallet <payments@wallet-pay.example>"
BODY = (
    "Your payment to Corner Cafe Limited was Approved\nPaid to Amount\nCorner Cafe Limited ₹{amount}\n"
    "Transaction ID {txn}\nPayment date Wednesday, {when} {clock} PM IST"
)
FLIGHT = "Your order is confirmed\nOrder Total ₹13796.00\nOrder ID: 403-0000000-1111111\nOrder date 02 December, 2026 17:02:16 PM IST"


def H(user_auth):
    return user_auth["headers"]


@pytest_asyncio.fixture
async def wallet(client, user_auth):
    return await make_account(client, H(user_auth), type="wallet", name="Pay Wallet", opening_balance="5000.00")


def read_for(amount="109.95", day="2026-12-02", merchant="Corner Cafe Limited", **over):
    return {"amount": amount, "type": "debit", "last_four_digits": None, "merchant": merchant, "date": day, "currency": "INR", **over}


async def wallet_mail(maker, user_auth, *, amount="109.95", txn="P04-0000001-0000001", clock="17:02:16", when="02 December, 2026", iso_day="2026-12-02",
                      sender=SENDER, dkim=True, body=None, **over) -> uuid.UUID:
    text_ = body or BODY.format(amount=amount, txn=txn, clock=clock, when=when)
    raw = {"from": sender, "subject": "Payment update", "body": text_, "attachments": []}
    if dkim:
        raw.update(dkim_aligned=True, dkim_d="wallet-pay.example")
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type="email", status="queued", raw_input=json.dumps(raw))
        s.add(task)
        await s.commit()
        task_id = task.id
    await drain(maker, MockProvider({txn: read_for(amount=amount, day=iso_day, **over)}))
    return task_id


def leg_body(amount="109.95", clock="17:10:00", day="2026-12-02", last_four="4321"):
    return f"Spent Rs.{amount} On HDFC Bank Card {last_four} At CORNER CAFE On {day}:{clock}"


async def link(client, user_auth, wallet, task_id, expect=201):
    resp = await client.post(f"/accounts/{wallet['id']}/senders", json={"task_id": str(task_id)}, headers=H(user_auth))
    assert resp.status_code == expect, resp.text
    return resp.json()


async def linked_wallet(client, user_auth, maker, wallet):
    """The owner picks the wallet for the first mail and accepts "always use": the next mail books by itself."""
    first = await wallet_mail(maker, user_auth, txn="P04-9999999-9999999", amount="1.00")
    await link(client, user_auth, wallet, first)
    return first


async def evidence(maker) -> list[TransactionEvidence]:
    async with maker() as s:
        return list((await s.execute(select(TransactionEvidence).order_by(TransactionEvidence.created_at, TransactionEvidence.id))).scalars())


async def possible(client, user_auth):
    items = (await client.get("/review/pending", headers=H(user_auth))).json()
    return [i for i in items if i["kind"] == "possible_duplicate"]


async def leg(maker, user_auth, **kw):
    await sms(maker, user_auth, leg_body(**kw), received="2026-12-02T11:40:00+00:00")
    await drain(maker)


def flagged(rows):
    return [e for e in rows if e.possible_of is not None]


# ------------------------------------------------------------------ parsing: "17:02:16 PM"


def test_a_24_hour_time_with_a_stray_pm_is_read_as_24_hour():
    text_ = "Payment date Wednesday, 02 December, 2026 17:02:16 PM IST"
    found = parsing.body_time(text_, parsing.parse_llm_date("2026-12-02"))
    assert (str(found[0]), found[1]) == ("17:02:16", "second")
    assert str(parsing.time_after("x 05:30 PM", 1)[0]) == "17:30:00"
    assert str(parsing.time_after("x 12:15 AM", 1)[0]) == "00:15:00"
    assert parsing.time_after("x 25:00 PM", 1) is None


# ------------------------------------------------------------------ the link


async def test_an_unlinked_wallet_mail_waits_for_an_account_and_a_link_is_made_only_on_accept(client, user_auth, maker, wallet):
    first = await wallet_mail(maker, user_auth)
    task = await task_of(maker, first)
    assert task.parsed_result["order_state"] == "waiting" and "unlinked_reason" not in task.parsed_result  # 22.21: an order mail waits for its payment
    assert task.parsed_result["verified_sender"]["kind"] == "mail" and task.parsed_result["verified_sender"]["label"] == "wallet-pay.example"
    assert "payments@" not in json.dumps(task.parsed_result)  # the address is never written down
    assert (await client.get(f"/accounts/{wallet['id']}/senders", headers=H(user_auth))).json() == []  # nothing silent
    made = await link(client, user_auth, wallet, first)
    assert made["label"] == "wallet-pay.example" and made["kind"] == "mail"
    assert (await link(client, user_auth, wallet, first, expect=201))["id"] == made["id"]  # again: the same link
    listed = (await client.get(f"/accounts/{wallet['id']}/senders", headers=H(user_auth))).json()
    assert [x["id"] for x in listed] == [made["id"]]
    second = await wallet_mail(maker, user_auth, txn="P04-0000002-0000002", amount="50.00")
    (tx,) = [t for t in await txs(maker) if t.ai_task_id == second]
    assert tx.source_account_id == uuid.UUID(wallet["id"]) and tx.total_amount == D("50.00")
    assert (await task_of(maker, second)).parsed_result["linked_by_sender"] is True
    assert [e.via_sender for e in await evidence(maker) if e.task_id == second] == [True]


async def test_a_number_in_the_read_always_wins_over_the_link(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    task_id = await wallet_mail(maker, user_auth, txn="P04-0000003-0000003", last_four_digits="4321")
    (tx,) = [t for t in await txs(maker) if t.ai_task_id == task_id]
    assert tx.source_account_id == uuid.UUID(card["id"])
    assert [e.via_sender for e in await evidence(maker) if e.task_id == task_id] == [False]


async def test_an_unverified_from_never_matches_and_cannot_be_linked(client, user_auth, maker, wallet):
    await linked_wallet(client, user_auth, maker, wallet)
    forged = await wallet_mail(maker, user_auth, txn="P04-0000004-0000004", dkim=False)
    task = await task_of(maker, forged)
    assert task.parsed_result["order_state"] == "waiting" and "verified_sender" not in task.parsed_result  # 22.21: an order mail
    await link(client, user_auth, wallet, forged, expect=422)
    assert not [t for t in await txs(maker) if t.ai_task_id == forged]


async def test_a_webmail_sender_is_never_verified(client, user_auth, maker, wallet):
    task_id = await wallet_mail(maker, user_auth, sender="Someone <someone@gmail.com>")
    assert "verified_sender" not in (await task_of(maker, task_id)).parsed_result


async def test_one_sender_links_to_one_account_only(client, user_auth, maker, wallet):
    first = await linked_wallet(client, user_auth, maker, wallet)
    other = await make_account(client, H(user_auth), type="wallet", name="Other Wallet")
    await link(client, user_auth, other, first, expect=409)


async def test_remove_a_link_and_it_stops_applying(client, user_auth, maker, wallet):
    await linked_wallet(client, user_auth, maker, wallet)
    (row,) = (await client.get(f"/accounts/{wallet['id']}/senders", headers=H(user_auth))).json()
    assert (await client.delete(f"/accounts/{wallet['id']}/senders/{row['id']}", headers=H(user_auth))).status_code == 204
    task_id = await wallet_mail(maker, user_auth, txn="P04-0000005-0000005")
    assert (await task_of(maker, task_id)).parsed_result["order_state"] == "waiting"  # 22.21: no number, no link: an order mail


async def test_deleting_the_account_removes_its_links(client, user_auth, maker, wallet):
    await linked_wallet(client, user_auth, maker, wallet)
    assert (await client.delete(f"/accounts/{wallet['id']}", headers=H(user_auth))).status_code == 204
    async with maker() as s:
        assert (await s.execute(select(AccountSender))).scalars().all() == []


async def test_links_are_owner_scoped(client, user_auth, maker, wallet):
    first = await linked_wallet(client, user_auth, maker, wallet)
    (row,) = (await client.get(f"/accounts/{wallet['id']}/senders", headers=H(user_auth))).json()
    other = await other_user(client)
    assert (await client.get(f"/accounts/{wallet['id']}/senders", headers=other)).status_code == 404
    assert (await client.post(f"/accounts/{wallet['id']}/senders", json={"task_id": str(first)}, headers=other)).status_code == 404
    assert (await client.delete(f"/accounts/{wallet['id']}/senders/{row['id']}", headers=other)).status_code == 404
    assert len((await client.get(f"/accounts/{wallet['id']}/senders", headers=H(user_auth))).json()) == 1
    # another user's own account does not take this user's task as the source of a sender
    theirs = (await client.post("/accounts", json={"name": "W", "type": "wallet", "currency": "INR"}, headers=other)).json()
    assert (await client.post(f"/accounts/{theirs['id']}/senders", json={"task_id": str(first)}, headers=other)).status_code == 404


# ------------------------------------------------------------------ the cross-account twin rule


async def test_the_leg_first_then_the_linked_read_is_a_possible_duplicate(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    await leg(maker, user_auth, clock="17:40:00")
    mail_task = await wallet_mail(maker, user_auth, txn="P04-0000010-0000010")
    all_tx = [t for t in await txs(maker) if t.total_amount == D("109.95")]
    assert len(all_tx) == 2
    card_tx = next(t for t in all_tx if t.source_account_id == uuid.UUID(card["id"]))
    wal = next(t for t in all_tx if t.source_account_id == uuid.UUID(wallet["id"]))
    assert wal.status == "pending_review"
    row = next(e for e in await evidence(maker) if e.transaction_id == wal.id)
    assert row.possible_of == card_tx.id and "linked sender" in row.possible_reason
    assert (await task_of(maker, mail_task)).parsed_result["possible_duplicate_of"] == str(card_tx.id)
    (item,) = await possible(client, user_auth)
    assert item["kind"] == "possible_duplicate"


async def test_the_linked_read_first_then_the_leg_is_a_possible_duplicate(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    await wallet_mail(maker, user_auth, txn="P04-0000011-0000011")
    await leg(maker, user_auth, clock="17:40:00")
    all_tx = [t for t in await txs(maker) if t.total_amount == D("109.95")]
    assert len(all_tx) == 2
    card_tx = next(t for t in all_tx if t.source_account_id == uuid.UUID(card["id"]))
    wal = next(t for t in all_tx if t.source_account_id == uuid.UUID(wallet["id"]))
    row = next(e for e in await evidence(maker) if e.transaction_id == card_tx.id)
    assert row.possible_of == wal.id and row.via_sender is False
    assert card_tx.status == "pending_review"  # a possible duplicate is never confirmed by itself


@pytest.mark.parametrize("leg_first", [True, False], ids=["leg_first", "read_first"])
async def test_an_old_bulk_import_gives_the_same_answer_in_either_order(client, user_auth, maker, wallet, card, leg_first):
    """Payment times in the past (a mail import): the time of the mail text decides, never the import time."""
    await linked_wallet(client, user_auth, maker, wallet)
    kw = dict(day="2025-03-02", clock="17:40:00")
    if leg_first:
        await sms(maker, user_auth, leg_body(**kw), received="2025-03-02T11:40:00+00:00")
        await drain(maker)
    task_id = await wallet_mail(maker, user_auth, txn="P04-0000013-0000013", when="02 March, 2025", iso_day="2025-03-02")
    if not leg_first:
        await sms(maker, user_auth, leg_body(**kw), received="2025-03-02T11:40:00+00:00")
        await drain(maker)
    assert len(flagged(await evidence(maker))) == 1, task_id


async def test_the_same_day_is_flagged_and_the_next_day_is_not(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    await wallet_mail(maker, user_auth, txn="P04-0000014-0000014")  # 17:02:16
    await leg(maker, user_auth, clock="17:18:30", day="2026-12-03")
    assert not flagged(await evidence(maker))
    await leg(maker, user_auth, clock="23:17:00")  # 22.19: the whole Indian day
    assert flagged(await evidence(maker))


async def test_a_different_amount_is_not_flagged(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    await wallet_mail(maker, user_auth, txn="P04-0000015-0000015")
    await leg(maker, user_auth, amount="110.95")
    assert not flagged(await evidence(maker))


async def test_the_flight_receipt_and_its_card_debit_are_flagged(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    await leg(maker, user_auth, amount="13796.00", clock="17:45:00")
    task_id = await wallet_mail(maker, user_auth, txn="403-0000000-1111111", amount="13796.00", body=FLIGHT, merchant="Air Booking")
    rows = flagged(await evidence(maker))
    assert len(rows) == 1 and rows[0].task_id == task_id


async def test_the_same_account_twin_rule_is_unchanged(client, user_auth, maker, wallet):
    await linked_wallet(client, user_auth, maker, wallet)
    await wallet_mail(maker, user_auth, txn="P04-0000016-0000016")
    await wallet_mail(maker, user_auth, txn="P04-0000017-0000017", clock="17:02:40")
    rows = flagged(await evidence(maker))
    assert len(rows) == 1 and rows[0].possible_reason.startswith("Same account, amount and direction")


async def test_two_cards_alone_are_not_a_linked_twin(client, user_auth, maker, card):
    await make_account(client, H(user_auth), type="credit_card", name="Other Card", last_four_digits="8765")
    await leg(maker, user_auth)
    await leg(maker, user_auth, last_four="8765", clock="17:11:00")
    assert not flagged(await evidence(maker))


# ------------------------------------------------------------------ the answer: Same keeps the card or bank side


@pytest.mark.parametrize("leg_first", [True, False], ids=["leg_first", "read_first"])
async def test_same_keeps_the_card_leg_and_the_mails_evidence(client, user_auth, maker, wallet, card, leg_first):
    await linked_wallet(client, user_auth, maker, wallet)
    if leg_first:
        await leg(maker, user_auth, clock="17:40:00")
        mail_task = await wallet_mail(maker, user_auth, txn="P04-0000020-0000020")
    else:
        mail_task = await wallet_mail(maker, user_auth, txn="P04-0000020-0000020")
        await leg(maker, user_auth, clock="17:40:00")
    (item,) = await possible(client, user_auth)
    resp = await client.post(f"/review/duplicates/{item['id']}/same", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    left = [t for t in await txs(maker) if t.total_amount == D("109.95")]
    assert [t.source_account_id for t in left] == [uuid.UUID(card["id"])]
    kept = {(e.kind, e.link) for e in await evidence(maker) if e.transaction_id == left[0].id}
    assert kept == {("sms", "primary"), ("email", "duplicate")}
    assert (await task_of(maker, mail_task)).linked_transaction_id == left[0].id
    # the card side named only what the card saw; the wallet mail names the merchant, and the survivor takes it
    assert left[0].description == "Corner Cafe Limited"
    undo = await client.post(f"/review/duplicates/{resp.json()['evidence_id']}/undo", headers=H(user_auth))
    assert undo.status_code == 200, undo.text
    back = {t.source_account_id: t for t in await txs(maker) if t.total_amount == D("109.95")}
    assert back[uuid.UUID(card["id"])].description == "CORNER CAFE"  # its own description again
    assert back[uuid.UUID(wallet["id"])].description == "Corner Cafe Limited"


async def test_same_on_a_wallet_pair_keeps_an_edit_made_after_the_merge_on_undo(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    await leg(maker, user_auth, clock="17:40:00")
    await wallet_mail(maker, user_auth, txn="P04-0000021-0000021", merchant="Food Delivery Limited")
    (item,) = await possible(client, user_auth)
    resp = await client.post(f"/review/duplicates/{item['id']}/same", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    (kept,) = [t for t in await txs(maker) if t.total_amount == D("109.95")]
    assert kept.description == "Food Delivery Limited"
    async with maker() as s:
        row = await s.get(type(kept), kept.id)
        row.description = "Dinner"
        await s.commit()
    assert (await client.post(f"/review/duplicates/{resp.json()['evidence_id']}/undo", headers=H(user_auth))).status_code == 200
    back = {t.source_account_id: t for t in await txs(maker) if t.total_amount == D("109.95")}
    assert back[uuid.UUID(card["id"])].description == "Dinner"  # the owner's own edit stays


# ------------------------------------------------------------------ a re-check after the link is made


async def test_a_waiting_item_books_to_the_wallet_when_the_link_is_made_and_rechecked(client, user_auth, maker, wallet):
    first = await wallet_mail(maker, user_auth, txn="P04-0000030-0000030")
    assert (await task_of(maker, first)).linked_transaction_id is None
    made = await link(client, user_auth, wallet, first)
    assert made["booked"] == 1  # 22.21: adding a link books the reads that wait for that sender at once
    resp = await client.post("/review/recheck", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json()["matched"] == 0
    (tx,) = [t for t in await txs(maker) if t.ai_task_id == first]
    assert tx.source_account_id == uuid.UUID(wallet["id"])


# ------------------------------------------------------------------ migration 0023


async def test_migration_0023_round_trips(monkeypatch):
    from tests import test_release_prep as rp

    monkeypatch.setattr(rp, "SCRATCH_DB", "paisa_migration_scratch_r2216")
    db = await rp._scratch_db(create=True)
    try:
        p = rp._alembic(db, "upgrade", "0022"); assert p.returncode == 0, p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        u, a = uuid.uuid4(), uuid.uuid4()
        await c.execute("INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1,'x','n','INR','u1')", u)
        await c.execute("INSERT INTO accounts (id,user_id,name,type,currency,opening_balance,is_active) VALUES ($1,$2,'A','wallet','INR',0,true)", a, u)
        await c.close()
        p = rp._alembic(db, "upgrade", "head"); assert p.returncode == 0, p.stderr
        p = rp._alembic(db, "check"); assert p.returncode == 0, p.stdout + p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        await c.execute("INSERT INTO account_senders (id,user_id,account_id,kind,sender_hash,label) VALUES ($1,$2,$3,'mail','h','x')", uuid.uuid4(), u, a)
        with pytest.raises(Exception):
            await c.execute("INSERT INTO account_senders (id,user_id,account_id,kind,sender_hash,label) VALUES ($1,$2,$3,'mail','h','y')", uuid.uuid4(), u, a)
        with pytest.raises(Exception):
            await c.execute("INSERT INTO account_senders (id,user_id,account_id,kind,sender_hash,label) VALUES ($1,$2,$3,'fax','z','y')", uuid.uuid4(), u, a)
        await c.execute("DELETE FROM accounts WHERE id=$1", a)
        assert await c.fetchval("SELECT count(*) FROM account_senders") == 0  # goes with the account
        await c.close()
        p = rp._alembic(db, "downgrade", "0022"); assert p.returncode == 0, p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        assert await c.fetchval("SELECT count(*) FROM information_schema.tables WHERE table_name='account_senders'") == 0
        assert await c.fetchval("SELECT count(*) FROM information_schema.columns WHERE column_name='via_sender'") == 0
        await c.close()
        p = rp._alembic(db, "upgrade", "head"); assert p.returncode == 0, p.stderr
        p = rp._alembic(db, "downgrade", "base"); assert p.returncode == 0, p.stderr
    finally:
        await rp._scratch_db(create=False)
