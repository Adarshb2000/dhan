"""Phase 19.1 - internal transfers and card bill payments: exact pairing rules, Review, undo, totals.

The mindset is adversarial: a wrong automatic pairing is the worst outcome, so most tests try to make the rules pair
two things that only look alike (friends paying the same amount, two cards, refunds, EMI debits, cash withdrawals,
other currencies, another user's money)."""

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai import duplicates as dup
from app.ai import transfers
from app.ai.llm.mock_provider import MockProvider
from app.ai.service import _default_category_id
from app.config import settings
from app.models import AITask, DuplicatePair, Transaction, TransactionComponent, TransactionEvidence, TransferSuggestion
from tests.test_phase_16_2 import csv_with, make_account, upload_ok
from tests.test_phase_18_1 import drain, evidence, sms, task_of, txs

D = Decimal


@pytest.fixture(autouse=True)
def _secrets_key(monkeypatch):
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def acct(client, user_auth):
    return await make_account(client, user_auth["headers"], name="HDFC Savings", last_four_digits="1234", opening_balance="100000.00")


@pytest_asyncio.fixture
async def acct_b(client, user_auth):
    return await make_account(client, user_auth["headers"], name="ICICI Savings", last_four_digits="5678", bank_name="ICICI")


@pytest_asyncio.fixture
async def card(client, user_auth):
    return await make_account(client, user_auth["headers"], type="credit_card", name="HDFC Card", last_four_digits="4321")


@pytest_asyncio.fixture
async def card2(client, user_auth):
    return await make_account(client, user_auth["headers"], type="credit_card", name="Axis Card", last_four_digits="8765")


@pytest_asyncio.fixture
async def wallet(client, user_auth):
    return await make_account(client, user_auth["headers"], type="wallet", name="Paytm Wallet", last_four_digits="9999")


def uid(user_auth) -> uuid.UUID:
    return uuid.UUID(user_auth["user"]["id"])


def H(user_auth):
    return user_auth["headers"]


def ist(day: int, hour: int = 12, month: int = 12, year: int = 2025) -> datetime:
    return datetime(year, month, day, hour, tzinfo=timezone(timedelta(hours=5, minutes=30))).astimezone(timezone.utc)


async def book(
    maker, user_auth, account, direction, amount, when, desc="Payee", *, rrn=None, marker=None, named=None,
    status="confirmed", source="sms", currency="INR", settle=True, text="", allow_auto=True, user_id=None,
):
    """A transaction as the pipeline would have left it (with its primary evidence), then the pairing hook."""
    user_id = user_id or uid(user_auth)
    async with maker() as s:
        await dup.lock_user(s, user_id)
        debit = direction == "debit"
        category = await _default_category_id(s, user_id, "expense" if debit else "income")
        tx = Transaction(
            user_id=user_id, date=when, description=desc, total_amount=D(amount), currency=currency,
            type="expense" if debit else "income", source_account_id=uuid.UUID(account["id"]) if debit else None,
            destination_account_id=None if debit else uuid.UUID(account["id"]), status=status, ai_source=source,
            time_precision="day", time_source="statement",
        )
        s.add(tx)
        await s.flush()
        s.add(TransactionComponent(transaction_id=tx.id, category_id=category, amount=D(amount)))
        s.add(TransactionEvidence(
            user_id=user_id, transaction_id=tx.id, kind={"sms": "sms", "statement": "statement_row"}.get(source, "sms"),
            link="primary", amount=D(amount), currency=currency, direction=direction, account_id=uuid.UUID(account["id"]),
            occurred_at=when, time_precision="day", time_source="statement", rrn=rrn, merchant=desc,
            pay_marker=marker, named_last_four=named,
        ))
        await s.flush()
        settled = await transfers.settle(s, tx.id, allow_auto=allow_auto, text=text) if settle else None
        await s.commit()
        return tx.id, settled


async def all_txs(maker) -> list[Transaction]:
    return await txs(maker)


async def by_type(maker, kind):
    return [t for t in await all_txs(maker) if t.type == kind]


async def suggestions(maker):
    async with maker() as s:
        return list((await s.execute(select(TransferSuggestion))).scalars())


async def get_tx(maker, tx_id) -> Transaction:
    async with maker() as s:
        return (await s.execute(select(Transaction).where(Transaction.id == tx_id))).scalar_one()


async def components_of(maker, tx_id):
    async with maker() as s:
        return list((await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == tx_id))).scalars())


# ------------------------------------------------------------------ the fixed text rules


def test_card_payment_words_in_a_debit_counterparty():
    assert transfers.read_markers("Rs.9985 debited from a/c XX1111 to CRED Club (UPI Ref No 1)", "CRED Club", "debit", ("1111",))[0] == "card"
    assert transfers.read_markers("UPI-CRED-cred.club@axisb-UTIB0000100", None, "debit", (), whole=True)[0] == "card"
    assert transfers.read_markers("HDFCCARDPAYMENT 4321", None, "debit", (), whole=True)[0] == "card"
    assert transfers.read_markers("ICICI CCPAY", None, "debit", (), whole=True)[0] == "card"
    assert transfers.read_markers("Credit card payment HDFC", None, "debit", (), whole=True)[0] == "card"
    assert transfers.read_markers("BILLDESK PAYMENT", None, "debit", (), whole=True)[0] == "biller"
    assert transfers.read_markers("BBPS BILL", "BBPS BILL", "debit", ())[0] == "biller"


def test_look_alike_words_are_not_markers():
    for text in ("Credited to your account", "Swiggy order", "Credit Suisse", "Discredit", "Recreation club", "Netflix"):
        assert transfers.read_markers(text, None, "debit", ())[0] is None
    # a promo footer after the sentence break is not the payee
    short = "Rs.500 debited from a/c XX1111 to SWIGGY on 05-12-25. Pay your credit card bill with CRED and win rewards"
    assert transfers.read_markers(short, "SWIGGY", "debit", ("1111",))[0] is None
    assert transfers.read_markers(short, "SWIGGY", "debit", ("1111",), whole=True)[0] == "card"  # only a statement line is read whole


