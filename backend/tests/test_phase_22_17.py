"""Phase 22.17 - reward and gift-card credits are money in; "Set balance" moves opening_balance. Made-up wording, except
AMAZON_MAIL: the real Amazon Pay reward mail, verbatim but for the name."""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.ai import reward_credit
from app.ai.llm.mock_provider import MockProvider
from app.models import Account, Category, Transaction, TransactionComponent
from tests.test_investments import make_account
from tests.test_phase_18_1 import _secrets_key, card, drain, mail, maker, sms, task_of, txs, uid  # noqa: F401
from tests.test_phase_22_15 import second_user
from tests.test_phase_22_16 import H, leg, link, linked_wallet, possible, wallet, wallet_mail  # noqa: F401

D = Decimal

AMAZON = (
    "Thank you for using Amazon Pay ICICI Bank Credit Card. We have added reward points worth Rs 3,895.00 to your Amazon "
    "Pay balance 'Gifts and Credits'. Received / Amount / Amazon Pay eGift Card Rs 3,895.00 / Reference ID XYZ123"
)
AMAZON_MAIL = """Hi Customer,
Thank you for using Amazon Pay ICICI Bank Credit Card. We have added reward points basis your last month's billing cycle to your Amazon Pay balance 'Gifts and Credits'.
Received    Amount
Amazon Pay eGift Card    ₹3,895.00
Reference ID    6014889982878619
Expiry date    13-Dec-2029
Issued by    Pine Labs Private Limited
View Statement
         These reward points can be used to shop on Amazon and 100+ Amazon Pay partner merchants.
For shopping on Amazon, Prime members get unlimited 5% reward points and Non-Prime members get 3% reward points. On paying bills at Amazon and using at 100+ Amazon Pay partner merchants, every transaction gives you 2% reward points. For all other transactions, you get 1% reward points. What's more, these points never expire!
If you have any questions with regards to usage of this card, please visit www.amazon.in/help. Continue shopping using Amazon Pay ICICI Credit Card and get rewarded on all your purchases.
How to use the Gift Card balance?
You can use your Amazon Pay balance for subsequent purchases on www.amazon.in till expiry.
If you have any questions please visit www.amazon.in/help to call or e-mail us from the Customer Service box from the right side of the page.
Terms and Conditions
 Recharges     DTH     Bills     Rewards     More
"""
BANK_SMS = "Dear Customer, cashback of Rs 50.00 has been credited to your A/c XX4321 on 05-12-26."
CRED = "Cashback of Rs 25 has been credited to your CRED wallet. Keep paying bills on CRED."
EGIFT = "You received an Amazon Pay eGift Card worth Rs 500.00 from a friend. Reference ID ABC987."
MATCH = [AMAZON, AMAZON_MAIL, BANK_SMS, CRED, EGIFT, "Rs 100 bonus points have been added to your wallet balance."]

NEGATIVE = [
    "Rs 450.00 spent on your Zenith Bank Credit Card ending 4321 at Corner Shop. Earn 5X reward points on every spend!",
    "Your card statement for Nov 2026: total amount due Rs 5,000. Reward points earned this month: 120. Reward points credited: 10.",
    "Rs 500 debited from A/c XX4321 at Shop. Cashback of Rs 5 will be credited within 7 days.",
    "Thank you for using your Credit Card. Order total Rs 149 for Netflix. You will earn reward points.",
    "Thank you for using Zenith Bank Credit Card at Corner Shop. Txn of Rs 450.00 on card 4321.",
    "Rs 5,000.00 credited to A/c XX4321 on 05-12-26.",
    # The real mail's footer words veto only next to an amount; these spends and statements still veto.
    "Your card XX4321 was used at Corner Shop on 12-12-26 for INR 1,234.00. 12 reward points credited.",
    "You purchased Rs 999 at Store. 10 bonus points added to your wallet balance.",
    "INR 2,000 paid to Merchant via Pay Wallet. Cashback of Rs 20 credited to your wallet balance.",
    "Your Zenith Bank Credit Card Statement for Nov 2026 is ready. Reward points added: 120. Total Amount Due INR 5,000",
    "Your e-statement is ready. 120 reward points have been credited.",
    "Payment of Rs 5,000 received on your card. 50 reward points added.",
    AMAZON_MAIL.replace("View Statement", "Your card statement for Nov 2026 is ready"),
    "",
]


def read(type_="debit", merchant="Amazon Pay", amount="3895.00"):
    return {"amount": amount, "type": type_, "last_four_digits": "4321", "merchant": merchant, "date": "2026-12-14", "currency": "INR"}


# ------------------------------------------------------------------ the rule


@pytest.mark.parametrize("text", MATCH)
def test_reward_credits_match(text):
    assert reward_credit.is_reward_credit(text)


@pytest.mark.parametrize("text", NEGATIVE)
def test_spends_statements_and_empty_do_not_match(text):
    assert not reward_credit.is_reward_credit(text)


