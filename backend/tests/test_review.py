"""Phase 7 review queue: approve/edit/discard, merge/unmerge, create, dismiss."""

import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.accounts.service import get_account_balance
from app.categories.service import aggregate_net_by_category
from app.models import AITask, Split, Transaction, TransactionComponent

TODAY = date.today()
START = TODAY - timedelta(days=30)


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


def uid(user_auth) -> uuid.UUID:
    return uuid.UUID(user_auth["user"]["id"])


async def register_other(client):
    resp = await client.post(
        "/auth/register",
        json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"},
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest_asyncio.fixture
async def acct(client, user_auth):
    resp = await client.post(
        "/accounts",
        json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1000.00"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def leaf(client, user_auth, path):
    cats = (await client.get("/categories", headers=user_auth["headers"])).json()
    return next(c["id"] for c in cats if c["path"] == path)


GROC = "expenses/essentials/groceries"
OTHER = "expenses/miscellaneous/other"


def when(day=None):
    d = day or TODAY
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).isoformat()


async def make_tx(client, user_auth, acct, amount="250.00", status=None, path=GROC, day=None, comps=None):
    cat = await leaf(client, user_auth, path)
    resp = await client.post(
        "/transactions",
        json={
            "date": when(day),
            "description": "Bank debit",
            "total_amount": amount,
            "type": "expense",
            "source_account_id": acct["id"],
            "components": comps or [{"category_id": cat, "amount": amount, "description": "orig"}],
        },
        headers=user_auth["headers"],
    )
    assert resp.status_code == 201, resp.text
    tx_id = resp.json()["id"]
    if status:
        await set_status(client, tx_id, status)
    return tx_id


_MAKER = {}


async def set_status(client, tx_id, status):
    from sqlalchemy import text

    m = _MAKER["m"]
    async with m() as s:
        await s.execute(text("UPDATE transactions SET status=:s WHERE id=:i"), {"s": status, "i": tx_id})
        await s.commit()


@pytest.fixture(autouse=True)
def _bind(maker):
    _MAKER["m"] = maker


async def add_pending(client, user_auth, maker, acct, amount="250.00", source="sms", confidence=D("0.90")):
    """A pending AI transaction + its completed task, as the worker would leave them."""
    cat = await leaf(client, user_auth, OTHER)
    async with maker() as s:
        task = AITask(
            user_id=uid(user_auth), type=source, status="completed", confidence=confidence,
            parsed_result={"amount": amount, "type": "debit", "merchant": "SWIGGY", "date": TODAY.isoformat()},
        )
        s.add(task)
        await s.flush()
        tx = Transaction(
            user_id=uid(user_auth), date=datetime.now(timezone.utc), description="SWIGGY", total_amount=D(amount),
            currency="INR", exchange_rate=1, type="expense", source_account_id=uuid.UUID(acct["id"]),
            status="pending_review", ai_source=source, ai_confidence=confidence, ai_task_id=task.id,
        )
        s.add(tx)
        await s.flush()
        s.add(TransactionComponent(transaction_id=tx.id, category_id=uuid.UUID(cat), amount=D(amount)))
        task.linked_transaction_id = tx.id
        await s.commit()
        return str(tx.id), str(task.id)


async def add_task(maker, user_auth, parsed, type="receipt", matched=None, linked=None, confidence=D("0.95"), status="completed"):
    async with maker() as s:
        task = AITask(
            user_id=uid(user_auth), type=type, status=status, confidence=confidence, parsed_result=parsed,
            matched_transaction_id=uuid.UUID(matched) if matched else None,
            linked_transaction_id=uuid.UUID(linked) if linked else None,
            processed_at=datetime.now(timezone.utc),
        )
        s.add(task)
        await s.commit()
        return str(task.id)


async def receipt_parsed(client, user_auth, total="250.00", potential=True, **extra):
    groc = await leaf(client, user_auth, GROC)
    parsed = {
        "filename": "r.jpg", "store_name": "Fresh Mart", "date": TODAY.isoformat(), "total_amount": total,
        "currency": "INR", "confidence": 0.95,
        "items": [
            {"description": "Milk", "category_path": GROC, "category_id": groc, "amount": "100"},
            {"description": "Bread", "category_path": GROC, "category_id": groc, "amount": "120"},
        ],
    }
    if potential:
        parsed["merge"] = {"merged": False, "score": "0.95", "tie": False, "candidate_ids": [], "has_splits": False}
    parsed.update(extra)
    return parsed


async def potential(client, user_auth, maker, acct, tx_status=None, amount="250.00"):
    tx = await make_tx(client, user_auth, acct, amount=amount, status=tx_status, path=OTHER)
    task = await add_task(maker, user_auth, await receipt_parsed(client, user_auth, total=amount), matched=tx)
    return tx, task


def H(user_auth):
    return user_auth["headers"]


async def post(client, user_auth, url, json=None):
    return await client.post(url, json=json, headers=H(user_auth))


async def spend(session, user_auth):
    return await aggregate_net_by_category(session, uid(user_auth), START, TODAY + timedelta(days=1))


async def balance(session, acct):
    return await get_account_balance(session, uuid.UUID(acct["id"]))


async def comps(maker, tx_id):
    async with maker() as s:
        rows = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == uuid.UUID(tx_id)))).scalars().all()
    return sorted((str(c.category_id), D(c.amount), c.description) for c in rows)