def test_payment_received_words_on_a_card_credit_and_the_refund_veto():
    for text in (
        "Payment of Rs.10,000.00 received on your HDFC Bank Credit Card XX4321",
        "Thank you for your payment of Rs 10,000",
        "PAYMENT RECEIVED - THANK YOU",
    ):
        assert transfers.read_markers(text, None, "credit", ("4321",))[0] == "received", text
    for text in (
        "Refund of Rs.9,985 from Amazon credited to your card",
        "Reversal of payment received",
        "Cashback of Rs.50 credited",
        "Payment received refund",
        "Merchant refund AMAZON",
    ):
        assert transfers.read_markers(text, None, "credit", ("4321",))[0] is None, text


def test_the_named_card_is_the_one_number_that_is_not_the_account_own():
    assert transfers.read_markers("debited from a/c **1234 to CRED card XX4321", "CRED", "debit", ("1234",))[1] == "4321"
    assert transfers.read_markers("payment to card ending 4321", "CRED", "debit", ("1234",))[1] == "4321"
    assert transfers.read_markers("debited from a/c **1234 to CRED", "CRED", "debit", ("1234",))[1] is None
    assert transfers.read_markers("card XX4321 and card XX8765", "CRED", "debit", ("1234",))[1] is None  # two: ambiguous
    assert transfers.read_markers("Avl Bal 1234.50 on 12-05", "CRED", "debit", ("1234",))[1] is None


# ------------------------------------------------------------------ rule 1: a shared reference


async def test_shared_reference_pairs_in_either_arrival_order(maker, user_auth, acct, acct_b):
    for order in ("debit first", "credit first"):
        async with maker() as s:  # a clean slate for the second order
            await s.execute(Transaction.__table__.delete())
            await s.commit()
        legs = [("debit", acct), ("credit", acct_b)]
        if order == "credit first":
            legs.reverse()
        results = [await book(maker, user_auth, a, d, "500.00", ist(5, 10 if d == "debit" else 11), "Self transfer", rrn="123456789012") for d, a in legs]
        assert results[0][1] is None and results[1][1].record["rule"] == "shared_ref" and results[1][1].record["auto"] is True
        (tx,) = await all_txs(maker)
        assert tx.type == "transfer" and tx.total_amount == D("500.00")
        assert str(tx.source_account_id) == acct["id"] and str(tx.destination_account_id) == acct_b["id"]
        assert await components_of(maker, tx.id) == [] and tx.pair_snapshot["auto"] is True
        rows = await evidence(maker)
        assert sorted(r.link for r in rows) == ["primary", "transfer_leg"] and {r.transaction_id for r in rows} == {tx.id}


async def test_same_amount_with_different_references_never_pairs(maker, user_auth, acct, acct_b):
    await book(maker, user_auth, acct, "debit", "500.00", ist(5), rrn="111111111111")
    _, settled = await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), rrn="222222222222")
    assert settled is None and [t.type for t in await all_txs(maker)] == ["expense", "income"] and await suggestions(maker) == []


async def test_a_reference_four_days_apart_is_not_paired(maker, user_auth, acct, acct_b):
    await book(maker, user_auth, acct, "debit", "500.00", ist(1), rrn="111111111111")
    _, settled = await book(maker, user_auth, acct_b, "credit", "500.00", ist(6), rrn="111111111111")
    assert settled is None or settled.record is None


async def test_a_shared_reference_with_another_amount_never_pairs(maker, user_auth, acct, acct_b):
    await book(maker, user_auth, acct, "debit", "500.00", ist(5), rrn="111111111111")
    _, settled = await book(maker, user_auth, acct_b, "credit", "499.00", ist(5), rrn="111111111111")
    assert settled is None or settled.record is None
    assert {t.type for t in await all_txs(maker)} == {"expense", "income"}


async def test_the_reference_pairs_end_to_end_from_two_sms(client, maker, user_auth, acct, acct_b):
    await sms(maker, user_auth, "Rs.500.00 debited from a/c **1234 on 05-12-25 to VPA self@icici (UPI Ref No 123456789012)", received="2025-12-05T10:00:00+00:00")
    await drain(maker)
    credit = await sms(
        maker, user_auth, "Rs.500.00 credited to a/c **5678 on 05-12-25 by VPA self@hdfc (UPI Ref No 123456789012)", received="2025-12-05T10:01:00+00:00"
    )
    await drain(maker)
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and str(tx.source_account_id) == acct["id"] and str(tx.destination_account_id) == acct_b["id"]
    task = await task_of(maker, credit)
    assert task.linked_transaction_id == tx.id and task.parsed_result["transfer_pair"]["rule"] == "shared_ref"
    shown = {i["id"]: i for i in (await client.get("/ai/tasks", headers=H(user_auth))).json()}[str(credit)]
    assert shown["outcome"] == "transaction" and shown["transaction_id"] == str(tx.id)
    assert shown["reason"].startswith("Paired as a transfer with ") and "same reference 1234...012" in shown["reason"]
    assert "undo_transfer" in shown["actions"]
    undone = await client.post(f"/ai/tasks/{credit}/undo-transfer", headers=H(user_auth))
    assert undone.status_code == 200, undone.text
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]
    assert "undo_transfer" not in undone.json()["actions"] and undone.json()["transaction_id"] != str(tx.id)
    again = await client.post(f"/ai/tasks/{credit}/undo-transfer", headers=H(user_auth))
    assert again.status_code == 409


async def test_wallet_top_up_from_a_bank_is_a_transfer_only_with_the_reference(maker, user_auth, acct, wallet):
    await book(maker, user_auth, acct, "debit", "1000.00", ist(5), "Paytm top up", rrn="333333333333")
    _, settled = await book(maker, user_auth, wallet, "credit", "1000.00", ist(5), "Added to wallet", rrn="333333333333")
    assert settled.record["rule"] == "shared_ref"
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and str(tx.destination_account_id) == wallet["id"]


