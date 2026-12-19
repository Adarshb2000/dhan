"""Phase 22.18 - a mail or SMS booked from Review runs the duplicate check; assign many Needs account items.

Made-up names and ids only."""

import uuid
from decimal import Decimal

import pytest_asyncio
from sqlalchemy import func, select

from app.models import AccountSender, AITask, Transaction, TransactionEvidence
from tests.test_phase_16_2 import make_account
from tests.test_phase_18_1 import _secrets_key, card, drain, maker, sms, task_of, uid  # noqa: F401
from tests.test_review import register_other

D = Decimal
GROUP = {"kind": "mail", "hash": "a" * 64, "label": "wallet-pay.example"}
GROUP_KEY = f"mail:{'a' * 64}"


def H(user_auth):
    return user_auth["headers"]


@pytest_asyncio.fixture
async def wallet(client, user_auth):
    return await make_account(client, H(user_auth), type="wallet", name="Pay Wallet", opening_balance="5000.00")


async def unl(maker, user_auth, *, amount="109.95", clock="17:02:16", merchant="Corner Cafe", group=GROUP, task_type="email", **extra) -> str:
    parsed = {
        "amount": amount, "type": "debit", "merchant": merchant, "date": "2026-12-02", "currency": "INR",
        "time": clock, "time_precision": "second", "unlinked_reason": "no_account_match", "confidence": 0.9, "source": "llm",
        **({"sender_group": group} if group else {}), **extra,
    }
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type=task_type, status="completed", confidence=D("0.9"), parsed_result=parsed)
        s.add(task)
        await s.commit()
        return str(task.id)


async def assign(client, user_auth, account_id, ids, group=None, headers=None):
    body = {"account_id": account_id, "task_ids": ids}
    if group:
        body["from_sender_group"] = group
    return await client.post("/review/assign-many", json=body, headers=headers or H(user_auth))


async def evidence_of(maker, task_id):
    async with maker() as s:
        return list((await s.execute(select(TransactionEvidence).where(TransactionEvidence.task_id == uuid.UUID(task_id)))).scalars())


async def tx_of(maker, task_id) -> Transaction:
    async with maker() as s:
        return (await s.execute(select(Transaction).where(Transaction.ai_task_id == uuid.UUID(task_id)))).scalar_one()


async def create(client, user_auth, task_id, account_id):
    resp = await client.post(f"/review/tasks/{task_id}/create", json={"account_id": account_id}, headers=H(user_auth))
    assert resp.status_code == 201, resp.text
    return resp.json()


# ------------------------------------------------------------------ single Create runs the duplicate check


async def test_single_create_flags_a_twin_on_the_same_account(client, user_auth, maker, wallet):
    zomato = await unl(maker, user_auth, clock="17:02:16", merchant="Zomato")
    pay = await unl(maker, user_auth, clock="17:05:16", merchant="Corner Cafe")  # three minutes later, same amount
    first = await create(client, user_auth, zomato, wallet["id"])
    assert first["possible_duplicate"] is False
    second = await create(client, user_auth, pay, wallet["id"])
    assert second["possible_duplicate"] is True
    tx = await tx_of(maker, pay)
    assert tx.status == "pending_review"
    (ev,) = await evidence_of(maker, pay)
    assert ev.link == "primary" and ev.possible_of == uuid.UUID(first["transaction"]["id"]) and ev.time_precision == "second"
    items = (await client.get("/review/pending", headers=H(user_auth))).json()
    assert [i["kind"] for i in items if i["kind"] == "possible_duplicate"] == ["possible_duplicate"]


async def test_single_create_of_an_unrelated_read_stays_booked_with_evidence(client, user_auth, maker, wallet):
    one = await unl(maker, user_auth, amount="109.95")
    two = await unl(maker, user_auth, amount="40.00", clock="17:03:00")
    await create(client, user_auth, one, wallet["id"])
    assert (await create(client, user_auth, two, wallet["id"]))["possible_duplicate"] is False
    assert (await tx_of(maker, two)).status == "confirmed"
    (ev,) = await evidence_of(maker, two)
    assert ev.possible_of is None and ev.kind == "email" and ev.account_id == uuid.UUID(wallet["id"])


