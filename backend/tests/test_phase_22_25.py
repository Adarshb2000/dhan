"""Phase 22.25 - an order mail's shown state follows its child receipt (the payment books, or the owner answers in Review).

Mocked providers only. Made-up names and ids."""

from sqlalchemy import event

from app.models import AITask
from tests.test_phase_18_1 import acct, drain, maker, task_of, txs, uid  # noqa: F401
from tests.test_phase_22_21 import H, children, debit, order_mail  # noqa: F401
from tests.test_phase_22_23 import NEW_ANSWER, dismissed_order, find
from tests.test_phase_22_24 import inbox_for, listed, one

MATCHED = "An order mail: matched to its payment automatically"
POSSIBLE = "An order mail: possibly the payment you made, waiting in Review for your answer"
NOT_MATCHED = "An order mail: not matched to a payment"
WAITING = "An order mail with no card or account number"


async def shown(client, user_auth, mail_task, message) -> tuple[str, str, str]:
    """(Processing reason, Inbox message summary, Inbox list summary) for one mail."""
    item = (await client.get(f"/ai/tasks/{mail_task}", headers=H(user_auth))).json()
    return item["reason"], (await one(client, user_auth, message))["summary"], (await listed(client, user_auth))[str(message)]["summary"]


async def waiting_mail(client, user_auth, maker, **over):
    mail = await order_mail(maker, user_auth, merchant="Domino's", **{**NEW_ANSWER, **over})
    assert (await task_of(maker, mail)).parsed_result["order_state"] == "waiting"
    return mail, await inbox_for(maker, user_auth, mail)


async def test_the_payment_booking_later_turns_waiting_into_matched(client, user_auth, maker, acct):
    mail, message = await waiting_mail(client, user_auth, maker)
    for text in await shown(client, user_auth, mail, message):
        assert text.startswith(WAITING)
    await debit(maker, user_auth)
    assert (await task_of(maker, mail)).parsed_result["order_state"] == "waiting"  # the stored one is not rewritten
    assert await shown(client, user_auth, mail, message) == (MATCHED, MATCHED, MATCHED)


async def test_a_possible_match_answered_same_reads_matched(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    mail = await dismissed_order(maker, user_auth, day="2025-12-04", at="2025-12-04T10:00:00+00:00")
    message = await inbox_for(maker, user_auth, mail)
    assert (await find(client, user_auth, mail)).status_code == 200
    assert await shown(client, user_auth, mail, message) == (POSSIBLE, POSSIBLE, POSSIBLE)
    (child,) = await children(maker)
    assert (await client.post(f"/review/tasks/{child.id}/merge", headers=H(user_auth))).status_code == 200
    assert await shown(client, user_auth, mail, message) == (MATCHED, MATCHED, MATCHED)


async def test_a_possible_match_answered_not_this_one_reads_not_matched(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    mail = await dismissed_order(maker, user_auth, day="2025-12-04", at="2025-12-04T10:00:00+00:00")
    message = await inbox_for(maker, user_auth, mail)
    assert (await find(client, user_auth, mail)).status_code == 200
    (child,) = await children(maker)
    assert (await client.post(f"/review/tasks/{child.id}/dismiss", headers=H(user_auth))).status_code == 200
    assert await shown(client, user_auth, mail, message) == (NOT_MATCHED, NOT_MATCHED, NOT_MATCHED)


async def test_a_waiting_mail_dismissed_in_review_reads_not_matched(client, user_auth, maker, acct):
    mail, message = await waiting_mail(client, user_auth, maker)
    (child,) = await children(maker)
    assert (await client.post(f"/review/tasks/{child.id}/dismiss", headers=H(user_auth))).status_code == 200
    assert await shown(client, user_auth, mail, message) == (NOT_MATCHED, NOT_MATCHED, NOT_MATCHED)


async def test_find_its_payment_then_a_later_debit_reads_matched_in_the_inbox(client, user_auth, maker, acct):
    mail = await dismissed_order(maker, user_auth)
    message = await inbox_for(maker, user_auth, mail)
    assert (await find(client, user_auth, mail)).status_code == 200
    assert (await one(client, user_auth, message))["summary"].startswith(WAITING)
    await debit(maker, user_auth)
    got = await one(client, user_auth, message)
    assert got["summary"] == MATCHED and got["can_find_payment"] is False
    assert (await listed(client, user_auth))[str(message)]["summary"] == MATCHED


async def test_an_undone_merge_reads_waiting_again(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    mail = await order_mail(maker, user_auth, merchant="Domino's", **NEW_ANSWER)
    message = await inbox_for(maker, user_auth, mail)
    assert (await one(client, user_auth, message))["summary"] == MATCHED
    (child,) = await children(maker)
    assert (await client.post(f"/review/tasks/{child.id}/unmerge", headers=H(user_auth))).status_code == 200
    assert (await one(client, user_auth, message))["summary"].startswith(WAITING)


async def test_a_missing_child_falls_back_to_the_stored_state(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    mail = await order_mail(maker, user_auth, merchant="Domino's", **NEW_ANSWER)
    message = await inbox_for(maker, user_auth, mail)
    (child,) = await children(maker)
    async with maker() as s:
        await s.delete(await s.get(AITask, child.id))
        await s.commit()
    assert await shown(client, user_auth, mail, message) == (MATCHED, MATCHED, MATCHED)  # stored "merged"


async def test_the_query_counts_do_not_grow_with_rows(client, user_auth, maker, acct, test_engine):
    async def count_of(call) -> int:
        n = 0

        def bump(*args, **kwargs):
            nonlocal n
            n += 1

        event.listen(test_engine.sync_engine, "before_cursor_execute", bump)
        try:
            await call()
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", bump)
        return n

    async def inbox():
        await listed(client, user_auth)

    async def processing():
        assert (await client.get("/ai/tasks", headers=H(user_auth))).status_code == 200

    await waiting_mail(client, user_auth, maker)
    few = (await count_of(inbox), await count_of(processing))
    for _ in range(4):
        await waiting_mail(client, user_auth, maker)
    assert (await count_of(inbox), await count_of(processing)) == few