async def get_tx(maker, tx_id):
    async with maker() as s:
        return (await s.execute(select(Transaction).where(Transaction.id == uuid.UUID(tx_id)))).scalar_one()


async def get_task(maker, task_id):
    async with maker() as s:
        return (await s.execute(select(AITask).where(AITask.id == uuid.UUID(task_id)))).scalar_one()


# ------------------------------------------------------------------ 1. pending list


async def test_pending_lists_each_kind_and_count(client, user_auth, acct, maker):
    tx_id, task_id = await add_pending(client, user_auth, maker, acct, confidence=D("0.85"))
    ptx, ptask = await potential(client, user_auth, maker, acct)
    unl = await add_task(
        maker, user_auth, {"amount": "99.00", "type": "debit", "merchant": "Cafe", "unlinked_reason": "no_account_match", "date": TODAY.isoformat()}, type="sms"
    )
    # excluded: dismissed, failed, linked unlinked, confirmed tx
    await add_task(maker, user_auth, {"unlinked_reason": "missing_amount", "dismissed": True}, type="sms")
    await add_task(maker, user_auth, {"unlinked_reason": "missing_amount"}, type="sms", status="failed")
    await add_task(maker, user_auth, {"unlinked_reason": "missing_amount"}, type="sms", linked=ptx)
    await add_task(maker, user_auth, await receipt_parsed(client, user_auth, dismissed=True), matched=ptx)
    await make_tx(client, user_auth, acct)

    items = (await client.get("/review/pending", headers=H(user_auth))).json()
    by_kind = {i["kind"]: i for i in items}
    assert sorted(by_kind) == ["potential_match", "transaction", "unlinked"] and len(items) == 3
    t = by_kind["transaction"]
    assert t["id"] == tx_id and t["task_id"] == task_id and t["source"] == "sms"
    assert t["low_confidence"] is True and D(t["amount"]) == D("250.00") and t["account_name"] == "HDFC"
    assert t["transaction"]["components"][0]["category_name"] == "Other"
    p = by_kind["potential_match"]
    assert p["id"] == ptask and p["receipt_task_id"] == ptask and p["transaction"]["id"] == ptx
    assert p["description"] == "Fresh Mart" and p["low_confidence"] is False
    u = by_kind["unlinked"]
    assert u["id"] == unl and u["reason"] == "no_account_match" and "account" in u["reason_text"]
    assert D(u["amount"]) == D("99.00")
    assert (await client.get("/review/count", headers=H(user_auth))).json() == {"pending": 3}


async def test_unmerged_task_is_unlinked_not_potential(client, user_auth, acct, maker):
    tx = await make_tx(client, user_auth, acct, path=OTHER)
    parsed = await receipt_parsed(client, user_auth, potential=False, merge={"merged": False}, unlinked_reason="unmerged")
    await add_task(maker, user_auth, parsed, matched=tx)
    items = (await client.get("/review/pending", headers=H(user_auth))).json()
    assert [i["kind"] for i in items] == ["unlinked"] and "unmerged" in items[0]["reason_text"]