async def test_an_exact_duplicate_is_booked_and_flagged_not_merged(client, user_auth, maker, wallet):
    one = await unl(maker, user_auth, rrn="123456789012", clock="17:02:00", time_precision="minute")
    # (a message: two mails with one reference are one purchase, and booked together, since 22.27)
    two = await unl(maker, user_auth, rrn="123456789012", clock="18:30:00", time_precision="minute", task_type="sms")
    await create(client, user_auth, one, wallet["id"])
    resp = await create(client, user_auth, two, wallet["id"])
    assert resp["possible_duplicate"] is True and resp["transaction"] is not None
    assert (await tx_of(maker, two)).status == "pending_review"
    (ev,) = await evidence_of(maker, two)
    assert ev.link == "primary" and ev.possible_of is not None and ev.rrn is None  # the key stays with the first
    async with maker() as s:
        copies = (await s.execute(select(func.count()).select_from(TransactionEvidence).where(TransactionEvidence.link == "duplicate"))).scalar_one()
    assert copies == 0


# ------------------------------------------------------------------ assign many


async def test_assign_many_books_and_flags_twins(client, user_auth, maker, wallet):
    a = await unl(maker, user_auth, amount="10.00", clock="10:00:00")
    b = await unl(maker, user_auth, amount="20.00", clock="10:00:00")
    c = await unl(maker, user_auth, amount="20.00", clock="10:04:00")  # twin of b
    resp = await assign(client, user_auth, wallet["id"], [a, b, c])
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["booked"] == 3 and data["flagged"] == 1 and data["failed"] == []
    assert data["flagged_ids"] == [c] and data["account_name"] == "Pay Wallet"
    assert (await tx_of(maker, a)).status == "confirmed" and (await tx_of(maker, c)).status == "pending_review"


async def test_from_a_sender_group_a_card_debit_the_same_day_is_flagged(client, user_auth, maker, wallet, card):
    # the card debit: 17:10:00 IST on the card
    await sms(maker, user_auth, "Spent Rs.109.95 On HDFC Bank Card 4321 At CORNER CAFE On 2026-12-02:17:10:00", received="2026-12-02T11:40:00+00:00")
    await drain(maker)
    # Phase 22.19: the whole Indian day, not 15 minutes (a pair within 10 minutes would merge by itself instead)
    near = await unl(maker, user_auth, clock="17:25:16")
    resp = await assign(client, user_auth, wallet["id"], [near], group=GROUP_KEY)
    assert resp.json()["flagged_ids"] == [near], resp.text
    assert [e.via_sender for e in await evidence_of(maker, near)] == [True]
    plain = await unl(maker, user_auth, clock="17:28:00", group=None)
    # without a sender group the owner has said nothing about the sender: no cross-account comparison
    resp = await assign(client, user_auth, wallet["id"], [plain])
    assert resp.json()["flagged"] == 1  # a twin of `near` on the same account, but...
    ev = (await evidence_of(maker, plain))[0]
    assert ev.via_sender is False


async def test_a_card_debit_on_another_day_is_not_flagged(client, user_auth, maker, wallet, card):
    await sms(maker, user_auth, "Spent Rs.109.95 On HDFC Bank Card 4321 At CORNER CAFE On 2026-12-02:17:10:00", received="2026-12-02T11:40:00+00:00")
    await drain(maker)
    far = await unl(maker, user_auth, clock="17:02:00", date="2026-12-03")  # the next day
    data = (await assign(client, user_auth, wallet["id"], [far], group=GROUP_KEY)).json()
    assert data["booked"] == 1 and data["flagged"] == 0, data
    assert (await tx_of(maker, far)).status == "confirmed"


