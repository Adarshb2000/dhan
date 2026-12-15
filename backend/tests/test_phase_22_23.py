"""Phase 22.23 - order mails are read as spending; "Find its payment" on a dismissed mail.

Mocked providers only. Made-up names and ids."""

import asyncio
import uuid

from app.ai.parsing import LLM_FIELDS_PROMPT
from app.models import AITask
from tests.test_phase_18_1 import _secrets_key, acct, card, drain, maker, sms, task_of, txs, uid  # noqa: F401
from tests.test_phase_22_21 import PAY_SENDER, H, add_address, children, count, debit, order_mail, pending, wallet  # noqa: F401
from tests.test_review import register_other

OLD_ANSWER = {"is_transaction": False, "type": "credit"}  # what the old prompt returned for an order mail
NEW_ANSWER = {"is_transaction": True, "type": "debit"}


async def dismissed_order(maker, user_auth, **over) -> uuid.UUID:
    return await order_mail(maker, user_auth, merchant="Domino's", **{**OLD_ANSWER, **over})


async def find(client, user_auth, task_id):
    return await client.post(f"/ai/tasks/{task_id}/find-payment", headers=H(user_auth))


def test_the_prompt_says_what_debit_and_an_order_mean():
    assert (
        '"type" ("debit" when the user paid or spent money, including an order or purchase; "credit" only when the user '
        'received money)' in LLM_FIELDS_PROMPT
    )
    assert "an order confirmation, invoice or receipt that shows a total paid is true; promotions, offers" in LLM_FIELDS_PROMPT


# ------------------------------------------------------------------ the new model answer files the order mail