async def test_count_query_bound(client, user_auth, acct, maker, test_engine):
    for _ in range(3):
        await add_pending(client, user_auth, maker, acct)
        await potential(client, user_auth, maker, acct)
    statements = []

    def count(conn, cursor, statement, *a):
        statements.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", count)
    try:
        resp = await client.get("/review/count", headers=H(user_auth))
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", count)
    assert resp.json() == {"pending": 6}
    assert len(statements) <= 7  # auth lookup + one per kind (transactions, matches, unlinked, possible transfers, fixed deposits) + the purchase groups


async def test_pending_receipt_transaction_carries_receipt_task(client, user_auth, acct, maker):
    tx_id, task_id = await add_pending(client, user_auth, maker, acct, source="receipt")
    item = (await client.get("/review/pending", headers=H(user_auth))).json()[0]
    assert item["receipt_task_id"] == task_id


# ------------------------------------------------------------------ 2. approve / discard


async def test_approve_moves_balance_and_aggregation_once(client, user_auth, acct, maker, session):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    other = uuid.UUID(await leaf(client, user_auth, OTHER))
    assert await balance(session, acct) == D("1000.00") and await spend(session, user_auth) == {}
    resp = await post(client, user_auth, f"/review/transactions/{tx_id}/approve")
    assert resp.status_code == 200 and resp.json()["transaction"]["status"] == "confirmed"
    assert await balance(session, acct) == D("750.00")
    assert (await spend(session, user_auth))[other] == D("250.00")
    assert (await post(client, user_auth, f"/review/transactions/{tx_id}/approve")).status_code == 409
    assert (await client.get("/review/count", headers=H(user_auth))).json() == {"pending": 0}


async def test_discard_changes_nothing_and_blocks_approve(client, user_auth, acct, maker, session):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    resp = await post(client, user_auth, f"/review/transactions/{tx_id}/discard")
    assert resp.status_code == 200 and (await get_tx(maker, tx_id)).status == "discarded"
    assert await balance(session, acct) == D("1000.00") and await spend(session, user_auth) == {}
    assert (await post(client, user_auth, f"/review/transactions/{tx_id}/approve")).status_code == 409
    assert (await post(client, user_auth, f"/review/transactions/{tx_id}/discard")).status_code == 409
    assert (await post(client, user_auth, f"/review/transactions/{tx_id}/edit", {"description": "x"})).status_code == 409


async def test_approve_confirmed_transaction_is_409(client, user_auth, acct):
    tx = await make_tx(client, user_auth, acct)
    assert (await post(client, user_auth, f"/review/transactions/{tx}/approve")).status_code == 409


# ------------------------------------------------------------------ 3. edit


async def test_edit_applies_and_confirms(client, user_auth, acct, maker, session):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    groc = await leaf(client, user_auth, GROC)
    body = {
        "description": "Zomato", "total_amount": "300.00",
        "components": [{"category_id": groc, "amount": "300.00"}],
    }
    resp = await post(client, user_auth, f"/review/transactions/{tx_id}/edit", body)
    assert resp.status_code == 200, resp.text
    tx = await get_tx(maker, tx_id)
    assert tx.status == "confirmed" and tx.description == "Zomato" and D(tx.total_amount) == D("300.00")
    assert await balance(session, acct) == D("700.00")
    assert (await spend(session, user_auth))[uuid.UUID(groc)] == D("300.00")


async def test_invalid_edit_leaves_transaction_pending_and_untouched(client, user_auth, acct, maker, session):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    before = await comps(maker, tx_id)
    parent = next(c["id"] for c in (await client.get("/categories", headers=H(user_auth))).json() if c["path"] == "expenses")
    resp = await post(
        client, user_auth, f"/review/transactions/{tx_id}/edit",
        {"description": "changed", "components": [{"category_id": parent, "amount": "250.00"}]},
    )
    assert resp.status_code == 422, resp.text
    usd = await client.post("/accounts", json={"name": "USD", "type": "bank", "currency": "USD"}, headers=H(user_auth))
    resp = await post(
        client, user_auth, f"/review/transactions/{tx_id}/edit",
        {"description": "changed", "source_account_id": usd.json()["id"]},
    )
    assert resp.status_code == 422, resp.text
    tx = await get_tx(maker, tx_id)
    assert tx.status == "pending_review" and tx.description == "SWIGGY"
    assert await comps(maker, tx_id) == before
    assert await balance(session, acct) == D("1000.00")