async def test_without_a_sender_group_the_card_debit_is_not_compared(client, user_auth, maker, wallet, card):
    await sms(maker, user_auth, "Spent Rs.109.95 On HDFC Bank Card 4321 At CORNER CAFE On 2026-12-02:17:10:00", received="2026-12-02T11:40:00+00:00")
    await drain(maker)
    task = await unl(maker, user_auth, clock="17:02:16")
    data = (await assign(client, user_auth, wallet["id"], [task])).json()
    assert data["booked"] == 1 and data["flagged"] == 0, data
    assert [e.via_sender for e in await evidence_of(maker, task)] == [False]


async def test_refusals(client, user_auth, maker, wallet):
    other = await register_other(client)
    foreign_acct = await make_account(client, other, type="wallet", name="Theirs")
    foreign_task = await unl(maker, user_auth)
    # a foreign account is not found
    assert (await assign(client, user_auth, foreign_acct["id"], [foreign_task])).status_code == 404
    # accounts that cannot hold a sender's money
    for kind in ("cash", "deposit", "brokerage"):  # splits has no create endpoint; LINKABLE refuses it too
        made = await client.post("/accounts", json={"name": f"A {kind}", "type": kind, "currency": "INR"}, headers=H(user_auth))
        assert made.status_code == 201, made.text
        resp = await assign(client, user_auth, made.json()["id"], [foreign_task])
        assert resp.status_code == 422, (kind, resp.text)
    # more than 500
    assert (await assign(client, user_auth, wallet["id"], [str(uuid.uuid4()) for _ in range(501)])).status_code == 422
    # another user's task is not theirs to book; a dismissed, a booked and a receipt item are refused
    resp = await assign(client, user_auth, (await make_account(client, other, type="wallet", name="O wallet"))["id"], [foreign_task], headers=other)
    assert resp.status_code == 200 and resp.json()["booked"] == 0 and resp.json()["failed"][0]["reason"] == "Task not found"
    mine_booked = await unl(maker, user_auth)
    await create(client, user_auth, mine_booked, wallet["id"])
    dismissed = await unl(maker, user_auth, dismissed=True)
    receipt = await unl(maker, user_auth, task_type="receipt")
    resp = await assign(client, user_auth, wallet["id"], [mine_booked, dismissed, receipt, str(uuid.uuid4())])
    data = resp.json()
    assert data["booked"] == 0 and len(data["failed"]) == 4
    assert (await task_of(maker, uuid.UUID(foreign_task))).linked_transaction_id is None


async def test_one_bad_item_does_not_undo_the_others(client, user_auth, maker, wallet):
    ok1 = await unl(maker, user_auth, amount="11.00")
    bad = await unl(maker, user_auth, amount=None)  # nothing to book
    ok2 = await unl(maker, user_auth, amount="12.00")
    resp = await assign(client, user_auth, wallet["id"], [ok1, bad, ok2])
    data = resp.json()
    assert data["booked"] == 2 and [f["task_id"] for f in data["failed"]] == [bad]
    assert data["failed"][0]["reason"] == "An amount is required"
    assert (await tx_of(maker, ok1)).status == "confirmed" and (await tx_of(maker, ok2)).status == "confirmed"
    assert (await task_of(maker, uuid.UUID(bad))).linked_transaction_id is None


async def test_a_group_filter_refuses_items_of_another_sender_and_no_link_is_made(client, user_auth, maker, wallet):
    mine = await unl(maker, user_auth)
    stranger = await unl(maker, user_auth, group={"kind": "mail", "hash": "b" * 64, "label": "other.example"}, amount="5.00")
    data = (await assign(client, user_auth, wallet["id"], [mine, stranger], group=GROUP_KEY)).json()
    assert data["booked"] == 1 and data["failed"][0]["reason"] == "Not from that sender"
    async with maker() as s:
        links = (await s.execute(select(func.count()).select_from(AccountSender))).scalar_one()
    assert links == 0


# ------------------------------------------------------------------ imported mail: the import time is not an arrival time


