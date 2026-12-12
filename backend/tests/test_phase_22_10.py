"""Phase 22.10: bulk dismiss / undo from Review. Every item takes the path its own button takes."""

import uuid

from tests.test_review import (  # noqa: F401
    H, TODAY, acct, add_pending, add_task, get_task, get_tx, maker, post, potential, register_other,
)

import app.review.service as review_service


def unl_parsed(**extra):
    return {"amount": "99.00", "type": "debit", "merchant": "Cafe", "unlinked_reason": "no_account_match", "date": TODAY.isoformat(), **extra}


def body(*pairs):
    return {"items": [{"kind": k, "id": i} for k, i in pairs]}


async def test_mixed_kinds_dismiss_and_report(client, user_auth, acct, maker):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    _, ptask = await potential(client, user_auth, maker, acct)
    unl = await add_task(maker, user_auth, unl_parsed(), type="sms")
    resp = await post(client, user_auth, "/review/dismiss-many", body(("transaction", tx_id), ("potential_match", ptask), ("unlinked", unl)))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["skipped"] == []
    done = {d["id"]: d for d in data["dismissed"]}
    assert set(done) == {tx_id, ptask, unl}
    assert done[tx_id]["undoable"] is False  # a discarded transaction has no way back
    assert done[ptask]["undoable"] is False  # a receipt has no Send to Review path
    assert done[unl]["undoable"] is True
    assert (await get_tx(maker, tx_id)).status == "discarded"
    assert (await get_task(maker, ptask)).parsed_result["dismissed"] is True
    parsed = (await get_task(maker, unl)).parsed_result
    assert parsed["dismissed"] is True and parsed["dismissed_by"] == "user"
    assert (await client.get("/review/count", headers=H(user_auth))).json()["pending"] == 0


async def test_same_result_as_single_buttons(client, user_auth, acct, maker):
    a = await add_task(maker, user_auth, unl_parsed(), type="sms")
    b = await add_task(maker, user_auth, unl_parsed(), type="sms")
    assert (await post(client, user_auth, f"/review/tasks/{a}/dismiss")).status_code == 200
    assert (await post(client, user_auth, "/review/dismiss-many", body(("unlinked", b)))).status_code == 200
    pa, pb = (await get_task(maker, a)).parsed_result, (await get_task(maker, b)).parsed_result
    keys = lambda p: {k for k in p if k != "dismissed_at"}  # noqa: E731
    assert keys(pa) == keys(pb) and pa["dismiss_reason"] == pb["dismiss_reason"] == "user"


async def test_another_users_items_are_not_found_and_untouched(client, user_auth, acct, maker):
    other = await register_other(client)
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    unl = await add_task(maker, user_auth, unl_parsed(), type="sms")
    resp = await client.post("/review/dismiss-many", json=body(("transaction", tx_id), ("unlinked", unl)), headers=other)
    assert resp.status_code == 200
    data = resp.json()
    assert data["dismissed"] == [] and len(data["skipped"]) == 2
    assert {s["reason"] for s in data["skipped"]} == {"Transaction not found", "Task not found"}
    assert (await get_tx(maker, tx_id)).status == "pending_review"
    assert "dismissed" not in (await get_task(maker, unl)).parsed_result
    # and the other user cannot undo someone else's dismissal
    await post(client, user_auth, "/review/dismiss-many", body(("unlinked", unl)))
    resp = await client.post("/review/undismiss-many", json=body(("unlinked", unl)), headers=other)
    assert resp.json()["restored"] == []
    assert (await get_task(maker, unl)).parsed_result["dismissed"] is True


async def test_already_handled_and_other_kinds_are_skipped_with_reason(client, user_auth, acct, maker):
    done = await add_task(maker, user_auth, unl_parsed(dismissed=True), type="sms")
    ok = await add_task(maker, user_auth, unl_parsed(), type="sms")
    dup = uuid.uuid4()
    resp = await post(client, user_auth, "/review/dismiss-many", body(("unlinked", done), ("unlinked", ok), ("possible_duplicate", str(dup)), ("fixed_deposit", str(dup))))
    data = resp.json()
    assert [d["id"] for d in data["dismissed"]] == [ok]
    reasons = {s["id"]: s["reason"] for s in data["skipped"]}
    assert reasons[done] == "Task is not awaiting review"
    assert reasons[str(dup)] == "This card has its own buttons"


async def test_already_discarded_transaction_is_skipped(client, user_auth, acct, maker):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    assert (await post(client, user_auth, f"/review/transactions/{tx_id}/discard")).status_code == 200
    data = (await post(client, user_auth, "/review/dismiss-many", body(("transaction", tx_id)))).json()
    assert data["dismissed"] == [] and data["skipped"][0]["reason"] == "Transaction is not pending review"