async def test_edit_split_bearing_transaction_components_409(client, user_auth, acct, maker):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    async with maker() as s:
        comp = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == uuid.UUID(tx_id)))).scalar_one()
        s.add(Split(transaction_id=uuid.UUID(tx_id), component_id=comp.id, person_name="Bob", amount=D("50"), type="owed_to_me"))
        await s.commit()
    groc = await leaf(client, user_auth, GROC)
    resp = await post(client, user_auth, f"/review/transactions/{tx_id}/edit", {"components": [{"category_id": groc, "amount": "250.00"}]})
    assert resp.status_code == 409
    assert (await get_tx(maker, tx_id)).status == "pending_review"


# ------------------------------------------------------------------ 4. merge


async def test_merge_potential_match(client, user_auth, acct, maker, session):
    tx, task = await potential(client, user_auth, maker, acct, tx_status="confirmed")
    groc = uuid.UUID(await leaf(client, user_auth, GROC))
    other = uuid.UUID(await leaf(client, user_auth, OTHER))
    assert (await spend(session, user_auth)) == {other: D("250.00")}
    resp = await post(client, user_auth, f"/review/tasks/{task}/merge")
    assert resp.status_code == 200, resp.text
    cs = await comps(maker, tx)
    assert sum(c[1] for c in cs) == D("250.00") and len(cs) == 3
    agg = await spend(session, user_auth)
    assert agg[groc] == D("220.00") and agg[other] == D("30.00")
    rec = (await get_task(maker, task)).parsed_result["merge"]
    assert rec["merged"] is True and rec["auto"] is False
    assert (await post(client, user_auth, f"/review/tasks/{task}/merge")).status_code == 409
    assert (await client.get("/review/count", headers=H(user_auth))).json() == {"pending": 0}


async def test_merge_conflicts(client, user_auth, acct, maker):
    tx, task = await potential(client, user_auth, maker, acct)
    async with maker() as s:
        comp = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == uuid.UUID(tx)))).scalar_one()
        s.add(Split(transaction_id=uuid.UUID(tx), component_id=comp.id, person_name="Bob", amount=D("50"), type="owed_to_me"))
        await s.commit()
    assert (await post(client, user_auth, f"/review/tasks/{task}/merge")).status_code == 409
    # target merged with another receipt
    tx2, task2 = await potential(client, user_auth, maker, acct)
    task3 = await add_task(maker, user_auth, await receipt_parsed(client, user_auth), matched=tx2)
    assert (await post(client, user_auth, f"/review/tasks/{task2}/merge")).status_code == 200
    assert (await post(client, user_auth, f"/review/tasks/{task3}/merge")).status_code == 409
    # discarded target
    tx4, task4 = await potential(client, user_auth, maker, acct, tx_status="discarded")
    assert (await post(client, user_auth, f"/review/tasks/{task4}/merge")).status_code == 409


# ------------------------------------------------------------------ 5. create


