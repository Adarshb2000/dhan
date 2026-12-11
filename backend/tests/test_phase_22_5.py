"""Phase 22.5: trusted senders (learn per sender, auto-add, approve all model reads)."""

import json
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai import service as ai_service
from app.ai.llm.mock_provider import MockProvider
from app.ai.worker_main import run_once
from app.config import settings
from app.models import AITask, Transaction, TransferSuggestion, TrustedSender
from app.trusted import service as trusted
from tests.test_phase_16_2 import make_account, other_user

RECEIVED = "2025-12-05T10:00:00+00:00"
CREDIT = {"amount": "500.00", "type": "credit", "last_four_digits": "5678", "merchant": "Self", "date": "2025-12-05", "currency": "INR"}
DEBIT = {"amount": "500.00", "type": "debit", "last_four_digits": "1234", "merchant": "Self", "date": "2025-12-05", "currency": "INR"}
ADDRESS = "Alerts@Bank.Example"


@pytest.fixture(autouse=True)
def _secrets_key(monkeypatch):
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def acct(client, user_auth):
    return await make_account(client, user_auth["headers"], name="HDFC Savings", last_four_digits="1234", opening_balance="1000.00")


def uid(user_auth) -> uuid.UUID:
    return uuid.UUID(user_auth["user"]["id"])


def llm_for(n: int, **over) -> dict:
    body = {"amount": f"{100 + n}.00", "type": "debit", "last_four_digits": "1234", "merchant": f"Shop{n}", "date": "2025-12-05", "currency": "INR"}
    return {f"ref{n}x": {**body, **over}}


async def send_sms(maker, user_auth, n, sender="VM-HDFCBK", user_id=None, **over) -> uuid.UUID:
    """A message only the model can read, one distinct amount per n."""
    raw = {"sender": sender, "body": f"Hello, a payment was made, ref{n}x", "received_at": RECEIVED}
    async with maker() as s:
        task = AITask(user_id=user_id or uid(user_auth), type="sms", status="queued", raw_input=json.dumps(raw))
        s.add(task)
        await s.commit()
        task_id = task.id
    await drain(maker, MockProvider(llm_for(n, **over)))
    return task_id


async def send_mail(maker, user_auth, n, sender=ADDRESS, dkim=True, **over) -> uuid.UUID:
    """A mail only the model can read. ``dkim``: the ingest found a valid signature aligned with the From domain."""
    raw = {"from": f"Bank Alerts <{sender}>", "subject": "Alert", "body": f"Hello, a payment was made, ref{n}x", "attachments": []}
    if dkim:
        raw.update(dkim_aligned=True, dkim_d=sender.rpartition("@")[2].lower())
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type="email", status="queued", raw_input=json.dumps(raw))
        s.add(task)
        await s.commit()
        task_id = task.id
    await drain(maker, MockProvider(llm_for(n, **over)))
    return task_id


async def drain(maker, llm):
    while await run_once(maker, "w1", llm):
        pass


async def task_of(maker, task_id) -> AITask:
    async with maker() as s:
        return (await s.execute(select(AITask).where(AITask.id == task_id))).scalar_one()


async def tx_of(maker, task_id) -> Transaction:
    async with maker() as s:
        return (await s.execute(select(Transaction).where(Transaction.ai_task_id == task_id))).scalar_one()


async def rows(maker) -> list[TrustedSender]:
    async with maker() as s:
        return list((await s.execute(select(TrustedSender).order_by(TrustedSender.label))).scalars())


def H(user_auth):
    return user_auth["headers"]


