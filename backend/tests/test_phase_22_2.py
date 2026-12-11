"""Phase 22.2 - more than one card number on one account.

An account keeps its main last 4 and may list others (an add-on card). A message, receipt, statement marker or card
payment naming any of them is that account."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.accounts import numbers
from app.ai import transaction_matcher as matcher
from app.ai import transfers
from app.models import Account
from tests.test_phase_16_2 import make_account
from tests.test_ai_worker import reload_task
from tests.test_phase_17_4 import make_unmatched
from tests.test_phase_18_1 import drain, sms, task_of
from tests.test_review import register_other
from tests.test_phase_19_1 import (  # noqa: F401
    H, _secrets_key, acct, all_txs, book, card, ist, maker, uid,
)

D = Decimal


async def put(client, user_auth, account, **body):
    return await client.put(f"/accounts/{account['id']}", json=body, headers=H(user_auth))


def spend(four, merchant="AMAZON"):
    return f"Spent Rs.500.00 On HDFC Bank Card {four} At {merchant} On 2025-12-05:10:30:00"


# ------------------------------------------------------------------ the helper


def test_last_fours_main_first_and_combine():
    account = Account(last_four_digits="4321", other_last_fours=["5678", "9999"])
    assert numbers.last_fours(account) == ("4321", "5678", "9999")
    assert numbers.has_last_four(account, "5678") and not numbers.has_last_four(account, "1111")
    assert not numbers.has_last_four(account, None)
    assert numbers.combine(None, None) == () and numbers.combine("1", ["2"]) == ("1", "2")


# ------------------------------------------------------------------ validation


async def test_other_numbers_saved_and_returned(client, user_auth, card):
    r = await put(client, user_auth, card, other_last_fours=["5678", "9012"])
    assert r.status_code == 200 and r.json()["other_last_fours"] == ["5678", "9012"]
    assert r.json()["last_four_digits"] == "4321"
    got = (await client.get(f"/accounts/{card['id']}", headers=H(user_auth))).json()
    assert got["other_last_fours"] == ["5678", "9012"]
    # an unrelated edit keeps them; an empty list clears them
    assert (await put(client, user_auth, card, name="Renamed")).json()["other_last_fours"] == ["5678", "9012"]
    assert (await put(client, user_auth, card, other_last_fours=[])).json()["other_last_fours"] == []


@pytest.mark.parametrize(
    "others",
    [["5678", "5678"], ["4321"], ["12a4"], ["123"], ["12345"], [f"{1000 + i}" for i in range(9)], ["١٢٣٤"]],
)
async def test_invalid_other_numbers_are_422(client, user_auth, card, others):
    assert (await put(client, user_auth, card, other_last_fours=others)).status_code == 422
    assert (await client.get(f"/accounts/{card['id']}", headers=H(user_auth))).json()["other_last_fours"] == []


async def test_eight_other_numbers_are_allowed(client, user_auth, card):
    assert (await put(client, user_auth, card, other_last_fours=[f"{1000 + i}" for i in range(8)])).status_code == 200


async def test_others_need_a_main_number(client, user_auth):
    r = await client.post("/accounts", json={"name": "Cash", "type": "cash", "other_last_fours": ["5678"]}, headers=H(user_auth))
    assert r.status_code == 422
    ok = await client.post(
        "/accounts",
        json={"name": "Card", "type": "credit_card", "last_four_digits": "1111", "other_last_fours": ["5678"]},
        headers=H(user_auth),
    )
    assert ok.status_code == 201 and ok.json()["other_last_fours"] == ["5678"]
    assert (await put(client, user_auth, ok.json(), last_four_digits=None)).status_code == 422


async def test_a_number_on_another_active_account_is_422_naming_it(client, user_auth, acct, card):
    r = await put(client, user_auth, card, other_last_fours=["1234"])  # HDFC Savings main
    assert r.status_code == 422 and "HDFC Savings" in r.json()["detail"]
    other = await make_account(client, H(user_auth), type="credit_card", name="Add-on", last_four_digits="2222")
    assert (await put(client, user_auth, other, other_last_fours=["5678"])).status_code == 200
    r2 = await put(client, user_auth, card, other_last_fours=["5678"])  # another account's other number
    assert r2.status_code == 422 and "Add-on" in r2.json()["detail"]
    created = await client.post(
        "/accounts",
        json={"name": "X", "type": "credit_card", "last_four_digits": "3333", "other_last_fours": ["1234"]},
        headers=H(user_auth),
    )
    assert created.status_code == 422
    # an inactive account's number is free again
    assert (await client.delete(f"/accounts/{other['id']}", headers=H(user_auth))).status_code == 204
    assert (await put(client, user_auth, card, other_last_fours=["5678"])).status_code == 200


async def test_another_users_number_is_not_a_conflict(client, user_auth, card):
    other = await register_other(client)
    r = await client.post("/accounts", json={"name": "C", "type": "credit_card", "last_four_digits": "5678"}, headers=other)
    assert r.status_code == 201
    assert (await put(client, user_auth, card, other_last_fours=["5678"])).status_code == 200


# ------------------------------------------------------------------ messages book on the account


async def test_sms_naming_the_other_number_books_on_the_account(client, maker, user_auth, card):
    await put(client, user_auth, card, other_last_fours=["5678"])
    await sms(maker, user_auth, spend("5678"), received="2025-12-05T10:00:00+00:00")
    await sms(maker, user_auth, spend("4321", "FLIPKART"), received="2025-12-05T11:00:00+00:00")
    await drain(maker)
    rows = await all_txs(maker)
    assert len(rows) == 2 and {str(t.source_account_id) for t in rows} == {card["id"]}


def test_receipt_card_number_may_be_any_of_the_accounts_numbers():
    day = datetime(2025, 12, 5, tzinfo=timezone.utc)
    cand = matcher.MatchCandidate(None, D("250.00"), day, False, "day", ("4321", "5678"))
    facts = matcher.ReceiptFacts(total=D("250.00"), day=day.date(), printed_at=None, last_four="5678", method="card")
    verdict = matcher.judge(facts, cand)
    assert verdict is not None and verdict.code != "other_card"
    stranger = matcher.ReceiptFacts(total=D("250.00"), day=day.date(), printed_at=None, last_four="9999", method="card")
    assert matcher.judge(stranger, cand).code == "other_card"


async def test_ambiguous_number_matches_neither(client, maker, user_auth, card):
    await put(client, user_auth, card, other_last_fours=["5678"])
    await make_account(client, H(user_auth), type="credit_card", name="Other Card", last_four_digits="5678")
    tid = await sms(maker, user_auth, spend("5678"), received="2025-12-05T10:00:00+00:00")
    await drain(maker)
    assert await all_txs(maker) == []
    assert (await task_of(maker, tid)).parsed_result["unlinked_reason"] == "ambiguous_account_match"


# ------------------------------------------------------------------ transfers


async def test_a_bill_payment_naming_the_other_number_pairs_with_the_card(client, maker, user_auth, acct, card):
    await put(client, user_auth, card, other_last_fours=["5678"])
    d, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card", named="5678")
    assert settled.record["rule"] == "card_named"
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and str(tx.destination_account_id) == card["id"]


async def test_the_cards_own_credit_pairs_with_a_debit_naming_the_other_number(client, maker, user_auth, acct, card):
    await put(client, user_auth, card, other_last_fours=["5678"])
    await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card", named="5678", settle=False)
    c, settled = await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    assert settled.record is not None
    assert [t.type for t in await all_txs(maker)].count("transfer") == 1


async def test_a_debit_naming_a_number_of_no_account_is_still_another_card(client, maker, user_auth, acct, card):
    await put(client, user_auth, card, other_last_fours=["5678"])
    await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card", named="0000", settle=False)
    await book(maker, user_auth, card, "credit", "9985.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    assert not [t for t in await all_txs(maker) if t.type == "transfer"]


async def test_review_card_shows_the_number_the_payment_named(client, maker, user_auth, acct, card):
    await put(client, user_auth, card, other_last_fours=["5678"])
    other = await make_account(client, H(user_auth), type="credit_card", name="Axis Card", last_four_digits="8765")
    d, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    assert settled.suggested.rule == "card_pick"
    items = (await client.get("/review/pending", headers=H(user_auth))).json()
    (item,) = [i for i in items if i["kind"] == "possible_transfer"]
    shown = {c["id"]: c["last_four"] for c in item["transfer"]["cards"]}
    assert shown[card["id"]] == "4321" and shown[other["id"]] == "8765"


# ------------------------------------------------------------------ statement markers


def test_a_statement_marker_knows_every_number_of_the_account():
    text = "PAYMENT RECEIVED THANK YOU card XX5678"
    assert transfers.read_markers(text, None, "credit", ("4321",), whole=True)[1] == "5678"
    assert transfers.read_markers(text, None, "credit", ("4321", "5678"), whole=True) == ("received", None)


# ------------------------------------------------------------------ recheck


async def test_adding_an_other_number_rematches_waiting_messages(client, maker, user_auth, card):
    hit = await make_unmatched(maker, user_auth, "5678")
    miss = await make_unmatched(maker, user_auth, "6666")
    assert (await put(client, user_auth, card, other_last_fours=["5678"])).status_code == 200
    assert (await reload_task(maker, hit)).linked_transaction_id is not None
    assert (await reload_task(maker, miss)).linked_transaction_id is None
    # saving the same numbers again matches nothing new
    again = await make_unmatched(maker, user_auth, "5678")
    await put(client, user_auth, card, other_last_fours=["5678"])
    assert (await reload_task(maker, again)).linked_transaction_id is None


async def test_creating_an_account_with_other_numbers_rematches_each(client, maker, user_auth):
    a = await make_unmatched(maker, user_auth, "7001")
    b = await make_unmatched(maker, user_auth, "7002")
    r = await client.post(
        "/accounts",
        json={"name": "C", "type": "credit_card", "last_four_digits": "7001", "other_last_fours": ["7002"]},
        headers=H(user_auth),
    )
    assert r.status_code == 201
    assert (await reload_task(maker, a)).linked_transaction_id is not None
    assert (await reload_task(maker, b)).linked_transaction_id is not None


async def test_a_later_account_sharing_an_other_number_does_not_lock_the_first(client, user_auth, card):
    assert (await put(client, user_auth, card, other_last_fours=["5678"])).status_code == 200
    await make_account(client, H(user_auth), type="credit_card", name="Later", last_four_digits="5678")
    # an edit that sends the same numbers again (as the form does) still saves
    r = await put(client, user_auth, card, name="Renamed", other_last_fours=["5678"])
    assert r.status_code == 200 and r.json()["name"] == "Renamed"
    # but a number new to the account is still checked
    assert (await put(client, user_auth, card, other_last_fours=["5678", "5678"])).status_code == 422


async def test_a_deposit_account_number_is_not_a_conflict(client, user_auth, card):
    await make_account(client, H(user_auth), type="deposit", name="FD", last_four_digits="5678")
    assert (await put(client, user_auth, card, other_last_fours=["5678"])).status_code == 200