async def test_create_from_unlinked(client, user_auth, acct, maker, session):
    task = await add_task(
        maker, user_auth,
        {"amount": "99.00", "type": "debit", "merchant": "Cafe", "date": TODAY.isoformat(), "currency": "INR", "unlinked_reason": "no_account_match"},
        type="sms",
    )
    resp = await post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": acct["id"]})
    assert resp.status_code == 201, resp.text
    tx_id = resp.json()["transaction"]["id"]
    tx = await get_tx(maker, tx_id)
    assert tx.status == "confirmed" and tx.ai_source == "sms" and str(tx.ai_task_id) == task and tx.description == "Cafe"
    assert (await get_task(maker, task)).linked_transaction_id == tx.id
    assert await balance(session, acct) == D("901.00")
    assert (await post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": acct["id"]})).status_code == 409
    assert (await client.get("/review/count", headers=H(user_auth))).json() == {"pending": 0}


async def test_create_validation_and_overrides(client, user_auth, acct, maker):
    other_headers = await register_other(client)
    foreign = (await client.post("/accounts", json={"name": "X", "type": "bank"}, headers=other_headers)).json()
    task = await add_task(maker, user_auth, {"type": "debit", "unlinked_reason": "missing_amount"}, type="sms")
    assert (await post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": foreign["id"]})).status_code == 404
    assert (await post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": acct["id"]})).status_code == 422
    usd = (await client.post("/accounts", json={"name": "USD", "type": "bank", "currency": "USD"}, headers=H(user_auth))).json()
    resp = await post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": usd["id"], "overrides": {"total_amount": "5.00", "currency": "INR"}})
    assert resp.status_code == 422
    resp = await post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": acct["id"], "overrides": {"total_amount": "5.00", "description": "Tea"}})
    assert resp.status_code == 201 and resp.json()["transaction"]["description"] == "Tea"


async def test_create_from_potential_match_builds_receipt_components(client, user_auth, acct, maker):
    tx, task = await potential(client, user_auth, maker, acct)
    resp = await post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": acct["id"]})
    assert resp.status_code == 201, resp.text
    new_id = resp.json()["transaction"]["id"]
    assert sum(c[1] for c in await comps(maker, new_id)) == D("250.00")
    assert (await get_tx(maker, tx)).status == "confirmed"  # the matched transaction is untouched
    assert (await get_task(maker, task)).matched_transaction_id == uuid.UUID(tx)


# ------------------------------------------------------------------ 6. unmerge


async def test_unmerge_manual_restores_exactly(client, user_auth, acct, maker, session):
    tx, task = await potential(client, user_auth, maker, acct, tx_status="confirmed")
    before, bal, agg = await comps(maker, tx), await balance(session, acct), await spend(session, user_auth)
    assert (await post(client, user_auth, f"/review/tasks/{task}/merge")).status_code == 200
    resp = await post(client, user_auth, f"/review/tasks/{task}/unmerge")
    assert resp.status_code == 200, resp.text
    assert await comps(maker, tx) == before and (await get_tx(maker, tx)).status == "confirmed"
    assert await balance(session, acct) == bal and await spend(session, user_auth) == agg
    t = await get_task(maker, task)
    assert t.parsed_result["unlinked_reason"] == "unmerged" and t.parsed_result["merge"]["merged"] is False
    item = (await client.get("/review/pending", headers=H(user_auth))).json()
    assert [(i["kind"], i["reason"]) for i in item] == [("unlinked", "unmerged")]
    assert (await post(client, user_auth, f"/review/tasks/{task}/unmerge")).status_code == 409
    assert (await post(client, user_auth, f"/review/tasks/{task}/dismiss")).status_code == 200


async def auto_merged_fixture(client, user_auth, acct, maker, status="pending_review"):
    """Run the real auto-merge so the record is exactly what Phase 6 writes."""
    from app.ai import transaction_matcher as matcher

    tx = await make_tx(client, user_auth, acct, path=OTHER, status=status)
    task = await add_task(maker, user_auth, await receipt_parsed(client, user_auth, potential=False))
    async with maker() as s:
        t = (await s.execute(select(AITask).where(AITask.id == uuid.UUID(task)))).scalar_one()
        target = (await s.execute(select(Transaction).where(Transaction.id == uuid.UUID(tx)))).scalar_one()
        await matcher.merge_receipt_into(s, t, target, auto=True, score=D("0.99"))
        await s.commit()
    return tx, task


async def test_unmerge_auto_restores_status_and_lists(client, user_auth, acct, maker, session):
    tx, task = await auto_merged_fixture(client, user_auth, acct, maker)
    listed = (await client.get("/review/auto-merged?days=30", headers=H(user_auth))).json()
    assert [i["task_id"] for i in listed] == [task] and listed[0]["transaction"]["id"] == tx
    assert listed[0]["receipt"]["store_name"] == "Fresh Mart"
    assert (await get_tx(maker, tx)).status == "confirmed"
    assert (await post(client, user_auth, f"/review/tasks/{task}/unmerge")).status_code == 200
    assert (await get_tx(maker, tx)).status == "pending_review"
    assert [c[1] for c in await comps(maker, tx)] == [D("250.00")]
    assert (await client.get("/review/auto-merged", headers=H(user_auth))).json() == []


async def test_auto_merged_respects_window(client, user_auth, acct, maker):
    tx, task = await auto_merged_fixture(client, user_auth, acct, maker)
    async with maker() as s:
        t = (await s.execute(select(AITask).where(AITask.id == uuid.UUID(task)))).scalar_one()
        parsed = dict(t.parsed_result)
        parsed["merge"] = {**parsed["merge"], "merged_at": (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()}
        t.parsed_result = parsed
        await s.commit()
    assert (await client.get("/review/auto-merged?days=30", headers=H(user_auth))).json() == []
    assert len((await client.get("/review/auto-merged?days=60", headers=H(user_auth))).json()) == 1


async def test_unmerge_conflict_when_target_gained_split(client, user_auth, acct, maker):
    tx, task = await potential(client, user_auth, maker, acct, tx_status="confirmed")
    assert (await post(client, user_auth, f"/review/tasks/{task}/merge")).status_code == 200
    async with maker() as s:
        comp = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == uuid.UUID(tx)).limit(1))).scalar_one()
        s.add(Split(transaction_id=uuid.UUID(tx), component_id=comp.id, person_name="Bob", amount=D("10"), type="owed_to_me"))
        await s.commit()
    assert (await post(client, user_auth, f"/review/tasks/{task}/unmerge")).status_code == 409
    assert (await get_task(maker, task)).parsed_result["merge"]["merged"] is True


async def test_approve_or_discard_merged_pending_target_keeps_unmerge_working(client, user_auth, acct, maker, session):
    tx, task = await potential(client, user_auth, maker, acct, tx_status="pending_review")
    before = await comps(maker, tx)
    assert (await post(client, user_auth, f"/review/tasks/{task}/merge")).status_code == 200
    assert (await post(client, user_auth, f"/review/transactions/{tx}/discard")).status_code == 200
    rec = (await get_task(maker, task)).parsed_result["merge"]
    assert rec["status_after"] == "discarded"
    assert (await post(client, user_auth, f"/review/tasks/{task}/unmerge")).status_code == 200
    assert (await get_tx(maker, tx)).status == "discarded"  # not resurrected
    assert await comps(maker, tx) == before
    assert await balance(session, acct) == D("1000.00")

    tx2, task2 = await potential(client, user_auth, maker, acct, tx_status="pending_review")
    assert (await post(client, user_auth, f"/review/tasks/{task2}/merge")).status_code == 200
    assert (await post(client, user_auth, f"/review/transactions/{tx2}/approve")).status_code == 200
    assert (await post(client, user_auth, f"/review/tasks/{task2}/unmerge")).status_code == 200
    assert (await get_tx(maker, tx2)).status == "confirmed"


async def test_unmerge_unmerged_or_unrelated_task_409(client, user_auth, acct, maker):
    tx, task = await potential(client, user_auth, maker, acct)
    assert (await post(client, user_auth, f"/review/tasks/{task}/unmerge")).status_code == 409


# ------------------------------------------------------------------ 7. concurrency


async def test_concurrent_approves_one_wins(client, user_auth, acct, maker):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    rs = await asyncio.gather(*(post(client, user_auth, f"/review/transactions/{tx_id}/approve") for _ in range(2)))
    assert sorted(r.status_code for r in rs) == [200, 409]


async def test_concurrent_approve_and_discard_one_wins(client, user_auth, acct, maker):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    rs = await asyncio.gather(
        post(client, user_auth, f"/review/transactions/{tx_id}/approve"),
        post(client, user_auth, f"/review/transactions/{tx_id}/discard"),
    )
    assert sorted(r.status_code for r in rs) == [200, 409]


async def test_concurrent_merges_one_wins(client, user_auth, acct, maker):
    tx, task = await potential(client, user_auth, maker, acct)
    rs = await asyncio.gather(*(post(client, user_auth, f"/review/tasks/{task}/merge") for _ in range(2)))
    assert sorted(r.status_code for r in rs) == [200, 409]
    assert sum(c[1] for c in await comps(maker, tx)) == D("250.00")


async def test_concurrent_creates_one_wins(client, user_auth, acct, maker):
    task = await add_task(maker, user_auth, {"amount": "9.00", "type": "debit", "unlinked_reason": "no_account_match"}, type="sms")
    rs = await asyncio.gather(*(post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": acct["id"]}) for _ in range(2)))
    assert sorted(r.status_code for r in rs) == [201, 409]
    async with maker() as s:
        n = len((await s.execute(select(Transaction).where(Transaction.ai_task_id == uuid.UUID(task)))).scalars().all())
    assert n == 1


async def test_concurrent_merge_and_approve_of_target_stay_consistent(client, user_auth, acct, maker):
    tx, task = await potential(client, user_auth, maker, acct, tx_status="pending_review")
    rs = await asyncio.gather(
        post(client, user_auth, f"/review/tasks/{task}/merge"),
        post(client, user_auth, f"/review/transactions/{tx}/approve"),
    )
    assert all(r.status_code == 200 for r in rs)
    rec = (await get_task(maker, task)).parsed_result["merge"]
    assert rec["status_after"] == (await get_tx(maker, tx)).status == "confirmed"
    assert (await post(client, user_auth, f"/review/tasks/{task}/unmerge")).status_code == 200


# ------------------------------------------------------------------ 8. cross-user


async def test_every_endpoint_404s_for_other_user(client, user_auth, acct, maker):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    ptx, ptask = await potential(client, user_auth, maker, acct)
    mtx, mtask = await auto_merged_fixture(client, user_auth, acct, maker)
    other = await register_other(client)
    oacct = (await client.post("/accounts", json={"name": "O", "type": "bank"}, headers=other)).json()

    async def p(url, body=None):
        return (await client.post(url, json=body, headers=other)).status_code

    assert await p(f"/review/transactions/{tx_id}/approve") == 404
    assert await p(f"/review/transactions/{tx_id}/discard") == 404
    assert await p(f"/review/transactions/{tx_id}/edit", {"description": "x"}) == 404
    assert await p(f"/review/tasks/{ptask}/merge") == 404
    assert await p(f"/review/tasks/{ptask}/dismiss") == 404
    assert await p(f"/review/tasks/{ptask}/create", {"account_id": oacct["id"]}) == 404
    assert await p(f"/review/tasks/{mtask}/unmerge") == 404
    for url in ("/review/pending", "/review/auto-merged"):
        assert (await client.get(url, headers=other)).json() == []
    assert (await client.get("/review/count", headers=other)).json() == {"pending": 0}
    # nothing was touched
    assert (await get_tx(maker, tx_id)).status == "pending_review"


# ------------------------------------------------------------------ 9. dismiss / persistence


async def test_dismiss_persists_across_sessions(client, user_auth, acct, maker):
    tx, task = await potential(client, user_auth, maker, acct)
    assert (await post(client, user_auth, f"/review/tasks/{task}/dismiss")).status_code == 200
    t = await get_task(maker, task)  # fresh session
    assert t.parsed_result["dismissed"] is True and t.parsed_result["dismissed_at"]
    assert t.status == "completed" and t.parsed_result["merge"]["merged"] is False
    assert (await client.get("/review/pending", headers=H(user_auth))).json() == []
    assert (await post(client, user_auth, f"/review/tasks/{task}/dismiss")).status_code == 409
    assert (await post(client, user_auth, f"/review/tasks/{task}/merge")).status_code == 409


async def test_merge_record_persists_across_sessions(client, user_auth, acct, maker):
    tx, task = await potential(client, user_auth, maker, acct)
    await post(client, user_auth, f"/review/tasks/{task}/merge")
    assert (await get_task(maker, task)).parsed_result["merge"]["merged"] is True
    await post(client, user_auth, f"/review/tasks/{task}/unmerge")
    t = await get_task(maker, task)
    assert t.parsed_result["merge"]["merged"] is False and t.parsed_result["unlinked_reason"] == "unmerged"


# ------------------------------------------------------------------ round 1 fixes


async def add_split(maker, tx_id, amount="50", settled=False):
    async with maker() as s:
        comp = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == uuid.UUID(tx_id)).limit(1))).scalar_one()
        sp = Split(
            transaction_id=uuid.UUID(tx_id), component_id=comp.id, person_name="Bob", amount=D(amount),
            type="owed_to_me", is_settled=settled,
        )
        s.add(sp)
        await s.commit()
        return str(sp.id)