async def test_wallet_top_up_without_a_reference_goes_to_review(maker, user_auth, acct, wallet):
    await book(maker, user_auth, acct, "debit", "1000.00", ist(5), "Paytm top up")
    _, settled = await book(maker, user_auth, wallet, "credit", "1000.00", ist(5), "Added to wallet")
    assert settled.record is None and settled.suggested.rule == "equal_amount"
    assert {t.type for t in await all_txs(maker)} == {"expense", "income"}


# ------------------------------------------------------------------ rule 4: only a suggestion


async def test_same_amount_same_day_without_a_reference_is_a_suggestion_never_a_pairing(client, maker, user_auth, acct, acct_b):
    a, _ = await book(maker, user_auth, acct, "debit", "500.00", ist(5), "Sharma Stores")
    b, settled = await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), "Friend")
    assert settled.suggested.rule == "equal_amount" and settled.record is None
    assert {t.type for t in await all_txs(maker)} == {"expense", "income"}  # friends paying the same amount stay what they were
    pending = (await client.get("/review/pending", headers=H(user_auth))).json()
    (card_item,) = [i for i in pending if i["kind"] == "possible_transfer"]
    assert card_item["id"] == str(b) and card_item["transfer"]["other"]["transaction_id"] == str(a)
    assert "nothing in the messages links them" in card_item["reason_text"]
    assert (await client.get("/review/count", headers=H(user_auth))).json() == {"pending": 1}


async def test_not_a_transfer_is_remembered_and_the_pair_is_never_asked_again(client, maker, user_auth, acct, acct_b):
    a, _ = await book(maker, user_auth, acct, "debit", "500.00", ist(5), "Sharma Stores")
    b, _ = await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), "Friend")
    resp = await client.post(f"/review/transfers/{b}/not-a-transfer", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert await suggestions(maker) == []
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(DuplicatePair))).scalar_one() == 1
    # approving, editing or any later look at the same two transactions asks nothing
    async with maker() as s:
        await dup.lock_user(s, uid(user_auth))
        assert await transfers.settle(s, b, allow_auto=False) is None
        assert await transfers.settle(s, a, allow_auto=False) is None
        await s.commit()
    assert (await client.get("/review/count", headers=H(user_auth))).json() == {"pending": 0}


async def test_transfer_between_my_accounts_pairs_them_and_undo_restores_both(client, maker, user_auth, acct, acct_b):
    a, _ = await book(maker, user_auth, acct, "debit", "500.00", ist(5), "To Rahul")
    b, _ = await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), "From Rahul")
    resp = await client.post(f"/review/transfers/{b}/pair", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    (tx,) = await all_txs(maker)
    assert tx.id == a and tx.type == "transfer" and tx.pair_snapshot["auto"] is False
    info = (await client.get(f"/review/transfers/{a}", headers=H(user_auth))).json()
    assert info["auto"] is False and "From Rahul" in info["with_label"] and info["completed"] is False
    assert await suggestions(maker) == []
    undone = await client.post(f"/review/transfers/{a}/undo", headers=H(user_auth))
    assert undone.status_code == 200, undone.text
    after = await all_txs(maker)
    assert sorted(t.type for t in after) == ["expense", "income"]
    kept = next(t for t in after if t.id == a)
    assert str(kept.source_account_id) == acct["id"] and kept.destination_account_id is None and kept.pair_snapshot is None
    assert [c.amount for c in await components_of(maker, a)] == [D("500.00")]
    income = next(t for t in after if t.type == "income")
    assert str(income.destination_account_id) == acct_b["id"] and income.description == "From Rahul"
    # the pair was remembered: the two are not suggested again
    async with maker() as s:
        await dup.lock_user(s, uid(user_auth))
        assert await transfers.settle(s, income.id, allow_auto=False) is None
        await s.commit()


async def test_accept_refuses_when_the_other_side_is_gone(client, maker, user_auth, acct, acct_b):
    a, _ = await book(maker, user_auth, acct, "debit", "500.00", ist(5), "To Rahul")
    b, _ = await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), "From Rahul")
    async with maker() as s:
        tx = (await s.execute(select(Transaction).where(Transaction.id == a))).scalar_one()
        tx.status = "discarded"
        await s.commit()
    resp = await client.post(f"/review/transfers/{b}/pair", headers=H(user_auth))
    assert resp.status_code in (404, 409)
    assert {t.type for t in await all_txs(maker)} == {"expense", "income"}
    # and the stale card is not shown any more
    assert not [i for i in (await client.get("/review/pending", headers=H(user_auth))).json() if i["kind"] == "possible_transfer"]


async def test_a_suggestion_does_not_hide_a_transaction_whose_other_side_was_discarded(client, maker, user_auth, acct, acct_b):
    a, _ = await book(maker, user_auth, acct, "debit", "500.00", ist(5), "To Rahul", status="pending_review")
    b, _ = await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), "From Rahul", status="pending_review")
    async with maker() as s:
        (await s.execute(select(Transaction).where(Transaction.id == a))).scalar_one().status = "discarded"
        await s.commit()
    kinds = [i["kind"] for i in (await client.get("/review/pending", headers=H(user_auth))).json()]
    assert kinds == ["transaction"]  # the credit is back as a plain pending card, not lost
    assert (await client.get("/review/count", headers=H(user_auth))).json() == {"pending": 1}


async def test_a_cash_withdrawal_is_never_paired_with_a_credit(maker, user_auth, acct, acct_b):
    # Phase 22.9: it moves to Cash instead; the deposit that looks like its other side stays an income.
    await book(maker, user_auth, acct, "debit", "5000.00", ist(5), "ATM Withdrawal", rrn="444444444444", text="Rs 5000 withdrawn at ATM withdrawal")
    _, settled = await book(maker, user_auth, acct_b, "credit", "5000.00", ist(5), "Deposit", rrn="444444444444")
    assert settled is None or (settled.record is None and settled.suggested is None)
    own = [t for t in await all_txs(maker) if "cash_rollup" not in (t.pair_snapshot or {})]  # not the month's Cash line
    assert sorted(t.type for t in own) == ["income", "transfer"]
    assert [t.pair_snapshot["rule"] for t in await by_type(maker, "transfer")] == ["atm_cash"]