async def test_more_than_500_refused_and_500_accepted(client, user_auth):
    too_many = {"items": [{"kind": "unlinked", "id": str(uuid.uuid4())} for _ in range(501)]}
    resp = await post(client, user_auth, "/review/dismiss-many", too_many)
    assert resp.status_code == 422 and "500" in resp.json()["detail"]
    resp = await post(client, user_auth, "/review/undismiss-many", too_many)
    assert resp.status_code == 422
    ok = {"items": [{"kind": "unlinked", "id": str(uuid.uuid4())} for _ in range(500)]}
    resp = await post(client, user_auth, "/review/dismiss-many", ok)
    assert resp.status_code == 200 and len(resp.json()["skipped"]) == 500


async def test_one_failing_item_does_not_stop_the_rest(client, user_auth, acct, maker, monkeypatch):
    a = await add_task(maker, user_auth, unl_parsed(), type="sms")
    bad = await add_task(maker, user_auth, unl_parsed(), type="sms")
    c = await add_task(maker, user_auth, unl_parsed(), type="sms")
    real = review_service.dismiss_task

    async def flaky(session, user_id, task_id, **kw):
        if str(task_id) == bad:
            await real(session, user_id, task_id, **kw)  # it changed its row, THEN failed: the savepoint must undo that
            raise RuntimeError("boom")
        return await real(session, user_id, task_id, **kw)

    monkeypatch.setattr(review_service, "dismiss_task", flaky)
    data = (await post(client, user_auth, "/review/dismiss-many", body(("unlinked", a), ("unlinked", bad), ("unlinked", c)))).json()
    assert [d["id"] for d in data["dismissed"]] == [a, c]
    assert data["skipped"] == [{"kind": "unlinked", "id": bad, "reason": "Could not be dismissed"}]
    assert "dismissed" not in (await get_task(maker, bad)).parsed_result
    assert (await get_task(maker, a)).parsed_result["dismissed"] is True
    assert (await get_task(maker, c)).parsed_result["dismissed"] is True


async def test_undo_restores_exactly_the_batch(client, user_auth, acct, maker):
    a = await add_task(maker, user_auth, unl_parsed(), type="sms")
    b = await add_task(maker, user_auth, unl_parsed(), type="email")
    earlier = await add_task(maker, user_auth, unl_parsed(), type="sms")
    assert (await post(client, user_auth, f"/review/tasks/{earlier}/dismiss")).status_code == 200  # before the batch
    await post(client, user_auth, "/review/dismiss-many", body(("unlinked", a), ("unlinked", b)))
    live = await add_task(maker, user_auth, unl_parsed(), type="sms")  # never dismissed
    resp = await post(client, user_auth, "/review/undismiss-many", body(("unlinked", a), ("unlinked", b), ("unlinked", live)))
    data = resp.json()
    assert sorted(r["id"] for r in data["restored"]) == sorted([a, b])
    assert [s["id"] for s in data["skipped"]] == [live]
    for t in (a, b):
        p = (await get_task(maker, t)).parsed_result
        assert not any(k in p for k in ("dismissed", "dismissed_at", "dismissed_by", "dismiss_reason"))
        assert p["unlinked_reason"] == "no_account_match"
    assert (await get_task(maker, earlier)).parsed_result["dismissed"] is True  # not in the batch: untouched
    pending = {i["id"] for i in (await client.get("/review/pending", headers=H(user_auth))).json()}
    assert {a, b, live} <= pending and earlier not in pending


async def test_undo_never_touches_transactions_or_receipts(client, user_auth, acct, maker):
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    _, ptask = await potential(client, user_auth, maker, acct)
    await post(client, user_auth, "/review/dismiss-many", body(("transaction", tx_id), ("potential_match", ptask)))
    data = (await post(client, user_auth, "/review/undismiss-many", body(("transaction", tx_id), ("potential_match", ptask)))).json()
    assert data["restored"] == [] and len(data["skipped"]) == 2
    assert (await get_tx(maker, tx_id)).status == "discarded"
    assert (await get_task(maker, ptask)).parsed_result["dismissed"] is True


async def test_task_before_transaction_in_one_batch(client, user_auth, acct, maker):
    # The user's duplicate lock is taken once, before the first row lock, whatever order the items come in.
    unl = await add_task(maker, user_auth, unl_parsed(), type="sms")
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    data = (await post(client, user_auth, "/review/dismiss-many", body(("unlinked", unl), ("transaction", tx_id)))).json()
    assert {d["id"] for d in data["dismissed"]} == {unl, tx_id} and data["skipped"] == []
    assert (await get_tx(maker, tx_id)).status == "discarded"