def test_thank_you_for_using_alone_does_not_veto():
    assert reward_credit.is_reward_credit(AMAZON) and "Thank you for using" in AMAZON


async def reward_leaf(maker, user_id):
    async with maker() as s:
        return (await s.execute(select(Category.id).where(Category.user_id == user_id, Category.path == "income/refunds-and-cashback"))).scalar_one()


async def test_model_debit_read_is_forced_to_a_credit_with_the_cashback_category(client, maker, user_auth, card):
    tid = await mail(maker, user_auth, AMAZON, subject="Reward points added")
    await drain(maker, MockProvider({"": read("debit")}))
    assert (await task_of(maker, tid)).linked_transaction_id is not None
    (tx,) = await txs(maker)
    assert tx.type == "income" and str(tx.destination_account_id) == card["id"] and tx.source_account_id is None
    assert tx.total_amount == D("3895.00") and tx.category_source == "rule"
    async with maker() as s:
        comps = list((await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == tx.id))).scalars())
    assert [c.category_id for c in comps] == [await reward_leaf(maker, uid(user_auth))]


async def test_reward_sms_is_a_credit_too(client, maker, user_auth, card):
    tid = await sms(maker, user_auth, body=BANK_SMS, sender="HDFCBK")
    await drain(maker, MockProvider({"": read("debit", "Bank", "50.00")}))
    (tx,) = await txs(maker)
    assert tx.type == "income" and tx.category_source == "rule" and (await task_of(maker, tid)).linked_transaction_id == tx.id


async def test_a_real_spend_stays_a_spend(client, maker, user_auth, card):
    await mail(maker, user_auth, NEGATIVE[0], subject="Card alert")
    await drain(maker, MockProvider({"": read("debit", "Corner Shop", "450.00")}))
    (tx,) = await txs(maker)
    assert tx.type == "expense" and tx.category_source != "rule"


# ------------------------------------------------------------------ set balance


async def add_tx(maker, user_id, *, source=None, dest=None, amount="100.00", status="confirmed"):
    async with maker() as s:
        s.add(
            Transaction(
                user_id=user_id, date=datetime(2026, 12, 1, tzinfo=timezone.utc), description="x", total_amount=D(amount),
                currency="INR", type="expense" if source else "income", source_account_id=source, destination_account_id=dest,
                status=status, time_precision="day",
            )
        )
        await s.commit()


async def opening(maker, account_id):
    async with maker() as s:
        return (await s.execute(select(Account.opening_balance).where(Account.id == account_id))).scalar_one()


async def test_bank_set_balance_moves_the_opening_balance(client, maker, user_auth):
    acc = await make_account(client, user_auth["headers"], type="bank", name="B", opening_balance="1000.00")
    aid = uuid.UUID(acc["id"])
    await add_tx(maker, uid(user_auth), dest=aid, amount="200.00")  # balance 1200
    r = await client.post(f"/accounts/{aid}/set-balance", json={"balance": "5000.00"}, headers=user_auth["headers"])
    assert r.status_code == 200, r.text
    assert D(r.json()["balance"]) == D("5000.00")
    assert await opening(maker, aid) == D("4800.00")
    assert D((await client.get(f"/accounts/{aid}", headers=user_auth["headers"])).json()["balance"]) == D("5000.00")
    assert len(await txs(maker)) == 1  # no transaction made


async def test_credit_card_owed_is_a_negative_balance(client, maker, user_auth):
    acc = await make_account(client, user_auth["headers"], type="credit_card", name="C", opening_balance="0.00")
    aid = uuid.UUID(acc["id"])
    await add_tx(maker, uid(user_auth), source=aid, amount="300.00")  # balance -300
    r = await client.post(f"/accounts/{aid}/set-balance", json={"balance": "-4200.50"}, headers=user_auth["headers"])
    assert D(r.json()["balance"]) == D("-4200.50")
    assert await opening(maker, aid) == D("-3900.50")


async def test_preview_counts_pending_review_items(client, maker, user_auth):
    acc = await make_account(client, user_auth["headers"], type="bank", name="B")
    aid = uuid.UUID(acc["id"])
    await add_tx(maker, uid(user_auth), dest=aid, amount="10.00", status="pending_review")
    await add_tx(maker, uid(user_auth), source=aid, amount="20.00", status="pending_review")
    await add_tx(maker, uid(user_auth), dest=aid, amount="30.00")
    body = (await client.get(f"/accounts/{aid}/set-balance", headers=user_auth["headers"])).json()
    assert body["pending_count"] == 2 and D(body["balance"]) == D("30.00")
    r = await client.post(f"/accounts/{aid}/set-balance", json={"balance": "0"}, headers=user_auth["headers"])
    assert r.json()["pending_count"] == 2 and D(r.json()["balance"]) == D("0.00")


async def test_set_balance_is_owner_scoped(client, maker, user_auth):
    acc = await make_account(client, user_auth["headers"], type="bank", name="B")
    _, other = await second_user(client)
    assert (await client.post(f"/accounts/{acc['id']}/set-balance", json={"balance": "5"}, headers=other)).status_code == 404
    assert (await client.get(f"/accounts/{acc['id']}/set-balance", headers=other)).status_code == 404
    assert await opening(maker, uuid.UUID(acc["id"])) == D("0.00")