async def approve(client, user_auth, tx_id):
    resp = await client.post(f"/review/transactions/{tx_id}/approve", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    return resp.json()


async def make_trusted(maker, user_id, sender: trusted.Sender, approvals=5):
    async with maker() as s:
        s.add(TrustedSender(user_id=user_id, kind=sender.kind, sender_hash=sender.hash, label=sender.label, clean_approvals=approvals, trusted=True))
        await s.commit()


async def approve_n(client, maker, user_auth, count, start=0, **kw):
    ids = []
    for n in range(start, start + count):
        task_id = await send_sms(maker, user_auth, n, **kw)
        tx = await tx_of(maker, task_id)
        assert tx.status == "pending_review"
        await approve(client, user_auth, tx.id)
        ids.append(task_id)
    return ids


# ------------------------------------------------------------------ keys


def test_sms_ids_need_an_operator_prefix_and_key_on_the_six_character_header():
    assert trusted.normalise_sms_id("VM-HDFCBK") == "HDFCBK"
    assert trusted.normalise_sms_id("jd-hdfcbk") == "HDFCBK"
    assert trusted.normalise_sms_id("  ax-icicib  ") == "ICICIB"
    for suffix in ("S", "T", "P", "G"):
        assert trusted.normalise_sms_id(f"VM-HDFCBK-{suffix}") == "HDFCBK"
    # anyone can send these: they never count
    for bad in ("HDFCBK", "+919876543210", "919876543210", "VM-HDFC", "VM-HDFCBKX", "VMHDFCBK", "VM-HDFCBK-SS", "", None):
        assert trusted.normalise_sms_id(bad) is None and trusted.sms_sender(bad) is None, bad
    assert trusted.sms_sender("VM-HDFCBK") == trusted.sms_sender("AX-hdfcbk-S")
    assert trusted.sms_sender("VM-HDFCBK") != trusted.sms_sender("VM-ICICIB")
    assert trusted.sms_sender("VM-HDFCBK").label == "HDFCBK"


def test_mail_sender_is_a_keyed_hash_labelled_by_domain():
    one = trusted.mail_sender(f"Bank <{ADDRESS}>")
    assert one is not None and one.kind == "mail" and one.label == "bank.example"
    assert len(one.hash) == 64 and "alerts" not in one.hash
    assert one == trusted.mail_sender("alerts@bank.example")  # case and display name do not matter
    assert one != trusted.mail_sender("other@bank.example")
    assert trusted.mail_sender("not an address") is None and trusted.mail_sender(None) is None
    for webmail in ("me@gmail.com", "me@Googlemail.com", "me@outlook.com", "me@hotmail.com", "me@yahoo.co.in", "me@icloud.com", "me@me.com"):
        assert trusted.mail_sender(webmail) is None, webmail
    assert trusted.mail_sender("me@notgmail.com") is not None


async def test_no_mail_address_is_stored_anywhere(client, user_auth, maker, acct):
    for n in range(5):
        task_id = await send_mail(maker, user_auth, n)
        await approve(client, user_auth, (await tx_of(maker, task_id)).id)
    (row,) = await rows(maker)
    assert row.kind == "mail" and row.label == "bank.example" and row.trusted
    async with maker() as s:
        dump = (await s.execute(text("SELECT row_to_json(t)::text FROM trusted_senders t"))).scalar_one()
        results = (await s.execute(text("SELECT parsed_result::text FROM ai_tasks WHERE type = 'email'"))).scalars().all()
    for blob in [dump, *results]:
        assert "alerts@" not in blob.lower() and "bank alerts" not in blob.lower()


# ------------------------------------------------------------------ learning and booking


async def test_five_clean_approvals_trust_a_sender_and_the_sixth_is_added_automatically(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 4)
    (row,) = await rows(maker)
    assert row.label == "HDFCBK" and row.clean_approvals == 4 and not row.trusted
    await approve_n(client, maker, user_auth, 1, start=4)
    (row,) = await rows(maker)
    assert row.clean_approvals == 5 and row.trusted and row.trusted_at is not None

    sixth = await send_sms(maker, user_auth, 5)
    tx = await tx_of(maker, sixth)
    assert tx.status == "confirmed" and Decimal(str(tx.ai_confidence)) == Decimal("0.95")
    parsed = (await task_of(maker, sixth)).parsed_result
    assert parsed["read_by"] == "model" and parsed["trusted_sender"] is True
    assert parsed["trusted_reason"] == "Added: trusted sender HDFCBK"

    listed = (await client.get("/review/auto-added", headers=H(user_auth))).json()
    assert [i["transaction"]["id"] for i in listed] == [str(tx.id)]
    assert listed[0]["reason"] == "Added: trusted sender HDFCBK" and listed[0]["sender_label"] == "HDFCBK"
    assert (await client.get("/review/count", headers=H(user_auth))).json() == {"pending": 0}


async def test_the_same_sender_with_another_operator_prefix_is_the_same_sender(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 5, sender="VM-HDFCBK")
    task_id = await send_sms(maker, user_auth, 9, sender="JD-HDFCBK")
    assert (await tx_of(maker, task_id)).status == "confirmed"
    other = await send_sms(maker, user_auth, 10, sender="VM-ICICIB")
    assert (await tx_of(maker, other)).status == "pending_review"


async def test_an_edit_before_five_starts_the_count_again(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 3)
    task_id = await send_sms(maker, user_auth, 3)
    tx = await tx_of(maker, task_id)
    resp = await client.post(f"/review/transactions/{tx.id}/edit", json={"description": "Changed"}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    (row,) = await rows(maker)
    assert row.clean_approvals == 0 and not row.trusted


async def test_an_edit_form_sent_back_unchanged_is_a_clean_approval(client, user_auth, maker, acct):
    task_id = await send_sms(maker, user_auth, 1)
    tx = await tx_of(maker, task_id)
    summary = (await client.get("/review/pending", headers=H(user_auth))).json()[0]["transaction"]
    body = {"description": summary["description"], "total_amount": summary["total_amount"], "notes": summary["notes"]}
    assert (await client.post(f"/review/transactions/{tx.id}/edit", json=body, headers=H(user_auth))).status_code == 200
    (row,) = await rows(maker)
    assert row.clean_approvals == 1


async def test_a_rejection_resets_the_count_and_trust(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 5)
    async with maker() as s:  # take the trust off the gate so the next read lands in Review
        await s.execute(text("UPDATE trusted_senders SET trusted = false, clean_approvals = 3"))
        await s.commit()
    task_id = await send_sms(maker, user_auth, 7)
    tx = await tx_of(maker, task_id)
    assert (await client.post(f"/review/transactions/{tx.id}/discard", headers=H(user_auth))).status_code == 200
    (row,) = await rows(maker)
    assert row.clean_approvals == 0 and not row.trusted


async def test_editing_or_deleting_an_auto_added_transaction_revokes_trust(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 5)
    first = await tx_of(maker, await send_sms(maker, user_auth, 5))
    second = await tx_of(maker, await send_sms(maker, user_auth, 6))
    assert first.status == second.status == "confirmed"
    resp = await client.put(f"/transactions/{first.id}", json={"notes": "mine"}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    (row,) = await rows(maker)
    assert not row.trusted and row.clean_approvals == 0
    listed = (await client.get("/review/auto-added", headers=H(user_auth))).json()
    assert [i["transaction"]["id"] for i in listed] == [str(second.id)]  # looked at: it leaves the list

    async with maker() as s:  # trusted again

        await s.execute(text("UPDATE trusted_senders SET trusted = true, clean_approvals = 5"))
        await s.commit()
    assert (await client.delete(f"/transactions/{second.id}", headers=H(user_auth))).status_code in (200, 204)
    assert not (await rows(maker))[0].trusted


async def test_undo_sends_it_back_to_review_and_ends_trust(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 5)
    tx = await tx_of(maker, await send_sms(maker, user_auth, 5))
    resp = await client.post(f"/review/auto-added/{tx.id}/undo", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert resp.json()["transaction"]["status"] == "pending_review"
    assert not (await rows(maker))[0].trusted
    assert (await client.get("/review/auto-added", headers=H(user_auth))).json() == []
    assert (await client.post(f"/review/auto-added/{tx.id}/undo", headers=H(user_auth))).status_code == 409


async def test_a_hand_uploaded_receipt_never_counts(client, user_auth, maker, acct):
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type="receipt", status="completed", raw_input="{}", parsed_result={"read_by": "model", "sender": trusted.sms_sender("VM-HDFCBK").as_dict()})
        s.add(task)
        await s.flush()
        s.add(Transaction(
            user_id=uid(user_auth), date=trusted_now(), description="Store", total_amount=Decimal("50.00"), currency="INR",
            type="expense", source_account_id=uuid.UUID(acct["id"]), status="pending_review", ai_source="receipt",
            ai_confidence=Decimal("0.95"), ai_task_id=task.id,
        ))
        await s.commit()
        tx_id = (await s.execute(select(Transaction.id))).scalar_one()
    await approve(client, user_auth, tx_id)
    assert await rows(maker) == []


def trusted_now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


async def test_a_rule_read_does_not_count(client, user_auth, maker, acct, monkeypatch):
    monkeypatch.setattr(ai_service, "CONFIRM_THRESHOLD", Decimal("1.00"))  # force the 0.99 regex read into Review
    raw = {"sender": "VM-HDFCBK", "body": "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA swiggy@icici (UPI Ref No 123456789012)", "received_at": RECEIVED}
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type="sms", status="queued", raw_input=json.dumps(raw))
        s.add(task)
        await s.commit()
        task_id = task.id
    await drain(maker, MockProvider())
    parsed = (await task_of(maker, task_id)).parsed_result
    assert parsed["source"] == "regex" and parsed["read_by"] is None and "sender" not in parsed
    tx = await tx_of(maker, task_id)
    assert tx.status == "pending_review"
    await approve(client, user_auth, tx.id)
    assert await rows(maker) == []


async def test_another_users_trust_never_applies(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 5)
    headers = await other_user(client)
    me = (await client.get("/auth/me", headers=headers)).json()
    other_id = uuid.UUID(me["id"])
    await make_account(client, headers, name="Other", last_four_digits="1234", opening_balance="10.00")
    task_id = await send_sms(maker, user_auth, 20, user_id=other_id)
    assert (await tx_of(maker, task_id)).status == "pending_review"
    assert (await client.get("/trusted-senders", headers=headers)).json()["senders"] == []


# ------------------------------------------------------------------ trust never bypasses


async def test_trust_never_bypasses_a_duplicate_a_doubt_or_an_ambiguous_account(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 5)
    first = await send_sms(maker, user_auth, 5)
    assert (await tx_of(maker, first)).status == "confirmed"

    again = await send_sms(maker, user_auth, 5)  # the same message again: a copy, no new transaction
    parsed = (await task_of(maker, again)).parsed_result
    assert "duplicate_of" in parsed and "trusted_sender" not in parsed
    async with maker() as s:
        assert len((await s.execute(select(Transaction).where(Transaction.ai_task_id == again))).scalars().all()) == 0

    doubt = await send_sms(maker, user_auth, 6, is_transaction=False)  # the model doubts it, amount and card present
    tx = await tx_of(maker, doubt)
    assert tx.status == "pending_review"
    assert (await task_of(maker, doubt)).parsed_result.get("model_said_not_transaction") is True

    await make_account(client, H(user_auth), name="Twin", last_four_digits="1234", opening_balance="5.00")
    unlinked = await send_sms(maker, user_auth, 7)
    parsed = (await task_of(maker, unlinked)).parsed_result
    assert parsed["unlinked_reason"] == "ambiguous_account_match"
    async with maker() as s:
        assert (await s.execute(select(Transaction).where(Transaction.ai_task_id == unlinked))).first() is None


async def test_an_incomplete_read_is_not_trusted(client, user_auth, maker, acct):
    await make_trusted(maker, uid(user_auth), trusted.sms_sender("VM-HDFCBK"))
    task_id = await send_sms(maker, user_auth, 8, date=None)
    tx = await tx_of(maker, task_id)
    assert tx.status == "pending_review" and Decimal(str(tx.ai_confidence)) < Decimal("0.95")


# ------------------------------------------------------------------ approve all


async def approve_all(client, user_auth, expect=200):
    shown = (await client.get("/review/model-reads", headers=H(user_auth))).json()
    assert shown["count"] == len(shown["ids"])
    resp = await client.post("/review/model-reads/approve", json={"ids": shown["ids"]}, headers=H(user_auth))
    assert resp.status_code == expect, resp.text
    return shown, resp


async def test_approve_all_approves_only_plain_model_reads_and_counts_one_per_sender(client, user_auth, maker, acct):
    plain = [await tx_of(maker, await send_sms(maker, user_auth, n)) for n in range(6)]
    doubt = await tx_of(maker, await send_sms(maker, user_auth, 6, is_transaction=False))
    low = await tx_of(maker, await send_sms(maker, user_auth, 7, date=None))
    shown, resp = await approve_all(client, user_auth)
    assert shown["count"] == 6 and set(shown["ids"]) == {str(t.id) for t in plain}
    assert resp.json() == {"approved": 6}
    async with maker() as s:
        status = {t.id: t.status for t in (await s.execute(select(Transaction))).scalars()}
    assert all(status[t.id] == "confirmed" for t in plain)
    assert status[doubt.id] == "pending_review" and status[low.id] == "pending_review"
    (row,) = await rows(maker)
    assert row.clean_approvals == 1 and not row.trusted  # six approved at once: one approval for the sender
    assert (await client.get("/review/model-reads", headers=H(user_auth))).json() == {"count": 0, "ids": []}
    again = await client.post("/review/model-reads/approve", json={"ids": []}, headers=H(user_auth))
    assert again.json() == {"approved": 0}


async def test_approve_all_refuses_when_the_list_changed(client, user_auth, maker, acct):
    for n in range(3):
        await send_sms(maker, user_auth, n)
    shown = (await client.get("/review/model-reads", headers=H(user_auth))).json()
    await send_sms(maker, user_auth, 9)  # a new message arrives while the sheet is open
    resp = await client.post("/review/model-reads/approve", json={"ids": shown["ids"]}, headers=H(user_auth))
    assert resp.status_code == 409
    resp = await client.post("/review/model-reads/approve", json={"ids": shown["ids"][:2]}, headers=H(user_auth))
    assert resp.status_code == 409
    async with maker() as s:
        assert {t.status for t in (await s.execute(select(Transaction))).scalars()} == {"pending_review"}
    assert await rows(maker) == []


async def test_approve_all_never_touches_another_users_reads(client, user_auth, maker, acct):
    headers = await other_user(client)
    other_id = uuid.UUID((await client.get("/auth/me", headers=headers)).json()["id"])
    await make_account(client, headers, name="Other", last_four_digits="1234", opening_balance="10.00")
    theirs = await tx_of(maker, await send_sms(maker, user_auth, 1, user_id=other_id))
    mine = await tx_of(maker, await send_sms(maker, user_auth, 2))
    shown = (await client.get("/review/model-reads", headers=H(user_auth))).json()
    assert shown["ids"] == [str(mine.id)]
    resp = await client.post("/review/model-reads/approve", json={"ids": [str(mine.id), str(theirs.id)]}, headers=H(user_auth))
    assert resp.status_code == 409  # a foreign id is not in the set
    assert (await client.post("/review/model-reads/approve", json={"ids": [str(mine.id)]}, headers=H(user_auth))).json() == {"approved": 1}
    async with maker() as s:
        status = {t.id: t.status for t in (await s.execute(select(Transaction))).scalars()}
    assert status[mine.id] == "confirmed" and status[theirs.id] == "pending_review"


async def test_approve_all_skips_both_sides_of_a_suggested_transfer(client, user_auth, maker, acct):
    await make_account(client, H(user_auth), name="ICICI", last_four_digits="5678", opening_balance="10.00")
    credit = await send_raw(maker, user_auth, "Hello credit rrcred", {"rrcred": {**CREDIT, "amount": "800.00"}})
    debit = await send_raw(maker, user_auth, "Hello debit rrdeb", {"rrdeb": {**DEBIT, "amount": "800.00"}})
    async with maker() as s:
        assert len((await s.execute(select(TransferSuggestion))).scalars().all()) >= 1
    shown = (await client.get("/review/model-reads", headers=H(user_auth))).json()
    assert shown["count"] == 0, shown  # both sides wait for the user's answer on the transfer card
    assert {(await tx_of(maker, t)).status for t in (credit, debit)} == {"pending_review"}


# ------------------------------------------------------------------ settings


async def test_settings_list_and_stop_trusting(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 5)
    await approve_n(client, maker, user_auth, 2, start=10, sender="VM-ICICIB")
    body = (await client.get("/trusted-senders", headers=H(user_auth))).json()
    assert body["trust_after"] == 5 and "without Review" in body["rule"]
    by = {s["label"]: s for s in body["senders"]}
    assert by["HDFCBK"]["trusted"] and by["HDFCBK"]["clean_approvals"] == 5 and by["HDFCBK"]["trusted_at"]
    assert not by["ICICIB"]["trusted"] and by["ICICIB"]["clean_approvals"] == 2
    assert "hash" not in json.dumps(body)

    resp = await client.post(f"/trusted-senders/{by['HDFCBK']['id']}/stop", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json()["trusted"] is False and resp.json()["clean_approvals"] == 0
    task_id = await send_sms(maker, user_auth, 30)
    assert (await tx_of(maker, task_id)).status == "pending_review"

    other = await other_user(client)
    assert (await client.post(f"/trusted-senders/{by['ICICIB']['id']}/stop", headers=other)).status_code == 404


# ------------------------------------------------------------------ SMS headers


async def test_a_bare_or_phone_sender_never_counts_and_is_never_stored(client, user_auth, maker, acct):
    for n, sender in enumerate(("HDFCBK", "+919876543210", "HDFCBK", "919876543210", "HDFCBK", "HDFCBK")):
        task_id = await send_sms(maker, user_auth, n, sender=sender)
        parsed = (await task_of(maker, task_id)).parsed_result
        assert "sender" not in parsed
        tx = await tx_of(maker, task_id)
        assert tx.status == "pending_review"
        await approve(client, user_auth, tx.id)
    assert await rows(maker) == []


async def test_a_spoofed_bare_id_does_not_inherit_a_prefixed_senders_trust(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 5, sender="VM-HDFCBK")
    spoof = await send_sms(maker, user_auth, 40, sender="HDFCBK")
    assert (await tx_of(maker, spoof)).status == "pending_review"
    real = await send_sms(maker, user_auth, 41, sender="AX-HDFCBK-S")
    assert (await tx_of(maker, real)).status == "confirmed"


# ------------------------------------------------------------------ DKIM


def raw_mail(from_="Bank <alerts@bank.example>", signature_d=None, extra=()):
    lines = [f"From: {from_}", "To: me@example.org", "Subject: Alert", "Message-ID: <x@bank.example>", *extra]
    if signature_d:
        lines.append(f"DKIM-Signature: v=1; a=rsa-sha256; d={signature_d}; s=sel; h=from:to:subject; bh=abc=; b=def=")
    return ("\r\n".join(lines) + "\r\n\r\nbody\r\n").encode()


@pytest.fixture
def dns(monkeypatch):
    """No DNS: ``result`` says whether a signature checks out; ``calls`` counts the lookups."""
    from app.mail import dkim_check

    state = {"result": True, "calls": 0}

    def fake(raw, index):
        state["calls"] += 1
        if isinstance(state["result"], Exception):
            raise state["result"]
        return state["result"]

    monkeypatch.setattr(dkim_check, "_verify_one", fake)
    return state


async def test_dkim_aligned_signature_counts(dns):
    from app.mail import dkim_check

    assert await dkim_check.aligned_domain(raw_mail(signature_d="bank.example"), "Bank <alerts@bank.example>") == "bank.example"
    # a parent domain signs for its subdomain
    assert await dkim_check.aligned_domain(raw_mail(signature_d="bank.example"), "x@mail.bank.example") == "bank.example"


async def test_dkim_unsigned_mismatched_failed_or_faked_does_not_count(dns):
    from app.mail import dkim_check

    from_ = "Bank <alerts@bank.example>"
    assert await dkim_check.aligned_domain(raw_mail(), from_) is None  # unsigned
    assert await dkim_check.aligned_domain(raw_mail(signature_d="evil.example"), from_) is None  # another domain signed it
    assert await dkim_check.aligned_domain(raw_mail(signature_d="ank.example"), from_) is None  # a suffix is not a parent
    assert await dkim_check.aligned_domain(raw_mail(signature_d="mail.bank.example"), from_) is None  # a child is not a parent
    fake = raw_mail(extra=("Authentication-Results: mx.example; dkim=pass header.d=bank.example; spf=pass",))
    assert await dkim_check.aligned_domain(fake, from_) is None  # a header the sender wrote proves nothing
    assert dns["calls"] == 0  # none of these was even looked up
    for h in ("from:to:date", "to:subject", "subject:to"):  # a signature that leaves From or Subject unsigned
        calls = dns["calls"]
        lines = [f"From: {from_}", "To: me@example.org", "Subject: Alert", f"DKIM-Signature: v=1; d=bank.example; s=sel; h={h}; bh=a=; b=b="]
        assert await dkim_check.aligned_domain(("\r\n".join(lines) + "\r\n\r\nbody\r\n").encode(), from_) is None
        assert dns["calls"] == calls
    dns["result"] = False  # signature present but does not verify
    assert await dkim_check.aligned_domain(raw_mail(signature_d="bank.example"), from_) is None
    dns["result"] = TimeoutError("dns")  # a DNS failure is "not verified"
    assert await dkim_check.aligned_domain(raw_mail(signature_d="bank.example"), from_) is None
    dns["result"] = True
    assert await dkim_check.aligned_domain(raw_mail(from_="me@gmail.com", signature_d="gmail.com"), "me@gmail.com") is None  # webmail


async def test_ingest_records_the_dkim_verdict_in_the_task_and_only_aligned_mail_has_a_sender(client, session, maker, dns, monkeypatch, tmp_path):
    from app.mail import service as mail_service
    from tests.test_phase_12_1 import make_mail
    from tests.test_phase_16_4 import new_user

    monkeypatch.setattr(settings, "mail_domain", "paisa.example")
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    u = await new_user(client, session, username="dkimuser")
    plain = make_mail(to=u["address"], from_="HDFC <alerts@hdfcbank.net>")
    signed = b"DKIM-Signature: v=1; a=rsa-sha256; d=hdfcbank.net; s=sel; h=from:subject; bh=abc=; b=def=\r\n" + plain
    unsigned = make_mail(to=u["address"], from_="HDFC <alerts@hdfcbank.net>")  # another Message-ID
    for raw in (signed, unsigned):
        async with maker() as s:
            await mail_service.ingest_raw(s, u["address"], raw, source="smtp")
    async with maker() as s:
        tasks = list((await s.execute(select(AITask).where(AITask.type == "email").order_by(AITask.created_at))).scalars())
    payloads = [ai_service.load_raw_input(t.raw_input) for t in tasks]
    assert [p["dkim_aligned"] for p in payloads] == [True, False]
    assert payloads[0]["dkim_d"] == "hdfcbank.net" and "dkim_d" not in payloads[1]
    assert trusted.sender_of("email", payloads[0]).label == "hdfcbank.net"
    assert trusted.sender_of("email", payloads[1]) is None
    assert trusted.sender_of("email", {"from": "alerts@hdfcbank.net"}) is None  # a payload that never went through ingest


async def test_mail_without_an_aligned_signature_does_not_count_and_is_not_auto_added(client, user_auth, maker, acct):
    for n in range(6):
        task_id = await send_mail(maker, user_auth, n, dkim=False)
        assert "sender" not in (await task_of(maker, task_id)).parsed_result
        tx = await tx_of(maker, task_id)
        assert tx.status == "pending_review"
        await approve(client, user_auth, tx.id)
    assert await rows(maker) == []
    # signed mail from the same address learns; a later unsigned (forged) one is not auto-added although it is trusted
    for n in range(10, 15):
        task_id = await send_mail(maker, user_auth, n)
        await approve(client, user_auth, (await tx_of(maker, task_id)).id)
    (row,) = await rows(maker)
    assert row.trusted
    forged = await send_mail(maker, user_auth, 20, dkim=False)
    assert (await tx_of(maker, forged)).status == "pending_review"
    genuine = await send_mail(maker, user_auth, 21)
    assert (await tx_of(maker, genuine)).status == "confirmed"


async def test_a_webmail_sender_is_never_trusted(client, user_auth, maker, acct):
    for n in range(6):
        task_id = await send_mail(maker, user_auth, n, sender="me@gmail.com")
        tx = await tx_of(maker, task_id)
        assert tx.status == "pending_review"
        await approve(client, user_auth, tx.id)
    assert await rows(maker) == []


async def test_the_rule_text_says_what_email_needs(client, user_auth):
    rule = (await client.get("/trusted-senders", headers=H(user_auth))).json()["rule"]
    assert "signature" in rule and "VM-HDFCBK" in rule


# ------------------------------------------------------------------ transfers, FD, auto-pair


async def send_raw(maker, user_auth, body, llm, sender="VM-HDFCBK"):
    raw = {"sender": sender, "body": body, "received_at": RECEIVED}
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type="sms", status="queued", raw_input=json.dumps(raw))
        s.add(task)
        await s.commit()
        task_id = task.id
    await drain(maker, MockProvider(llm))
    return task_id


async def test_a_trusted_read_with_a_possible_transfer_goes_to_review_without_the_marker(client, user_auth, maker, acct):
    await make_account(client, H(user_auth), name="ICICI", last_four_digits="5678", opening_balance="10.00")
    await make_trusted(maker, uid(user_auth), trusted.sms_sender("VM-HDFCBK"))
    credit = await send_raw(maker, user_auth, "Hello credit yycred", {"yycred": {**CREDIT, "amount": "700.00"}})
    debit = await send_raw(maker, user_auth, "Hello debit yydeb", {"yydeb": {**DEBIT, "amount": "700.00"}})
    assert (await tx_of(maker, credit)).status == "confirmed"  # nothing to pair it with yet
    tx = await tx_of(maker, debit)
    parsed = (await task_of(maker, debit)).parsed_result
    assert tx.status == "pending_review"
    assert parsed.get("possible_transfer_of") and "trusted_sender" not in parsed and "trusted_reason" not in parsed
    listed = (await client.get("/review/auto-added", headers=H(user_auth))).json()
    assert str(tx.id) not in [i["transaction"]["id"] for i in listed]


async def test_two_trusted_reads_sharing_a_upi_ref_pair_automatically_and_cannot_be_sent_back(client, user_auth, maker, acct):
    await make_account(client, H(user_auth), name="ICICI", last_four_digits="5678", opening_balance="10.00")
    await make_trusted(maker, uid(user_auth), trusted.sms_sender("VM-HDFCBK"))
    await send_raw(maker, user_auth, "Hello credit zzcred UPI Ref No 512345678901", {"zzcred": CREDIT})
    debit = await send_raw(maker, user_auth, "Hello debit zzdeb UPI Ref No 512345678901", {"zzdeb": DEBIT})
    assert (await task_of(maker, debit)).parsed_result.get("transfer_pair")
    listed = (await client.get("/review/auto-added", headers=H(user_auth))).json()
    paired = [i for i in listed if i["transaction"]["type"] == "transfer"]
    assert paired, listed
    for item in paired:
        assert item["can_undo"] is False and "pairing" in item["note"]
        resp = await client.post(f"/review/auto-added/{item['transaction']['id']}/undo", headers=H(user_auth))
        assert resp.status_code == 409 and "pairing" in resp.json()["detail"]
    async with maker() as s:
        assert {t.status for t in (await s.execute(select(Transaction))).scalars() if t.type == "transfer"} == {"confirmed"}


async def test_an_fd_advice_mail_from_a_trusted_sender_still_goes_the_fd_route(client, user_auth, maker, acct):
    from tests.test_phase_19_2 import MAIL_BODY, fds

    await make_trusted(maker, uid(user_auth), trusted.mail_sender("alerts@hdfcbank.net"))
    raw = {"from": "alerts@hdfcbank.net", "subject": "Your Fixed Deposit is opened", "body": MAIL_BODY, "attachments": [], "dkim_aligned": True, "dkim_d": "hdfcbank.net"}
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type="email", status="queued", raw_input=json.dumps(raw))
        s.add(task)
        await s.commit()
        task_id = task.id
    await drain(maker, MockProvider())
    assert len(await fds(maker)) == 1
    parsed = (await task_of(maker, task_id)).parsed_result
    assert parsed.get("deposit") and "trusted_sender" not in parsed
    async with maker() as s:
        assert (await s.execute(select(Transaction).where(Transaction.type == "expense"))).first() is None


# ------------------------------------------------------------------ counting gaps


async def test_deleting_a_pending_model_read_resets_the_count(client, user_auth, maker, acct):
    await approve_n(client, maker, user_auth, 3)
    tx = await tx_of(maker, await send_sms(maker, user_auth, 3))
    assert (await client.delete(f"/transactions/{tx.id}", headers=H(user_auth))).status_code == 204
    (row,) = await rows(maker)
    assert row.clean_approvals == 0 and not row.trusted


async def retrust(maker):
    async with maker() as s:
        await s.execute(text("UPDATE trusted_senders SET trusted = true, clean_approvals = 5"))
        await s.commit()


async def test_adding_or_removing_a_tag_on_an_auto_added_transaction_revokes_trust(client, user_auth, maker, acct):
    tag = (await client.post("/tags", json={"name": "t1", "color": "#112233"}, headers=H(user_auth))).json()
    await approve_n(client, maker, user_auth, 5)
    first = await tx_of(maker, await send_sms(maker, user_auth, 5))
    assert first.status == "confirmed"
    resp = await client.post(f"/transactions/{first.id}/tags", json={"tag_ids": [tag["id"]]}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert not (await rows(maker))[0].trusted
    assert (await client.get("/review/auto-added", headers=H(user_auth))).json() == []  # looked at: off the list

    await retrust(maker)
    second = await tx_of(maker, await send_sms(maker, user_auth, 6))
    assert second.status == "confirmed"
    async with maker() as s:  # a tag it already carries, so the removal itself is what is tested
        await s.execute(text("INSERT INTO transaction_tags (transaction_id, tag_id) VALUES (:t, :g)"), {"t": second.id, "g": uuid.UUID(tag["id"])})
        await s.commit()
    assert (await client.delete(f"/transactions/{second.id}/tags/{tag['id']}", headers=H(user_auth))).status_code == 204
    assert not (await rows(maker))[0].trusted


async def test_an_edit_that_only_changes_the_exchange_rate_is_not_clean(client, user_auth, maker, acct):
    tx = await tx_of(maker, await send_sms(maker, user_auth, 1))
    async with maker() as s:
        await s.execute(text("UPDATE transactions SET currency = 'USD', exchange_rate = 80 WHERE id = :i"), {"i": tx.id})
        await s.commit()
    resp = await client.post(f"/review/transactions/{tx.id}/edit", json={"exchange_rate": "82"}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    (row,) = await rows(maker)
    assert row.clean_approvals == 0


# ------------------------------------------------------------------ DKIM with the real library (only DNS is stood in)


@pytest.fixture
def real_dkim(monkeypatch):
    """A real RSA key; the key record is served by a stand-in for the DNS lookup. dkimpy itself runs unmocked."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.mail import dkim_check

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    record = b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)
    lookups: list[bytes] = []

    def fake_lookup(name, timeout=5):
        lookups.append(name)
        return record if name.rstrip(b".") == b"sel._domainkey.bank.example" else None

    monkeypatch.setattr(dkim_check, "_lookup_txt", fake_lookup)
    dkim_check.clear_cache()
    yield type("Real", (), {"private": private, "lookups": lookups})
    dkim_check.clear_cache()


def signed_mail(real, *, to="x@paisa.example", frm="alerts@bank.example", subject="Alert", body="INR 100 debited from a/c XX1234\r\n", headers=None, length=False, d=b"bank.example"):
    import dkim

    msg = (
        f"From: Bank <{frm}>\r\nTo: {to}\r\nSubject: {subject}\r\nDate: Fri, 05 Dec 2025 10:00:00 +0000\r\n"
        f"Message-ID: <a1@bank.example>\r\n\r\n{body}"
    ).encode()
    signature = dkim.sign(msg, b"sel", d, real.private, include_headers=headers or [b"from", b"to", b"subject", b"date", b"message-id"], length=length)
    return signature + msg


async def aligned(raw):
    from app.mail import dkim_check, parsing

    return await dkim_check.aligned_domain(raw, parsing.parse_mail(raw, 10_000_000).from_)


async def test_real_dkim_clean_aligned_mail_counts_and_tampering_does_not(real_dkim):
    good = signed_mail(real_dkim)
    assert await aligned(good) == "bank.example"
    assert await aligned(good.replace(b"INR 100", b"INR 900")) is None  # body changed after signing
    assert await aligned(good.replace(b"Subject: Alert", b"Subject: Alrt!")) is None  # a signed header changed
    assert await aligned(signed_mail(real_dkim, d=b"evil.example")) is None  # another domain
    assert await aligned(signed_mail(real_dkim, frm="alerts@mail.bank.example")) == "bank.example"  # parent signs for a child


async def test_real_dkim_a_prepended_second_subject_or_from_is_not_verified(real_dkim):
    news = signed_mail(real_dkim, subject="Our newsletter", body="Hello customer, read our offers\r\n")
    assert await aligned(news) == "bank.example"  # the genuine mail passes on its own
    i = news.index(b"From:")
    fake_subject = news[:i] + b"Subject: INR 49,999 debited from A/c XX1234 at AMAZON\r\n" + news[i:]
    assert await aligned(fake_subject) is None  # the signature still checks, but the parser would read the forged subject
    fake_from = news[:i] + b"From: Bank <alerts@bank.example>\r\n" + news[i:]
    assert await aligned(fake_from) is None


async def test_real_dkim_a_signature_that_does_not_cover_the_subject_is_not_verified(real_dkim):
    unsigned_subject = signed_mail(real_dkim, headers=[b"from", b"to", b"date", b"message-id"])
    assert await aligned(unsigned_subject) is None
    swapped = unsigned_subject.replace(b"Subject: Alert", b"Subject: INR 49,999 debited A/c XX1234", 1)
    assert await aligned(swapped) is None


async def test_real_dkim_a_body_length_tag_is_not_verified(real_dkim):
    msg = signed_mail(real_dkim, length=True, body="INR 100 debited\r\n")
    assert b"l=" in msg.split(b"\r\n\r\n")[0]
    assert await aligned(msg) is None
    assert await aligned(msg + b"Actually INR 49,999 debited from A/c XX1234\r\n") is None


async def test_real_dkim_key_lookups_are_cached_including_misses(real_dkim):
    from app.mail import dkim_check

    for _ in range(3):
        assert await aligned(signed_mail(real_dkim)) == "bank.example"
    assert len(real_dkim.lookups) == 1  # one lookup for three mails
    for _ in range(3):
        assert await aligned(signed_mail(real_dkim, frm="a@other.example", d=b"other.example")) is None
    assert len(real_dkim.lookups) == 2  # the miss was looked up once, then remembered
    dkim_check.clear_cache()
    assert await aligned(signed_mail(real_dkim)) == "bank.example"
    assert len(real_dkim.lookups) == 3


async def test_live_mail_is_verified_and_imported_mail_never_is(client, session, maker, real_dkim, monkeypatch, tmp_path):
    from app.mail import service as mail_service
    from tests.test_phase_16_4 import new_user

    monkeypatch.setattr(settings, "mail_domain", "paisa.example")
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    u = await new_user(client, session, username="importer")
    live = signed_mail(real_dkim, to=u["address"])
    imported = signed_mail(real_dkim, to=u["address"], subject="Old alert").replace(b"<a1@bank", b"<a2@bank")
    async with maker() as s:
        await mail_service.ingest_raw(s, u["address"], live, source="smtp")
    assert len(real_dkim.lookups) == 1
    async with maker() as s:
        recipient = await mail_service.resolve_recipient(s, u["address"])
        await mail_service.store_raw(s, recipient, imported, source="import", use_message_date=True)
    assert len(real_dkim.lookups) == 1  # no lookup for an import
    async with maker() as s:
        tasks = list((await s.execute(select(AITask).where(AITask.type == "email"))).scalars())
    payloads = [ai_service.load_raw_input(t.raw_input) for t in tasks]
    assert len(payloads) == 2
    live_p = next(p for p in payloads if p["subject"] != "Old alert")
    import_p = next(p for p in payloads if p["subject"] == "Old alert")
    assert live_p["dkim_aligned"] is True and import_p["dkim_aligned"] is False and "dkim_d" not in import_p
    assert trusted.sender_of("email", import_p) is None and trusted.sender_of("email", live_p) is not None