async def test_a_cash_withdrawal_arriving_second_is_never_paired_either(maker, user_auth, acct, acct_b):
    await book(maker, user_auth, acct_b, "credit", "5000.00", ist(5), "Deposit", rrn="444444444444")
    _, settled = await book(maker, user_auth, acct, "debit", "5000.00", ist(5), "ATM", rrn="444444444444", text="ATM withdrawal of Rs 5000")
    assert settled is not None and settled.record is not None and settled.record["rule"] == "atm_cash"
    own = [t for t in await all_txs(maker) if "cash_rollup" not in (t.pair_snapshot or {})]
    assert sorted(t.type for t in own) == ["income", "transfer"]


async def test_different_currencies_never_pair(maker, user_auth, acct, client):
    resp = await client.post("/accounts", json={"name": "USD Acct", "type": "bank", "currency": "USD", "last_four_digits": "7777"}, headers=H(user_auth))
    assert resp.status_code == 201, resp.text
    usd_acct = resp.json()
    await book(maker, user_auth, acct, "debit", "500.00", ist(5), rrn="555555555555")
    _, settled = await book(maker, user_auth, usd_acct, "credit", "500.00", ist(5), rrn="555555555555", currency="USD")
    assert settled is None
    assert {t.type for t in await all_txs(maker)} == {"expense", "income"}


async def test_two_legs_on_one_account_never_pair(maker, user_auth, acct):
    await book(maker, user_auth, acct, "debit", "500.00", ist(5), rrn="666666666666")
    _, settled = await book(maker, user_auth, acct, "credit", "500.00", ist(5), rrn="666666666666")
    assert settled is None


async def test_another_users_money_is_never_a_partner(client, maker, user_auth, acct, acct_b):
    other = await client.post("/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"})
    assert other.status_code == 201
    other_headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
    other_acct = await make_account(client, other_headers, name="Other Savings", last_four_digits="9876")
    me = await client.get("/auth/me", headers=other_headers)
    other_id = uuid.UUID(me.json()["id"])
    await book(maker, user_auth, acct, "debit", "500.00", ist(5), rrn="777777777777")
    _, settled = await book(maker, user_auth, other_acct, "credit", "500.00", ist(5), rrn="777777777777", user_id=other_id)
    assert settled is None
    assert {t.type for t in await all_txs(maker)} == {"expense", "income"}


async def test_a_brokerage_or_casino_leg_is_never_paired(client, maker, user_auth, acct):
    resp = await client.post("/accounts", json={"name": "Zerodha", "type": "brokerage", "currency": "INR"}, headers=H(user_auth))
    assert resp.status_code == 201, resp.text
    broker = resp.json()
    await book(maker, user_auth, acct, "debit", "500.00", ist(5), rrn="888888888888")
    _, settled = await book(maker, user_auth, broker, "credit", "500.00", ist(5), rrn="888888888888")
    assert settled is None


async def test_a_split_leg_is_never_paired(client, maker, user_auth, acct, acct_b):
    a, _ = await book(maker, user_auth, acct, "debit", "500.00", ist(5), rrn="999999999991")
    async with maker() as s:
        from app.models import Split

        comp = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == a))).scalar_one()
        s.add(Split(transaction_id=a, component_id=comp.id, person_name="Friend", amount=D("100.00"), type="owed_to_me"))
        await s.commit()
    _, settled = await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), rrn="999999999991")
    assert settled is None
    assert {t.type for t in await all_txs(maker)} == {"expense", "income"}


# ------------------------------------------------------------------ rule 2: a card bill payment


async def cred_pair(maker, user_auth, acct, card, *, debit="9985.00", credit="10000.00", debit_marker="card", credit_marker="received", credit_day=6):
    d, _ = await book(maker, user_auth, acct, "debit", debit, ist(5, 10), "CRED Club", marker=debit_marker)
    c, settled = await book(maker, user_auth, card, "credit", credit, ist(credit_day, 9), "PAYMENT RECEIVED", marker=credit_marker)
    return d, c, settled


async def test_cred_pays_a_little_less_than_the_bill_and_the_difference_is_a_reward(client, maker, user_auth, acct, card):
    d, c, settled = await cred_pair(maker, user_auth, acct, card)
    assert settled.record["rule"] == "card_payment" and settled.record["reward"] == "15.00"
    transfer = await by_type(maker, "transfer")
    income = await by_type(maker, "income")
    assert len(transfer) == 1 and transfer[0].total_amount == D("9985.00") and transfer[0].id == d
    assert str(transfer[0].source_account_id) == acct["id"] and str(transfer[0].destination_account_id) == card["id"]
    assert transfer[0].date == ist(5, 10)  # the day the money left
    (reward,) = income
    assert reward.total_amount == D("15.00") and str(reward.destination_account_id) == card["id"]
    assert reward.description == "Card payment reward via CRED Club" and reward.pair_snapshot == {"reward_of": str(d)}
    (component,) = await components_of(maker, reward.id)
    async with maker() as s:
        from app.models import Category

        path = (await s.execute(select(Category.path).where(Category.id == component.category_id))).scalar_one()
    assert path == "income/refunds-and-cashback"
    assert len(await all_txs(maker)) == 2
    # Undo restores both original transactions and removes the reward.
    undone = await client.post(f"/review/transfers/{d}/undo", headers=H(user_auth))
    assert undone.status_code == 200, undone.text
    after = await all_txs(maker)
    assert sorted((t.type, t.total_amount) for t in after) == [("expense", D("9985.00")), ("income", D("10000.00"))]
    assert not [t for t in after if t.description.startswith("Card payment reward")]
    restored_income = next(t for t in after if t.type == "income")
    assert str(restored_income.destination_account_id) == card["id"] and restored_income.date == ist(6, 9)


async def test_an_exact_card_payment_has_no_reward(maker, user_auth, acct, card):
    d, c, settled = await cred_pair(maker, user_auth, acct, card, debit="10000.00")
    assert settled.record["reward"] is None
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and tx.total_amount == D("10000.00")