async def splits_account(client, user_auth):
    accts = (await client.get("/accounts", headers=H(user_auth))).json()
    return next(a for a in accts if a["type"] == "splits")


async def test_discard_with_unsettled_split_is_409_and_balances_unchanged(client, user_auth, acct, maker, session):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    await add_split(maker, tx_id)
    sa = await splits_account(client, user_auth)
    before = (await balance(session, acct), await balance(session, sa))
    resp = await post(client, user_auth, f"/review/transactions/{tx_id}/discard")
    assert resp.status_code == 409
    assert (await get_tx(maker, tx_id)).status == "pending_review"
    assert (await balance(session, acct), await balance(session, sa)) == before


async def test_discard_with_settled_split_is_409(client, user_auth, acct, maker, session):
    tx_id = await make_tx(client, user_auth, acct)
    split_id = await add_split(maker, tx_id)
    resp = await post(client, user_auth, f"/splits/{split_id}/settle", {"account_id": acct["id"]})
    assert resp.status_code == 200, resp.text
    await set_status(client, tx_id, "pending_review")
    sa = await splits_account(client, user_auth)
    before = (await balance(session, acct), await balance(session, sa))
    assert (await post(client, user_auth, f"/review/transactions/{tx_id}/discard")).status_code == 409
    assert (await balance(session, acct), await balance(session, sa)) == before