async def test_a_balance_too_large_for_the_column_is_refused(client, maker, user_auth):
    acc = await make_account(client, user_auth["headers"], type="bank", name="B", opening_balance="10.00")
    for value in ("1e20", "10000000000000"):
        r = await client.post(f"/accounts/{acc['id']}/set-balance", json={"balance": value}, headers=user_auth["headers"])
        assert r.status_code == 422, r.text
    assert await opening(maker, uuid.UUID(acc["id"])) == D("10.00")
    r = await client.post(f"/accounts/{acc['id']}/set-balance", json={"balance": "NaN"}, headers=user_auth["headers"])
    assert r.status_code == 422


@pytest.mark.parametrize("kind", ["deposit", "cash"])
async def test_derived_accounts_are_refused(client, maker, user_auth, kind):
    acc = await make_account(client, user_auth["headers"], type=kind, name="D")
    r = await client.post(f"/accounts/{acc['id']}/set-balance", json={"balance": "5"}, headers=user_auth["headers"])
    assert r.status_code == 422


async def test_splits_account_is_refused(client, maker, user_auth):
    async with maker() as s:
        splits = (await s.execute(select(Account).where(Account.user_id == uid(user_auth), Account.type == "splits"))).scalars().first()
    if splits is None:
        pytest.skip("no splits account seeded")
    r = await client.post(f"/accounts/{splits.id}/set-balance", json={"balance": "5"}, headers=user_auth["headers"])
    assert r.status_code == 422


# ------------------------------------------------------------------ with a sender link (22.16)

REF = "6014889982878619"  # the Reference ID in AMAZON_MAIL: the mock model's key


def reward_read(**over):
    return {"amount": "3895.00", "merchant": "Amazon Pay eGift Card", "iso_day": "2026-12-13", **over}


async def components(maker, tx_id):
    async with maker() as s:
        return list((await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == tx_id))).scalars())


async def test_the_real_reward_mail_books_to_the_linked_wallet_as_a_credit(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    tid = await wallet_mail(maker, user_auth, body=AMAZON_MAIL, txn=REF, **reward_read())  # the model read a debit
    (tx,) = [t for t in await txs(maker) if t.ai_task_id == tid]
    assert tx.type == "income" and tx.destination_account_id == uuid.UUID(wallet["id"]) and tx.source_account_id is None
    assert tx.total_amount == D("3895.00") and tx.category_source == "rule"
    assert [c.category_id for c in await components(maker, tx.id)] == [await reward_leaf(maker, uid(user_auth))]
    result = (await task_of(maker, tid)).parsed_result
    assert result["linked_by_sender"] is True and result["type"] == "credit" and result["reward_credit"] is True
    # A card debit of the same amount is never its linked twin: the directions differ.
    await leg(maker, user_auth, amount="3895.00", day="2026-12-13")
    assert await possible(client, user_auth) == []


async def test_a_waiting_reward_mail_stays_a_credit_when_the_link_is_made_later(client, user_auth, maker, wallet):
    tid = await wallet_mail(maker, user_auth, body=AMAZON_MAIL, txn=REF, **reward_read())
    task = await task_of(maker, tid)
    assert task.linked_transaction_id is None and task.parsed_result["unlinked_reason"] == "no_account_match"
    assert task.parsed_result["type"] == "credit" and task.parsed_result["reward_credit"] is True  # stored for the re-check
    await link(client, user_auth, wallet, tid)
    resp = await client.post("/review/recheck", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json()["matched"] == 1
    (tx,) = [t for t in await txs(maker) if t.ai_task_id == tid]
    assert tx.type == "income" and tx.destination_account_id == uuid.UUID(wallet["id"]) and tx.category_source == "rule"
    assert [c.category_id for c in await components(maker, tx.id)] == [await reward_leaf(maker, uid(user_auth))]


async def test_without_the_cashback_leaf_the_credit_still_books_with_the_amount_and_merchant(client, user_auth, maker, card):
    async with maker() as s:
        leaf = (await s.execute(select(Category).where(Category.user_id == uid(user_auth), Category.path == "income/refunds-and-cashback"))).scalar_one()
        leaf.path = "income/renamed-by-owner"
        await s.commit()
    tid = await mail(maker, user_auth, AMAZON, subject="Reward points added")
    await drain(maker, MockProvider({"": read("debit", "Amazon Pay eGift Card")}))
    (tx,) = await txs(maker)
    assert (await task_of(maker, tid)).linked_transaction_id == tx.id
    assert tx.type == "income" and tx.total_amount == D("3895.00") and tx.description == "Amazon Pay eGift Card"
    assert tx.category_source != "rule"  # no Refunds & Cashback leaf: the usual income rules or the default
    (comp,) = await components(maker, tx.id)
    assert comp.category_id is not None