async def test_the_credit_may_arrive_first(maker, user_auth, acct, card):
    c, _ = await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    d, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    assert settled.record["rule"] == "card_payment"
    income = await by_type(maker, "income")
    (transfer,) = await by_type(maker, "transfer")
    assert transfer.id == c and transfer.total_amount == D("9985.00") and transfer.date == ist(5, 10)
    assert str(transfer.source_account_id) == acct["id"] and str(transfer.destination_account_id) == card["id"]
    assert [t.total_amount for t in income] == [D("15.00")]


async def test_one_and_a_half_percent_is_only_a_suggestion(client, maker, user_auth, acct, card):
    d, c, settled = await cred_pair(maker, user_auth, acct, card, debit="9850.00")
    assert settled.record is None and settled.suggested.rule == "card_band" and settled.suggested.reward == D("150.00")
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]
    pending = (await client.get("/review/pending", headers=H(user_auth))).json()
    (item,) = [i for i in pending if i["kind"] == "possible_transfer"]
    assert item["transfer"]["reward_amount"] == "150.00" or D(item["transfer"]["reward_amount"]) == D("150.00")


async def test_the_user_may_accept_a_wide_card_pair_and_the_reward_line_follows(client, maker, user_auth, acct, card):
    d, c, settled = await cred_pair(maker, user_auth, acct, card, debit="9850.00")
    assert "more than 1% apart" in settled.suggested.reason
    resp = await client.post(f"/review/transfers/{c}/pair", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert sorted((t.type, t.total_amount) for t in await all_txs(maker)) == [("income", D("150.00")), ("transfer", D("9850.00"))]
    assert (await client.post(f"/review/transfers/{d}/undo", headers=H(user_auth))).status_code == 200
    assert sorted((t.type, t.total_amount) for t in await all_txs(maker)) == [("expense", D("9850.00")), ("income", D("10000.00"))]


async def test_a_gap_beyond_five_percent_is_not_even_suggested(maker, user_auth, acct, card):
    d, c, settled = await cred_pair(maker, user_auth, acct, card, debit="9000.00")
    assert settled is None


async def test_the_card_credit_never_smaller_than_the_debit_pairs_as_a_card_payment(maker, user_auth, acct, card):
    # the bank sent MORE than the card shows credited: not a CRED discount, never automatic
    d, c, settled = await cred_pair(maker, user_auth, acct, card, debit="10100.00", credit="10000.00")
    assert settled is None  # neither automatic nor suggested: the bank cannot have sent more than the card received
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]


async def test_two_equal_card_credits_go_to_review(maker, user_auth, acct, card):
    await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    await book(maker, user_auth, card, "credit", "10000.00", ist(6, 14), "PAYMENT RECEIVED", marker="received")
    d, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    assert settled.record is None and settled.suggested.rule == "card_payment" and settled.suggested.ambiguous
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income", "income"]


async def test_two_equal_debits_go_to_review(maker, user_auth, acct, card):
    await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 15), "CRED Club", marker="card")
    c, settled = await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    assert settled.record is None and settled.suggested.ambiguous
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "expense", "income"]


async def test_a_refund_on_the_card_is_not_a_payment_received(maker, user_auth, acct, card):
    assert transfers.read_markers("Refund of Rs.9,985 from Amazon", None, "credit", ("4321",))[0] is None
    d, c, settled = await cred_pair(maker, user_auth, acct, card, credit_marker=None)
    assert settled.record is None and settled.suggested.rule == "card_band"  # the shape fits, the wording does not: Review
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]


async def test_an_emi_debit_is_not_a_card_payment(maker, user_auth, acct, card):
    d, c, settled = await cred_pair(maker, user_auth, acct, card, debit_marker=None, debit="10000.00")
    assert settled.record is None
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]


async def test_the_card_credit_a_day_late_beyond_the_lag_is_not_paired(maker, user_auth, acct, card):
    d, c, settled = await cred_pair(maker, user_auth, acct, card, credit_day=9)
    assert settled is None  # four days later: neither automatic nor suggested
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]


async def test_the_card_credit_before_the_debit_is_not_a_payment_for_it(maker, user_auth, acct, card):
    await book(maker, user_auth, card, "credit", "10000.00", ist(3, 9), "PAYMENT RECEIVED", marker="received")
    _, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    assert settled is None or settled.record is None


async def test_a_billdesk_debit_is_only_a_suggestion_never_automatic(maker, user_auth, acct, card):
    await book(maker, user_auth, acct, "debit", "5000.00", ist(5, 10), "BILLDESK", marker="biller")
    _, settled = await book(maker, user_auth, card, "credit", "5000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    assert settled.record is None and settled.suggested is not None  # a bill-pay word pays any biller
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]


async def test_no_income_category_means_review_for_a_reward(client, maker, user_auth, acct, card):
    async with maker() as s:  # a user who deleted every income category
        from app.models import Category

        await s.execute(Category.__table__.delete().where(Category.path.like("income%")))
        await s.commit()
    d, c, settled = await cred_pair(maker, user_auth, acct, card)
    assert settled.record is None and settled.suggested.rule == "card_payment"
    assert "no income category" in settled.suggested.reason
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]


# ------------------------------------------------------------------ rule 3: a card bill with only the bank side fed


async def test_a_cred_debit_naming_one_card_is_a_transfer_to_that_card(client, maker, user_auth, acct, card, card2):
    await sms(
        maker, user_auth, "Rs.9985.00 debited from a/c **1234 on 05-12-25 to CRED Club card XX4321 (UPI Ref No 1)",
        received="2025-12-05T10:00:00+00:00",
    )
    await drain(maker)
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and str(tx.destination_account_id) == card["id"] and tx.total_amount == D("9985.00")
    assert tx.pair_snapshot["one_sided"] is True and tx.pair_snapshot["rule"] == "card_named"
    assert await components_of(maker, tx.id) == []
    info = (await client.get(f"/review/transfers/{tx.id}", headers=H(user_auth))).json()
    assert info["one_sided"] is True and info["completed"] is False and info["with_label"] == "HDFC Card"