async def test_splits_count_only_when_parent_confirmed(client, user_auth, acct, maker, session):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    split_id = await add_split(maker, tx_id, "50")
    sa = await splits_account(client, user_auth)
    assert await balance(session, sa) == D("0.00")
    summary = (await client.get("/splits/summary", headers=H(user_auth))).json()
    assert "Bob" not in str(summary)
    resp = await post(client, user_auth, f"/splits/{split_id}/settle", {"account_id": acct["id"]})
    assert resp.status_code == 409
    assert (await post(client, user_auth, f"/review/transactions/{tx_id}/approve")).status_code == 200
    assert await balance(session, sa) == D("50.00")
    assert "Bob" in str((await client.get("/splits/summary", headers=H(user_auth))).json())


async def test_deleted_target_becomes_unlinked_target_deleted(client, user_auth, acct, maker):
    tx, task = await potential(client, user_auth, maker, acct)
    assert (await client.delete(f"/transactions/{tx}", headers=H(user_auth))).status_code == 204
    items = (await client.get("/review/pending", headers=H(user_auth))).json()
    assert [(i["kind"], i["reason"]) for i in items] == [("unlinked", "target_deleted")]
    assert "deleted" in items[0]["reason_text"]
    assert (await client.get("/review/count", headers=H(user_auth))).json() == {"pending": 1}
    resp = await post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": acct["id"]})
    assert resp.status_code == 201
    assert (await client.get("/review/count", headers=H(user_auth))).json() == {"pending": 0}