async def test_an_order_mail_read_as_a_debit_attaches_to_the_card_payment_already_booked(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    mail = await order_mail(maker, user_auth, merchant="Domino's", **NEW_ANSWER)
    assert (await task_of(maker, mail)).parsed_result["order_state"] == "merged"
    assert [t.description for t in await txs(maker)] == ["Domino's"]


async def test_an_order_mail_arriving_first_waits_and_the_card_debit_picks_it_up(client, user_auth, maker, acct):
    mail = await order_mail(maker, user_auth, merchant="Domino's", **NEW_ANSWER)
    assert (await task_of(maker, mail)).parsed_result["order_state"] == "waiting"
    (child,) = await children(maker)
    assert child.parsed_result["unlinked_reason"] == "awaiting_payment"
    await debit(maker, user_auth)
    (child,) = await children(maker)
    assert child.parsed_result["merge"]["merged"] is True and child.matched_transaction_id is not None


# ------------------------------------------------------------------ Find its payment


async def test_a_dismissed_order_mail_offers_the_action_and_attaches_to_its_payment(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    mail = await dismissed_order(maker, user_auth)
    parent = await task_of(maker, mail)
    assert parent.parsed_result["dismissed"] is True and await children(maker) == []
    item = (await client.get(f"/ai/tasks/{mail}", headers=H(user_auth))).json()
    assert "find_payment" in item["actions"] and "to_review" in item["actions"]
    resp = await find(client, user_auth, mail)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "find_payment" not in body["actions"] and body["outcome"] != "dismissed"
    parent = await task_of(maker, mail)
    assert parent.parsed_result["order_state"] == "merged" and parent.parsed_result["order_by_user"] is True
    assert not parent.parsed_result.get("dismissed") and not parent.parsed_result.get("model_said_not_transaction")
    assert parent.parsed_result["type"] == "debit" and parent.parsed_result["is_transaction"] is True
    (tx,) = await txs(maker)
    assert tx.description == "Domino's"


async def test_with_no_payment_it_waits_and_a_later_debit_picks_it_up(client, user_auth, maker, acct):
    mail = await dismissed_order(maker, user_auth)
    assert (await find(client, user_auth, mail)).status_code == 200
    assert (await task_of(maker, mail)).parsed_result["order_state"] == "waiting"
    assert await count(client, user_auth) == 0
    await debit(maker, user_auth)
    (child,) = await children(maker)
    assert child.parsed_result["merge"]["merged"] is True


async def test_a_close_but_uncertain_payment_is_a_possible_match(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    mail = await dismissed_order(maker, user_auth, day="2025-12-04", at="2025-12-04T10:00:00+00:00")
    assert (await find(client, user_auth, mail)).status_code == 200
    assert (await task_of(maker, mail)).parsed_result["order_state"] == "possible"
    assert [i["kind"] for i in await pending(client, user_auth)] == ["potential_match"]


async def test_it_is_refused_where_the_mail_is_not_an_order(client, user_auth, maker, acct):
    otp = await dismissed_order(maker, user_auth)
    named = await dismissed_order(maker, user_auth, last_four_digits="9999")
    no_amount = await dismissed_order(maker, user_auth, amount="0.00")
    chained = await dismissed_order(maker, user_auth)
    text = await sms(maker, user_auth, "Rs.100.00 debited towards an OTP 123456")
    await drain(maker)
    async with maker() as s:
        t = await s.get(AITask, otp)
        t.parsed_result = {**t.parsed_result, "dismiss_reason": "otp"}
        t = await s.get(AITask, chained)
        t.parsed_result = {**t.parsed_result, "receipt_task_ids": [str(uuid.uuid4())]}
        await s.commit()
    for task_id in (otp, named, no_amount, chained, text):
        resp = await find(client, user_auth, task_id)
        assert resp.status_code == 409, (task_id, resp.text)
        assert "cannot be matched to a payment" in resp.json()["detail"]
    assert (await task_of(maker, named)).parsed_result["dismissed"] is True
    assert "find_payment" not in (await client.get(f"/ai/tasks/{named}", headers=H(user_auth))).json()["actions"]


async def test_one_already_filed_cannot_be_filed_again(client, user_auth, maker, acct):
    mail = await dismissed_order(maker, user_auth)
    assert (await find(client, user_auth, mail)).status_code == 200
    assert (await find(client, user_auth, mail)).status_code == 409
    assert len(await children(maker)) == 1


async def test_two_calls_at_once_file_once(client, user_auth, maker, acct):
    mail = await dismissed_order(maker, user_auth)
    first, second = await asyncio.gather(find(client, user_auth, mail), find(client, user_auth, mail))
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    assert len(await children(maker)) == 1


async def test_no_expense_category_leaves_the_dismissal_in_place(client, user_auth, maker, acct, monkeypatch):
    mail = await dismissed_order(maker, user_auth)

    async def none(*_a, **_k):
        return None

    monkeypatch.setattr("app.ai.service._default_category_id", none)
    resp = await find(client, user_auth, mail)
    assert resp.status_code == 409 and "cannot be matched to a payment" in resp.json()["detail"]
    parent = await task_of(maker, mail)
    assert parent.parsed_result["dismissed"] is True and "order_by_user" not in parent.parsed_result
    assert await children(maker) == []


async def test_another_users_task_is_not_found(client, user_auth, maker, acct):
    mail = await dismissed_order(maker, user_auth)
    other = await register_other(client)
    resp = await client.post(f"/ai/tasks/{mail}/find-payment", headers=other)
    assert resp.status_code == 404


# ------------------------------------------------------------------ review fixes


async def test_a_mail_the_order_path_never_files_does_not_offer_the_action(client, user_auth, maker, acct):
    receipt = await dismissed_order(maker, user_auth)
    reward = await dismissed_order(maker, user_auth)
    async with maker() as s:
        t = await s.get(AITask, receipt)
        t.parsed_result = {**t.parsed_result, "has_receipt_attachment": True}
        t = await s.get(AITask, reward)
        t.parsed_result = {**t.parsed_result, "reward_credit": True}
        await s.commit()
    for task_id in (receipt, reward):
        assert "find_payment" not in (await client.get(f"/ai/tasks/{task_id}", headers=H(user_auth))).json()["actions"]
        assert (await find(client, user_auth, task_id)).status_code == 409
    assert await children(maker) == []


async def test_a_linked_task_is_refused(client, user_auth, maker, acct):
    await debit(maker, user_auth)
    (tx,) = await txs(maker)
    mail = await dismissed_order(maker, user_auth)
    async with maker() as s:
        t = await s.get(AITask, mail)
        t.linked_transaction_id = tx.id
        await s.commit()
    assert (await find(client, user_auth, mail)).status_code == 409
    assert await children(maker) == [] and len(await txs(maker)) == 1


async def test_a_mail_whose_sender_now_links_an_account_books_nothing_and_says_why(client, user_auth, maker, wallet):
    mail = await dismissed_order(maker, user_auth, sender=PAY_SENDER, imported=True)
    await add_address(client, user_auth, wallet["id"])
    resp = await find(client, user_auth, mail)
    assert resp.status_code == 409 and "sender is linked to an account" in resp.json()["detail"]
    assert await txs(maker) == [] and await children(maker) == []
    t = await task_of(maker, mail)
    assert t.parsed_result["dismissed"] is True and t.linked_transaction_id is None and "order_by_user" not in t.parsed_result