async def test_the_cards_own_payment_received_completes_it_instead_of_booking_twice(client, maker, user_auth, acct, card):
    d, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card", named="4321")
    assert settled.record["rule"] == "card_named"
    c, settled2 = await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    assert settled2.record["reward"] == "15.00"
    (transfer,) = await by_type(maker, "transfer")
    assert transfer.id == d and transfer.total_amount == D("9985.00") and transfer.pair_snapshot["gone"]["total_amount"] == "10000.00"
    assert [t.total_amount for t in await by_type(maker, "income")] == [D("15.00")]
    assert len(await all_txs(maker)) == 2
    # Undo takes the card's message back out and leaves the payment to the card.
    assert (await client.post(f"/review/transfers/{d}/undo", headers=H(user_auth))).status_code == 200
    after = await all_txs(maker)
    assert sorted((t.type, t.total_amount) for t in after) == [("income", D("10000.00")), ("transfer", D("9985.00"))]
    kept = next(t for t in after if t.type == "transfer")
    assert kept.pair_snapshot["one_sided"] is True and "gone" not in kept.pair_snapshot
    # a second undo returns the original expense and never pairs it again by itself
    assert (await client.post(f"/review/transfers/{d}/undo", headers=H(user_auth))).status_code == 200
    final = await all_txs(maker)
    assert sorted(t.type for t in final) == ["expense", "income"]


async def test_a_marker_naming_the_second_of_two_cards_goes_to_that_card(maker, user_auth, acct, card, card2):
    d, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card", named="8765")
    assert settled.record["rule"] == "card_named"
    (tx,) = await all_txs(maker)
    assert str(tx.destination_account_id) == card2["id"]


async def test_a_marker_with_no_unique_card_asks_which_card(client, maker, user_auth, acct, card, card2):
    d, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    assert settled.record is None and settled.suggested.rule == "card_pick"
    (tx,) = await all_txs(maker)
    assert tx.type == "expense"
    (item,) = [i for i in (await client.get("/review/pending", headers=H(user_auth))).json() if i["kind"] == "possible_transfer"]
    assert item["reason_text"] == "Looks like a card bill payment. Which card was it?"
    assert {c["name"] for c in item["transfer"]["cards"]} == {"HDFC Card", "Axis Card"} and item["transfer"]["other"] is None
    wrong = await client.post(f"/review/transfers/{d}/to-card", json={"card_account_id": str(uuid.uuid4())}, headers=H(user_auth))
    assert wrong.status_code == 409
    not_card = await client.post(f"/review/transfers/{d}/to-card", json={"card_account_id": acct["id"]}, headers=H(user_auth))
    assert not_card.status_code == 409
    resp = await client.post(f"/review/transfers/{d}/to-card", json={"card_account_id": card2["id"]}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and str(tx.destination_account_id) == card2["id"] and tx.pair_snapshot["auto"] is False
    assert (await client.post(f"/review/transfers/{d}/undo", headers=H(user_auth))).status_code == 200
    (tx,) = await all_txs(maker)
    assert tx.type == "expense" and await suggestions(maker) == []


async def test_not_a_card_bill_is_never_suggested_again(client, maker, user_auth, acct, card, card2):
    d, _ = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    assert (await client.post(f"/review/transfers/{d}/not-a-transfer", headers=H(user_auth))).status_code == 200
    async with maker() as s:
        await dup.lock_user(s, uid(user_auth))
        assert await transfers.settle(s, d, allow_auto=False) is None
        await s.commit()
    assert await suggestions(maker) == []


async def test_a_card_bill_word_without_any_credit_card_asks_nothing(maker, user_auth, acct):
    _, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    assert settled is None


async def test_a_generic_bill_word_never_asks_which_card(maker, user_auth, acct, card, card2):
    _, settled = await book(maker, user_auth, acct, "debit", "1800.00", ist(5, 10), "BBPS Electricity", marker="biller")
    assert settled is None


async def test_the_named_card_in_another_currency_is_not_a_target(client, maker, user_auth, acct):
    resp = await client.post("/accounts", json={"name": "USD Card", "type": "credit_card", "currency": "USD", "last_four_digits": "4321"}, headers=H(user_auth))
    assert resp.status_code == 201
    _, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card", named="4321")
    assert settled is None


# ------------------------------------------------------------------ nothing automatic outside the pipeline


async def test_a_manual_entry_is_only_ever_a_suggestion(client, maker, user_auth, acct, acct_b):
    h = H(user_auth)
    cats = (await client.get("/categories", headers=h)).json()
    exp = next(c for c in cats if c["path"] == "expenses/miscellaneous/other")
    inc = next(c for c in cats if c["path"] == "income/other-income")
    first = await client.post("/transactions", json={
        "date": "2025-12-05T10:00:00Z", "description": "To Rahul", "total_amount": "500.00", "currency": "INR", "type": "expense",
        "source_account_id": acct["id"], "components": [{"category_id": exp["id"], "amount": "500.00"}]}, headers=h)
    assert first.status_code == 201, first.text
    second = await client.post("/transactions", json={
        "date": "2025-12-05T11:00:00Z", "description": "From Rahul", "total_amount": "500.00", "currency": "INR", "type": "income",
        "destination_account_id": acct_b["id"], "components": [{"category_id": inc["id"], "amount": "500.00"}]}, headers=h)
    assert second.status_code == 201, second.text
    assert {t.type for t in await all_txs(maker)} == {"expense", "income"}
    (sug,) = await suggestions(maker)
    assert str(sug.tx_id) == second.json()["id"] and sug.rule == "equal_amount"


async def test_an_approve_only_suggests_and_never_pairs(client, maker, user_auth, acct, acct_b):
    a, _ = await book(maker, user_auth, acct, "debit", "500.00", ist(5), "To Rahul", rrn="123123123123", settle=False, status="pending_review")
    b, _ = await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), "From Rahul", rrn="123123123123", settle=False, status="pending_review")
    resp = await client.post(f"/review/transactions/{a}/approve", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert {t.type for t in await all_txs(maker)} == {"expense", "income"}  # a shared reference, but approval never moves money
    (sug,) = await suggestions(maker)
    assert sug.rule == "shared_ref" and sug.tx_id == a


async def test_discarding_does_not_suggest(client, maker, user_auth, acct, acct_b):
    a, _ = await book(maker, user_auth, acct, "debit", "500.00", ist(5), "To Rahul", settle=False, status="pending_review")
    await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), "From Rahul", settle=False, status="pending_review")
    assert (await client.post(f"/review/transactions/{a}/discard", headers=H(user_auth))).status_code == 200
    assert await suggestions(maker) == []