async def unl_at(maker, user_auth, *, date, created_at, imported, amount="99.00", **extra):
    """A Needs account mail read with a date but no time of day, whose raw input is already erased (as every
    completed mail-origin task's is). ``imported``: it came from a mail import, so ``created_at`` is the IMPORT time."""
    from datetime import datetime

    from app.models import MailImport

    async with maker() as s:
        imp = None
        if imported:
            imp = MailImport(user_id=uid(user_auth), status="done", total=2)
            s.add(imp)
            await s.flush()
        task = AITask(
            user_id=uid(user_auth), type="email", status="completed", confidence=D("0.9"),
            created_at=datetime.fromisoformat(created_at), mail_import_id=imp.id if imp else None,
            parsed_result={
                "amount": amount, "type": "debit", "merchant": "Stream Box", "date": date, "currency": "INR",
                "time": None, "time_precision": None, "unlinked_reason": "no_account_match", "confidence": 0.9,
                "source": "llm", "sender_group": GROUP, **extra,
            },
        )
        s.add(task)
        await s.commit()
        return str(task.id)


async def test_imported_reads_never_take_a_time_from_the_import(client, user_auth, maker, wallet):
    # Two same-amount reads imported in the same minute; one dated on the import day, one with no date at all.
    # The import time must never become their time: day precision only, so they never twin each other.
    same_day = await unl_at(maker, user_auth, date="2026-12-02", created_at="2026-12-02T11:30:10+00:00", imported=True)
    no_date = await unl_at(maker, user_auth, date=None, created_at="2026-12-02T11:30:40+00:00", imported=True)
    data = (await assign(client, user_auth, wallet["id"], [same_day, no_date], group=GROUP_KEY)).json()
    assert data["booked"] == 2 and data["flagged"] == 0, data
    for task_id in (same_day, no_date):
        (ev,) = await evidence_of(maker, task_id)
        assert ev.time_precision == "day", (task_id, ev.time_precision)


async def test_live_mail_keeps_its_arrival_minute(client, user_auth, maker, wallet):
    # Live mail: the task was made when the mail arrived, so that minute stands (as the worker's) and a twin is seen.
    one = await unl_at(maker, user_auth, date="2026-12-02", created_at="2026-12-02T11:30:10+00:00", imported=False)
    two = await unl_at(maker, user_auth, date="2026-12-02", created_at="2026-12-02T11:33:10+00:00", imported=False)
    data = (await assign(client, user_auth, wallet["id"], [one, two])).json()
    assert data["booked"] == 2 and data["flagged"] == 1, data
    (ev,) = await evidence_of(maker, two)
    assert ev.time_precision == "minute"


# ------------------------------------------------------------------ the 22.9 re-check: the same rule for imported mail


async def test_a_recheck_of_imported_reads_never_takes_a_time_from_the_import(client, user_auth, maker, card):
    # Both name the card's number, so a re-check books them. Imported in the same minute: still never twins.
    same_day = await unl_at(maker, user_auth, date="2026-12-02", created_at="2026-12-02T11:30:10+00:00", imported=True, last_four="4321")
    no_date = await unl_at(maker, user_auth, date=None, created_at="2026-12-02T11:30:40+00:00", imported=True, last_four="4321")
    resp = await client.post("/review/recheck", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json()["matched"] == 2, resp.text
    for task_id in (same_day, no_date):
        (ev,) = await evidence_of(maker, task_id)
        assert ev.time_precision == "day" and ev.possible_of is None, (task_id, ev.time_precision, ev.possible_of)


async def test_a_recheck_of_live_mail_keeps_its_arrival_minute(client, user_auth, maker, card):
    one = await unl_at(maker, user_auth, date="2026-12-02", created_at="2026-12-02T11:30:10+00:00", imported=False, last_four="4321")
    two = await unl_at(maker, user_auth, date="2026-12-02", created_at="2026-12-02T11:33:10+00:00", imported=False, last_four="4321")
    resp = await client.post("/review/recheck", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json()["matched"] == 2, resp.text
    evs = [(await evidence_of(maker, t))[0] for t in (one, two)]
    assert [e.time_precision for e in evs] == ["minute", "minute"]
    assert sum(e.possible_of is not None for e in evs) == 1  # the second one booked is a possible twin of the first