async def test_deleted_target_can_be_dismissed_and_automerged_has_no_target(client, user_auth, acct, maker):
    tx, task = await auto_merged_fixture(client, user_auth, acct, maker)
    assert (await client.delete(f"/transactions/{tx}", headers=H(user_auth))).status_code == 204
    listed = (await client.get("/review/auto-merged", headers=H(user_auth))).json()
    assert listed[0]["transaction"] is None
    assert (await post(client, user_auth, f"/review/tasks/{task}/unmerge")).status_code == 409
    assert [i["reason"] for i in (await client.get("/review/pending", headers=H(user_auth))).json()] == ["target_deleted"]
    assert (await post(client, user_auth, f"/review/tasks/{task}/dismiss")).status_code == 200
    assert (await client.get("/review/pending", headers=H(user_auth))).json() == []


async def test_edit_with_unchanged_components_keeps_unmerge_working(client, user_auth, acct, maker):
    tx, task = await potential(client, user_auth, maker, acct, tx_status="pending_review")
    assert (await post(client, user_auth, f"/review/tasks/{task}/merge")).status_code == 200
    detail = (await client.get(f"/transactions/{tx}", headers=H(user_auth))).json()
    comps_body = [
        {"category_id": c["category_id"], "amount": c["amount"], "description": c["description"]} for c in detail["components"]
    ]
    resp = await post(client, user_auth, f"/review/transactions/{tx}/edit", {"description": "renamed", "components": comps_body})
    assert resp.status_code == 200, resp.text
    assert (await get_tx(maker, tx)).description == "renamed"
    assert (await post(client, user_auth, f"/review/tasks/{task}/unmerge")).status_code == 200