# ------------------------------------------------------------------ Phase 18 and 19 together


async def test_a_duplicate_copy_of_a_paired_leg_is_absorbed_into_the_transfer(client, maker, user_auth, acct, acct_b):
    debit = "Rs.500.00 debited from a/c **1234 on 05-12-25 to VPA self@icici (UPI Ref No 123456789012)"
    await sms(maker, user_auth, debit, received="2025-12-05T10:00:00+00:00")
    await sms(maker, user_auth, "Rs.500.00 credited to a/c **5678 on 05-12-25 by VPA self@hdfc (UPI Ref No 123456789012)", received="2025-12-05T10:01:00+00:00")
    await drain(maker)
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer"
    again = await sms(maker, user_auth, debit, received="2025-12-05T10:00:03+00:00")  # the forwarder's retry
    await drain(maker)
    (still,) = await all_txs(maker)
    assert still.id == tx.id and still.type == "transfer" and still.total_amount == D("500.00")
    task = await task_of(maker, again)
    assert task.linked_transaction_id == tx.id and task.parsed_result["duplicate_of"]["rule"] in ("identical_sms", "upi_ref")
    rows = await evidence(maker)
    assert sorted(r.link for r in rows) == ["duplicate", "primary", "transfer_leg"] and {r.transaction_id for r in rows} == {tx.id}
    # the transfer is still undoable with the copy in it
    assert (await client.post(f"/review/transfers/{tx.id}/undo", headers=H(user_auth))).status_code == 200
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]


# ------------------------------------------------------------------ statements


async def test_a_statement_row_is_only_ever_a_suggestion_because_it_waits_for_review(client, maker, user_auth, acct, acct_b, session):
    h = H(user_auth)
    await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), "From Self", rrn="123456789012")
    body = await upload_ok(client, h, acct["id"], "s.csv", csv_with(["05/12/2025,UPI/P2A/123456789012/SELF,500.00,"]))
    resp = await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    assert resp.status_code == 200, resp.text
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]  # a pending row never merges by itself
    (sug,) = await suggestions(maker)
    assert sug.rule == "shared_ref" and "waits for your review" in sug.reason
    assert (await client.post(f"/review/transfers/{sug.tx_id}/pair", headers=h)).status_code == 200
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and str(tx.source_account_id) == acct["id"] and str(tx.destination_account_id) == acct_b["id"]


async def test_a_card_statement_payment_row_is_not_booked_again_after_the_sms_paired(client, maker, user_auth, acct, card):
    h = H(user_auth)
    d, c, settled = await cred_pair(maker, user_auth, acct, card)
    assert settled.record["reward"] == "15.00"
    body = await upload_ok(client, h, card["id"], "s.csv", csv_with(["06/12/2025,PAYMENT RECEIVED - THANK YOU,,10000.00"]))
    resp = await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    assert resp.status_code == 200, resp.text
    assert sorted((t.type, t.total_amount) for t in await all_txs(maker)) == [("income", D("15.00")), ("transfer", D("9985.00"))]


async def test_a_card_statement_credit_is_suggested_against_the_bank_debit_and_accepted_with_the_reward(client, maker, user_auth, acct, card):
    h = H(user_auth)
    await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    body = await upload_ok(client, h, card["id"], "s.csv", csv_with(["06/12/2025,PAYMENT RECEIVED - THANK YOU,,10000.00"]))
    assert (await client.post(f"/statements/imports/{body['id']}/apply", headers=h)).status_code == 200
    (sug,) = await suggestions(maker)
    assert sug.rule == "card_payment" and sug.reward_amount == D("15.00")
    assert (await client.post(f"/review/transfers/{sug.tx_id}/pair", headers=h)).status_code == 200
    assert sorted((t.type, t.total_amount) for t in await all_txs(maker)) == [("income", D("15.00")), ("transfer", D("9985.00"))]


async def test_a_card_statement_refund_row_never_pairs_with_a_bank_debit(client, maker, user_auth, acct, card):
    h = H(user_auth)
    await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    body = await upload_ok(client, h, card["id"], "s.csv", csv_with(["06/12/2025,REFUND AMAZON PAYMENT RECEIVED,,9985.00"]))
    assert (await client.post(f"/statements/imports/{body['id']}/apply", headers=h)).status_code == 200
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]  # to Review, never automatic


# ------------------------------------------------------------------ totals


async def test_dashboard_totals_drop_by_the_paired_amount_and_the_reward_is_income(client, maker, user_auth, acct, card, monkeypatch):
    monkeypatch.setattr("app.dashboard.router._today", lambda: date(2025, 12, 15))
    h = H(user_auth)

    async def summary():
        return (await client.get("/dashboard/summary?period=monthly", headers=h)).json()["current"]

    d, _ = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card", settle=False)
    c, _ = await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received", settle=False)
    before = await summary()
    assert D(before["spent"]) == D("9985.00") and D(before["income"]) == D("10000.00")
    async with maker() as s:
        await dup.lock_user(s, uid(user_auth))
        settled = await transfers.settle(s, c)
        await s.commit()
    assert settled.record["rule"] == "card_payment"
    after = await summary()
    assert D(after["spent"]) == D("0") and D(after["income"]) == D("15.00")  # both dropped by the paired amount; the reward stays income
    cats = (await client.get("/categories/tree/aggregated?from=2025-12-01&to=2025-12-31", headers=h)).json()
    def amounts(node):  # every value except ids, which are random UUIDs and may contain "9985"
        if isinstance(node, dict):
            for k, v in node.items():
                if k != "id" and not k.endswith("_id"):
                    yield from amounts(v)
        elif isinstance(node, list):
            for v in node:
                yield from amounts(v)
        else:
            yield str(node)

    assert not any("9985" in v for v in amounts(cats))
    undone = await client.post(f"/review/transfers/{d}/undo", headers=H(user_auth))
    assert undone.status_code == 200
    restored = await summary()
    assert D(restored["spent"]) == D("9985.00") and D(restored["income"]) == D("10000.00")


