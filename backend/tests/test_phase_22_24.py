"""Phase 22.24 - "Find its payment" in the Inbox: the list and the message carry task_id and can_find_payment.

Mocked providers only. Made-up names and ids."""

import uuid

from sqlalchemy import event, select

from app.models import AITask, InboxMessage, MailAlias, User
from tests.test_phase_18_1 import acct, drain, maker, task_of, txs, uid  # noqa: F401
from tests.test_phase_22_21 import H, children, debit, order_mail  # noqa: F401
from tests.test_phase_22_23 import dismissed_order, find
from tests.test_review import register_other


async def inbox_for(maker, user_auth, task_id) -> uuid.UUID:
    async with maker() as s:
        alias = (await s.execute(select(MailAlias).where(MailAlias.user_id == uid(user_auth)))).scalars().first()
        if alias is None:
            alias = MailAlias(user_id=uid(user_auth), local_part=f"a{uuid.uuid4().hex[:10]}")
            s.add(alias)
            await s.flush()
        key_id = (await s.execute(select(User.mail_key_id).where(User.id == uid(user_auth)))).scalar_one()
        msg = InboxMessage(
            user_id=uid(user_auth), alias_id=alias.id, size_bytes=1, key_id=key_id or uuid.uuid4(), kind="mail",
            meta_sealed=b"x", raw_sealed=b"x", ai_task_id=task_id, status="processed",
        )
        s.add(msg)
        await s.commit()
        return msg.id


async def listed(client, user_auth) -> dict:
    resp = await client.get("/mail/messages", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    return {i["id"]: i for i in resp.json()["items"]}


async def one(client, user_auth, message_id) -> dict:
    resp = await client.get(f"/mail/messages/{message_id}", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_the_list_and_the_message_say_which_mails_can_find_a_payment(client, user_auth, maker, acct):
    dismissed = await dismissed_order(maker, user_auth)
    named = await dismissed_order(maker, user_auth, last_four_digits="9999")
    otp = await dismissed_order(maker, user_auth)
    chained = await dismissed_order(maker, user_auth)
    async with maker() as s:
        t = await s.get(AITask, otp)
        t.parsed_result = {**t.parsed_result, "dismiss_reason": "otp"}
        t = await s.get(AITask, chained)
        t.parsed_result = {**t.parsed_result, "receipt_task_ids": [str(uuid.uuid4())]}
        await s.commit()
    ids = {
        name: await inbox_for(maker, user_auth, task)
        for name, task in (("dismissed", dismissed), ("named", named), ("otp", otp), ("chained", chained))
    }
    rows = await listed(client, user_auth)
    assert {n: rows[str(m)]["can_find_payment"] for n, m in ids.items()} == {
        "dismissed": True, "named": False, "otp": False, "chained": False,
    }
    assert rows[str(ids["dismissed"])]["task_id"] == str(dismissed)
    for name, message in ids.items():
        got = await one(client, user_auth, message)
        assert got["can_find_payment"] is (name == "dismissed") and got["task_id"] is not None


async def test_another_users_message_is_not_visible(client, user_auth, maker, acct):
    mail = await dismissed_order(maker, user_auth)
    message = await inbox_for(maker, user_auth, mail)
    other = {"headers": await register_other(client)}
    assert (await client.get(f"/mail/messages/{message}", headers=other["headers"])).status_code == 404
    assert (await client.get("/mail/messages", headers=other["headers"])).json()["items"] == []


async def test_after_find_payment_the_summary_reads_the_order_state(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    mail = await dismissed_order(maker, user_auth)
    message = await inbox_for(maker, user_auth, mail)
    assert (await find(client, user_auth, mail)).status_code == 200
    got = await one(client, user_auth, message)
    assert got["summary"] == "An order mail: matched to its payment automatically" and got["can_find_payment"] is False
    assert (await listed(client, user_auth))[str(message)]["summary"] == got["summary"]


async def test_a_waiting_order_mail_reads_waiting(client, user_auth, maker, acct):
    mail = await dismissed_order(maker, user_auth)
    message = await inbox_for(maker, user_auth, mail)
    assert (await find(client, user_auth, mail)).status_code == 200
    assert (await one(client, user_auth, message))["summary"].startswith("An order mail with no card or account number")


async def test_the_list_query_count_does_not_grow_with_rows(client, user_auth, maker, acct, test_engine):
    async def count_for() -> int:
        n = 0

        def bump(*args, **kwargs):
            nonlocal n
            n += 1

        event.listen(test_engine.sync_engine, "before_cursor_execute", bump)
        try:
            await listed(client, user_auth)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", bump)
        return n

    await inbox_for(maker, user_auth, await dismissed_order(maker, user_auth))
    few = await count_for()
    for _ in range(4):
        await inbox_for(maker, user_auth, await dismissed_order(maker, user_auth))
    assert await count_for() == few


async def test_a_linked_a_queued_and_a_taskless_mail_offer_no_find_payment(client, user_auth, maker, acct):
    """Review follow-up: the spec's "linked one" case, plus a message with no task and a task still queued."""
    await debit(maker, user_auth)
    (tx,) = await txs(maker)
    linked = await dismissed_order(maker, user_auth)
    queued = await dismissed_order(maker, user_auth)
    async with maker() as s:
        (await s.get(AITask, linked)).linked_transaction_id = tx.id
        (await s.get(AITask, queued)).status = "queued"
        await s.commit()
    ids = {
        "linked": await inbox_for(maker, user_auth, linked),
        "queued": await inbox_for(maker, user_auth, queued),
        "none": await inbox_for(maker, user_auth, None),
    }
    rows = await listed(client, user_auth)
    assert {n: rows[str(m)]["can_find_payment"] for n, m in ids.items()} == {"linked": False, "queued": False, "none": False}
    assert rows[str(ids["none"])]["task_id"] is None and rows[str(ids["none"])]["summary"] == "Stored"
    for name, message in ids.items():
        assert (await one(client, user_auth, message))["can_find_payment"] is False, name
    assert (await find(client, user_auth, linked)).status_code == 409