async def test_balances_stay_right_through_pairing_and_undo(client, maker, user_auth, acct, card):
    h = H(user_auth)

    async def balance(account):
        return D((await client.get(f"/accounts/{account['id']}", headers=h)).json()["balance"])

    d, c, settled = await cred_pair(maker, user_auth, acct, card)
    assert await balance(acct) == D("100000.00") - D("9985.00")
    assert await balance(card) == D("9985.00") + D("15.00")  # money in on the card: the transfer and the reward
    assert (await client.post(f"/review/transfers/{d}/undo", headers=h)).status_code == 200
    assert await balance(acct) == D("100000.00") - D("9985.00")
    assert await balance(card) == D("10000.00")


# ------------------------------------------------------------------ the lock


async def test_every_entry_point_takes_the_user_lock_first(monkeypatch, client, maker, user_auth, acct, acct_b):
    order = []
    real = dup.lock_user

    async def spying(session, user_id, **kw):
        order.append("lock")
        return await real(session, user_id, **kw)

    monkeypatch.setattr(dup, "lock_user", spying)
    a, _ = await book(maker, user_auth, acct, "debit", "500.00", ist(5), "To Rahul")
    b, _ = await book(maker, user_auth, acct_b, "credit", "500.00", ist(5), "From Rahul")
    order.clear()
    for path in (f"/review/transfers/{b}/not-a-transfer",):
        assert (await client.post(path, headers=H(user_auth))).status_code == 200
    assert order == ["lock"]
    order.clear()
    resp = await client.post("/transactions", json={
        "date": "2025-12-05T10:00:00Z", "description": "x", "total_amount": "5.00", "currency": "INR", "type": "expense",
        "source_account_id": acct["id"], "components": [{"category_id": (await client.get("/categories", headers=H(user_auth))).json()[-1]["id"], "amount": "5.00"}]},
        headers=H(user_auth))
    assert order == ["lock"], resp.text


# ------------------------------------------------------------------ migration


async def test_migration_0011_round_trips_and_keeps_transfer_legs_as_plain_copies(monkeypatch):
    from tests import test_release_prep as release_prep

    monkeypatch.setattr(release_prep, "SCRATCH_DB", "paisa_migration_scratch_191")
    db_url = await release_prep._scratch_db(create=True)
    try:
        for args in (("upgrade", "head"), ("check",)):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            user, bank, tx = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            await conn.execute("INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1, 'x', 'n', 'INR', 'u1')", user)
            await conn.execute(
                "INSERT INTO accounts (id, user_id, name, type, currency, opening_balance, last_four_digits, is_active)"
                " VALUES ($1, $2, 'Bank', 'bank', 'INR', 0, '1234', true)", bank, user,
            )
            await conn.execute(
                "INSERT INTO transactions (id, user_id, date, description, total_amount, currency, exchange_rate, type, source_account_id,"
                " status, ai_source, pair_snapshot) VALUES ($1, $2, '2025-12-05 00:00+00', 'T', 5, 'INR', 1, 'transfer', $3, 'confirmed', 'sms', '{\"original\": {}}'::jsonb)",
                tx, user, bank,
            )
            await conn.execute(
                "INSERT INTO transaction_evidence (id, user_id, transaction_id, kind, link, amount, currency, direction, occurred_at, time_precision, merge, pay_marker)"
                " VALUES (gen_random_uuid(), $1, $2, 'sms', 'transfer_leg', 5, 'INR', 'credit', '2025-12-05 00:00+00', 'day', '{\"rule\": \"x\"}'::jsonb, 'received')",
                user, tx,
            )
            with pytest.raises(Exception):  # the constraint still refuses any other link value
                await conn.execute(
                    "INSERT INTO transaction_evidence (id, user_id, transaction_id, kind, link, amount, currency, direction, occurred_at, time_precision)"
                    " VALUES (gen_random_uuid(), $1, $2, 'sms', 'nonsense', 5, 'INR', 'credit', '2025-12-05 00:00+00', 'day')", user, tx,
                )
        finally:
            await conn.close()
        assert release_prep._alembic(db_url, "downgrade", "0010").returncode == 0
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            row = await conn.fetchrow("SELECT link, merge FROM transaction_evidence")
            assert row["link"] == "duplicate" and row["merge"] is None  # still there, no longer undoable
            assert await conn.fetchval("SELECT to_regclass('transfer_suggestions')") is None
        finally:
            await conn.close()
        proc = release_prep._alembic(db_url, "upgrade", "head")
        assert proc.returncode == 0, proc.stdout + proc.stderr
    finally:
        await release_prep._scratch_db(create=False)


# ------------------------------------------------------------------ concurrency


async def test_two_legs_booked_at_the_same_moment_pair_exactly_once(maker, user_auth, acct, acct_b):
    import asyncio

    results = await asyncio.gather(
        book(maker, user_auth, acct, "debit", "500.00", ist(5), "To self", rrn="121212121212"),
        book(maker, user_auth, acct_b, "credit", "500.00", ist(5), "From self", rrn="121212121212"),
    )
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and tx.total_amount == D("500.00")
    assert sum(1 for _, s in results if s is not None and s.record is not None) == 1
    rows = await evidence(maker)
    assert sorted(r.link for r in rows) == ["primary", "transfer_leg"]
    assert await suggestions(maker) == []
