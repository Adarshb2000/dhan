"""Phase 22.19 - looser receipt matching, receipts picked up when Review books, Amazon Pay pairs by the day, Merge all.

Mocked providers only. Made-up names and ids."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from app.ai import transaction_matcher as matcher
from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.models import AITask, Transaction, TransactionComponent, TransactionEvidence
from app.review import service as review_service
from tests.test_phase_16_2 import make_account
from tests.test_phase_18_1 import _secrets_key, card, drain, sms  # noqa: F401
from tests.test_phase_22_16 import leg, link, linked_wallet, wallet_mail
from tests.test_phase_22_18 import GROUP_KEY, assign, create, unl, unl_at
from tests.test_receipt_flow import (  # noqa: F401
    DEC, acct, comps, count_tx, data_dir, leaf_id, llm_for, make_tx, maker, process, task_of, tx_of, uid,
)
from tests.test_review import register_other

IST = timezone(timedelta(hours=5, minutes=30))
GROCERIES = "expenses/essentials/groceries"
BALANCE = "Tax/fees/rounding"


def H(user_auth):
    return user_auth["headers"]


@pytest_asyncio.fixture
async def wallet(client, user_auth):
    return await make_account(client, H(user_auth), type="wallet", name="Pay Wallet", opening_balance="5000.00")


def ist(hour, minute=0, day=10):
    return datetime(2025, 12, day, hour, minute, tzinfo=IST)


def facts(total="100", printed=None, **kw):
    return matcher.ReceiptFacts(D(total), date(2025, 12, 10), printed, **kw)


def cand(amount="100", when=None, precision="minute", **kw):
    return matcher.MatchCandidate(uuid.uuid4(), D(amount), when or ist(20, 52), False, precision, **kw)


_FILE = iter(range(10_000))


async def receipt(maker, user_auth, data_dir, total, *, day="2025-12-10", time="20:40", **kw):
    """Process one receipt (one item of the whole total) to completion."""
    n = next(_FILE)
    llm = llm_for(total=total, day=day, time=time, items=[{"name": "Dal", "total": total}])
    content = b"\xff\xd8\xff\xe0" + f"{n:020d}".encode()
    return await process(maker, user_auth, data_dir, llm, filename=f"r{n}.jpg", content=content, **kw)


# ------------------------------------------------------------------ the judge (no DB)


def test_amount_band_is_the_larger_of_ten_rupees_and_five_percent():
    assert matcher.amount_band(D("100")) == D("10")
    assert matcher.amount_band(D("1000")) == D("50.00")
    ok = lambda total, paid: matcher.decide(facts(total), [cand(paid)]).action  # noqa: E731
    assert ok("100", "110") == "potential" and ok("100", "90") == "potential"
    assert ok("100", "110.01") == "none" and ok("100", "89.99") == "none"
    assert ok("1000", "1050") == "potential" and ok("1000", "1050.01") == "none"
    assert ok("100", "111") == "none" and ok("1000", "1040") == "potential"


def test_rounding_is_auto_only_with_a_timed_same_day_pair_and_a_whole_rupee_is_not():
    printed = ist(20, 40)
    near = matcher.decide(facts("113.60", printed), [cand("114")])
    assert near.action == "auto_merge" and near.code == "time_window" and near.diff == D("0.40")
    exactly_one = matcher.decide(facts("113.00", printed), [cand("114")])
    assert exactly_one.action == "potential" and exactly_one.code == "amount_differs"
    assert matcher.decide(facts("114.99", printed), [cand("114")]).action == "auto_merge"  # 0.99 under
    assert matcher.decide(facts("113.57"), [cand("114")]).code == "no_printed_time"


def test_days_up_to_two_are_possible_and_three_is_none():
    for gap, action in ((1, "potential"), (2, "potential"), (3, "none"), (-2, "potential"), (-3, "none")):
        d = matcher.decide(facts(), [cand(when=ist(12, day=10 + gap), precision="day")])
        assert d.action == action, gap
        if action == "potential":
            assert d.day_gap == gap


def test_a_late_mail_is_no_longer_vetoed():
    five_hours = matcher.decide(facts(printed=ist(15, 52)), [cand(when=ist(20, 52))])
    assert five_hours.action == "potential" and five_hours.code == "time_outside_window"
    twelve = matcher.decide(facts(printed=ist(8, 47)), [cand(when=ist(20, 52))])
    assert twelve.action == "potential"


def test_a_reference_names_the_payment_inside_the_band():
    rrn = "123456789012"
    d = matcher.decide(facts("113.57", printed=ist(8, 0), rrn=rrn), [cand("114", rrns=frozenset({rrn}))])
    assert d.action == "auto_merge" and d.code == "same_reference"
    assert matcher.decide(facts("100", rrn=rrn), [cand("120", rrns=frozenset({rrn}))]).action == "none"


def test_a_tie_ranks_the_exact_amount_first_and_never_merges():
    near, exact = cand("114", ist(20, 52)), cand("113.57", ist(20, 52))
    d = matcher.decide(facts("113.57", ist(20, 40)), [near, exact])
    assert d.action == "potential" and d.code == "tie" and d.candidate is exact
    assert d.tied_ids[0] == exact.transaction_id and set(d.tied_ids) == {near.transaction_id, exact.transaction_id}
    # without an exact one, the smaller difference, then the nearer time, then the nearer day
    a, b = cand("115", ist(20, 52)), cand("114", ist(20, 52))
    assert matcher.decide(facts("113.57", ist(20, 40)), [a, b]).candidate is b
    c, e = cand("114", ist(20, 0)), cand("114", ist(20, 50))
    assert matcher.decide(facts("113.57", ist(20, 40)), [c, e]).candidate is e
    f, g = cand("114", ist(12, day=11), "day"), cand("114", ist(12, day=10), "day")
    assert matcher.decide(facts("113.57"), [f, g]).candidate is g


def test_only_an_obvious_competitor_blocks_auto():
    printed = ist(20, 40)
    exact = cand("100", ist(20, 52))
    five_off = cand("105", ist(20, 30))  # the same day, Rs 5 off: listed, never blocking
    d = matcher.decide(facts("100", printed), [exact, five_off])
    assert d.action == "auto_merge" and d.candidate is exact
    next_day = cand("100", ist(20, 52, day=11))  # exact amount, but another day
    d = matcher.decide(facts("100", printed), [exact, five_off, next_day])
    assert d.action == "auto_merge" and d.candidate is exact
    rounding = cand("100.60", ist(18, 0))  # the same day, within Rs 1: an obvious competitor
    d = matcher.decide(facts("100", printed), [exact, rounding])
    assert d.action == "potential" and d.code == "tie" and d.candidate is exact
    assert set(d.tied_ids) == {exact.transaction_id, rounding.transaction_id}


def test_cash_and_another_card_stay_possible_with_a_difference():
    assert matcher.decide(facts("113.60", ist(20, 40), method="cash"), [cand("114")]).code == "cash"
    d = matcher.decide(facts("113.60", ist(20, 40), last_four="1111"), [cand("114", last_fours=("2222",))])
    assert d.action == "potential" and d.code == "other_card"


# ------------------------------------------------------------------ forward path (bank transaction first)


async def test_113_57_against_114_is_a_possible_match_that_merges_with_the_difference_and_undoes(
    client, user_auth, acct, maker, data_dir
):
    tx = await make_tx(client, user_auth, acct, amount="114.00")
    before = await comps(maker, tx)
    groceries = await leaf_id(client, user_auth, GROCERIES)
    tid = await receipt(maker, user_auth, data_dir, "113.57", time=None)  # a COD slip: no time printed
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == uuid.UUID(tx) and t.linked_transaction_id is None
    merge = t.parsed_result["merge"]
    assert merge["merged"] is False and merge["why_code"] == "no_printed_time"
    assert merge["diff"] == "0.43" and merge["day_gap"] == 0 and merge["tie"] is False
    assert await count_tx(maker) == 1 and await comps(maker, tx) == before
    # Review lists it as a possible match, and the card can show the difference
    items = [i for i in (await client.get("/review/pending", headers=H(user_auth))).json() if i["kind"] == "potential_match"]
    assert len(items) == 1 and items[0]["parsed"]["merge"]["diff"] == "0.43" and items[0]["transaction"]["total_amount"] == "114.00"
    resp = await client.post(f"/review/tasks/{tid}/merge", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert D((await tx_of(maker, tx)).total_amount) == D("114.00")  # what was paid stays
    assert await comps(maker, tx) == sorted([(groceries, D("113.57"), "Dal"), (groceries, D("0.43"), BALANCE)])
    assert (await client.post(f"/review/tasks/{tid}/unmerge", headers=H(user_auth))).status_code == 200
    assert await comps(maker, tx) == before
    assert (await tx_of(maker, tx)).status == "confirmed"


async def test_a_negative_difference_is_a_negative_line_in_the_largest_items_category(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct, amount="113.00", status=None)
    groceries = await leaf_id(client, user_auth, GROCERIES)
    tid = await receipt(maker, user_auth, data_dir, "113.57", time=None)
    assert (await client.post(f"/review/tasks/{tid}/merge", headers=H(user_auth))).status_code == 200
    assert await comps(maker, tx) == sorted([(groceries, D("113.57"), "Dal"), (groceries, D("-0.57"), BALANCE)])
    assert D((await tx_of(maker, tx)).total_amount) == D("113.00")


async def test_113_60_against_114_with_a_timed_same_day_single_candidate_merges_by_itself(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct, amount="114.00")
    groceries = await leaf_id(client, user_auth, GROCERIES)
    tid = await receipt(maker, user_auth, data_dir, "113.60")
    t = await task_of(maker, tid)
    assert t.parsed_result["merge"]["merged"] is True and t.parsed_result["merge"]["auto"] is True
    assert t.parsed_result["merge"]["why_code"] == "time_window"
    assert await comps(maker, tx) == sorted([(groceries, D("113.60"), "Dal"), (groceries, D("0.40"), BALANCE)])
    assert (await client.post(f"/review/tasks/{tid}/unmerge", headers=H(user_auth))).status_code == 200


@pytest.mark.parametrize(
    "day, tx_day, code, gap",
    [
        ("2025-12-10", date(2025, 12, 11), "no_printed_time", 1),
        ("2025-12-10", date(2025, 12, 12), "no_printed_time", 2),
        ("2025-12-10", date(2025, 12, 8), "no_printed_time", -2),
    ],
)
async def test_a_receipt_a_day_or_two_off_with_no_time_is_a_possible_match(
    client, user_auth, acct, maker, data_dir, day, tx_day, code, gap
):
    tx = await make_tx(client, user_auth, acct, amount="250.00", day=tx_day)
    tid = await receipt(maker, user_auth, data_dir, "250.00", day=day, time=None)
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == uuid.UUID(tx)
    assert t.parsed_result["merge"]["merged"] is False and t.parsed_result["merge"]["why_code"] == code
    assert t.parsed_result["merge"]["day_gap"] == gap


async def test_three_days_apart_is_no_match(client, user_auth, acct, maker, data_dir):
    await make_tx(client, user_auth, acct, amount="250.00", day=date(2025, 12, 13))
    tid = await receipt(maker, user_auth, data_dir, "250.00", time=None)
    t = await task_of(maker, tid)
    assert t.matched_transaction_id is None and "merge" not in t.parsed_result


async def test_outside_the_band_is_no_match_and_five_percent_is_a_possible_match(client, user_auth, acct, maker, data_dir):
    await make_tx(client, user_auth, acct, amount="111.00")
    none = await receipt(maker, user_auth, data_dir, "100.00")
    assert (await task_of(maker, none)).matched_transaction_id is None
    big = await make_tx(client, user_auth, acct, amount="1040.00")
    near = await receipt(maker, user_auth, data_dir, "1000.00")
    t = await task_of(maker, near)
    assert t.matched_transaction_id == uuid.UUID(big) and t.parsed_result["merge"]["merged"] is False


async def test_a_tie_of_an_exact_and_a_near_candidate_stays_in_review_with_the_exact_one_first(client, user_auth, acct, maker, data_dir):
    near = await make_tx(client, user_auth, acct, amount="114.00")
    exact = await make_tx(client, user_auth, acct, amount="113.57")
    tid = await receipt(maker, user_auth, data_dir, "113.57")
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == uuid.UUID(exact)
    merge = t.parsed_result["merge"]
    assert merge["merged"] is False and merge["tie"] is True and set(merge["candidate_ids"]) == {near, exact}
    assert merge["candidate_ids"][0] == exact


async def test_a_print_five_hours_before_the_bank_time_is_now_a_possible_match(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct, amount="250.00")  # 20:52
    tid = await receipt(maker, user_auth, data_dir, "250.00", time="15:50", ocr=MockOCRProvider("Fresh Mart\nTotal 250.00\nTime 15:50"))
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == uuid.UUID(tx)
    assert t.parsed_result["merge"]["merged"] is False and t.parsed_result["merge"]["why_code"] == "time_outside_window"


# ------------------------------------------------------------------ reverse path (receipt first)


async def test_a_receipt_first_pairs_with_a_later_debit_off_by_rounding_and_in_the_band(client, user_auth, acct, maker, data_dir):
    from tests.test_ai_worker import HDFC_DEBIT  # 250.00 on 2025-12-05 16:30 IST
    from tests.test_phase_17_3 import receipt as receipt_first, sms as sms_first

    rid = await receipt_first(maker, user_auth, data_dir, total="249.60", time="16:20", day="2025-12-05")
    sid = await sms_first(maker, user_auth, HDFC_DEBIT)
    bank = (await task_of(maker, sid)).linked_transaction_id
    r = await task_of(maker, rid)
    assert r.matched_transaction_id == bank and r.parsed_result["merge"]["merged"] is True
    rows = await comps(maker, bank)
    assert sum(a for _, a, _ in rows) == D("250.00") and (rows[0][2] == BALANCE or rows[-1][2] == BALANCE or any(d == BALANCE for *_, d in rows))
    assert any(d == BALANCE and a == D("0.40") for _, a, d in rows)


async def test_a_receipt_first_with_a_bigger_difference_waits_as_a_possible_match(client, user_auth, acct, maker, data_dir):
    from tests.test_ai_worker import HDFC_DEBIT
    from tests.test_phase_17_3 import receipt as receipt_first, sms as sms_first

    rid = await receipt_first(maker, user_auth, data_dir, total="243.00", time="16:20", day="2025-12-05")
    sid = await sms_first(maker, user_auth, HDFC_DEBIT)
    bank = (await task_of(maker, sid)).linked_transaction_id
    r = await task_of(maker, rid)
    assert r.matched_transaction_id == bank
    merge = r.parsed_result["merge"]
    assert merge["merged"] is False and merge["why_code"] == "amount_differs" and merge["diff"] == "7.00"


# ------------------------------------------------------------------ Review books a debit: a waiting receipt is picked up


async def waiting_receipt(maker, user_auth, *, total="109.95", printed="17:00", day="2026-12-02", name="Corner Cafe"):
    parsed = {
        "total_amount": total, "date": day, "currency": "INR", "store_name": name, "items": [], "printed_time": printed,
        "unlinked_reason": "no_account", "payment_method": "upi",
    }
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type="receipt", status="completed", confidence=D("0.9"), parsed_result=parsed)
        s.add(task)
        await s.commit()
        return task.id


async def test_a_single_create_picks_up_a_waiting_receipt_by_itself_when_obvious(client, user_auth, maker, wallet):
    rid = await waiting_receipt(maker, user_auth)
    mail = await unl(maker, user_auth, clock="17:02:16")
    await create(client, user_auth, mail, wallet["id"])
    r = await task_of(maker, rid)
    bank = (await tx_of_task(maker, mail)).id
    assert r.matched_transaction_id == bank and r.parsed_result["merge"]["merged"] is True and r.parsed_result["merge"]["auto"] is True


async def tx_of_task(maker, task_id) -> Transaction:
    async with maker() as s:
        return (await s.execute(select(Transaction).where(Transaction.ai_task_id == uuid.UUID(str(task_id))))).scalar_one()


async def test_a_single_create_makes_a_possible_match_when_not_obvious(client, user_auth, maker, wallet):
    rid = await waiting_receipt(maker, user_auth, total="108.00", printed=None)
    mail = await unl(maker, user_auth, clock="17:02:16")
    await create(client, user_auth, mail, wallet["id"])
    r = await task_of(maker, rid)
    bank = (await tx_of_task(maker, mail)).id
    assert r.matched_transaction_id == bank and r.parsed_result["merge"]["merged"] is False
    assert r.parsed_result["merge"]["why_code"] == "no_printed_time" and r.parsed_result["merge"]["diff"] == "1.95"


async def test_assign_many_picks_up_receipts_too(client, user_auth, maker, wallet):
    rid = await waiting_receipt(maker, user_auth)
    other = await waiting_receipt(maker, user_auth, total="40.00", printed="10:00", name="Other")
    a = await unl(maker, user_auth, clock="17:02:16")
    b = await unl(maker, user_auth, amount="40.00", clock="10:03:00", merchant="Other")
    data = (await assign(client, user_auth, wallet["id"], [a, b])).json()
    assert data["booked"] == 2 and data["flagged"] == 0, data
    for task_id, receipt_id in ((a, rid), (b, other)):
        r = await task_of(maker, receipt_id)
        assert r.matched_transaction_id == (await tx_of_task(maker, task_id)).id and r.parsed_result["merge"]["merged"] is True


async def test_a_flagged_duplicate_does_not_pick_up_a_receipt(client, user_auth, maker, wallet):
    first = await unl(maker, user_auth, clock="17:00:00", merchant="Zomato")
    await create(client, user_auth, first, wallet["id"])
    rid = await waiting_receipt(maker, user_auth, printed="17:02")
    twin = await unl(maker, user_auth, clock="17:03:00")  # a same-account twin 3 minutes later: flagged
    resp = await create(client, user_auth, twin, wallet["id"])
    assert resp["possible_duplicate"] is True
    r = await task_of(maker, rid)
    assert r.matched_transaction_id is None and "merge" not in r.parsed_result


async def test_a_manual_expense_makes_a_possible_match_with_a_waiting_receipt(client, user_auth, maker, wallet):
    rid = await waiting_receipt(maker, user_auth)
    cat = await leaf_id(client, user_auth, GROCERIES)
    resp = await client.post(
        "/transactions",
        json={
            "date": datetime(2026, 12, 2, 17, 5, tzinfo=IST).isoformat(), "description": "Cafe", "total_amount": "109.95",
            "type": "expense", "source_account_id": wallet["id"], "components": [{"category_id": cat, "amount": "109.95"}],
        },
        headers=H(user_auth),
    )
    assert resp.status_code == 201, resp.text
    r = await task_of(maker, rid)
    assert r.matched_transaction_id == uuid.UUID(resp.json()["id"]) and r.parsed_result["merge"]["merged"] is False


# ------------------------------------------------------------------ Amazon Pay pairs: the same Indian day


def flagged(rows):
    return [e for e in rows if e.possible_of is not None]


async def evidence(maker):
    async with maker() as s:
        return list((await s.execute(select(TransactionEvidence).order_by(TransactionEvidence.created_at, TransactionEvidence.id))).scalars())


async def all_tx(maker, amount="109.95"):
    async with maker() as s:
        return list((await s.execute(select(Transaction).where(Transaction.total_amount == D(amount)))).scalars())


async def test_six_hours_apart_on_the_same_day_is_a_possible_duplicate_not_a_merge(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    await wallet_mail(maker, user_auth, txn="P04-0000101-0000101")  # 17:02:16
    await leg(maker, user_auth, clock="23:10:00")
    rows = flagged(await evidence(maker))
    assert len(rows) == 1 and "linked sender" in rows[0].possible_reason and "hours apart" in rows[0].possible_reason
    assert len(await all_tx(maker)) == 2


async def test_the_next_day_is_no_pair(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    await wallet_mail(maker, user_auth, txn="P04-0000102-0000102")  # 2026-12-02
    await leg(maker, user_auth, clock="17:10:00", day="2026-12-03")
    assert not flagged(await evidence(maker))


async def test_a_day_only_import_against_a_timed_card_debit_the_same_day_goes_to_review(client, user_auth, maker, wallet, card):
    await leg(maker, user_auth, clock="17:10:00")
    imported = await unl_at(maker, user_auth, date="2026-12-02", created_at="2026-12-02T11:30:10+00:00", imported=True, amount="109.95")
    data = (await assign(client, user_auth, wallet["id"], [imported], group=GROUP_KEY)).json()
    assert data["booked"] == 1 and data["flagged"] == 1, data
    (row,) = flagged(await evidence(maker))
    assert "same day" in row.possible_reason
    assert len(await all_tx(maker)) == 2


@pytest.mark.parametrize("leg_first", [True, False], ids=["leg_first", "read_first"])
async def test_one_timed_counterpart_within_ten_minutes_merges_by_itself_and_undoes(client, user_auth, maker, wallet, card, leg_first):
    await linked_wallet(client, user_auth, maker, wallet)
    if leg_first:
        await leg(maker, user_auth)  # 17:10:00
        mail_task = await wallet_mail(maker, user_auth, txn="P04-0000103-0000103")  # 17:02:16
    else:
        mail_task = await wallet_mail(maker, user_auth, txn="P04-0000103-0000103")
        await leg(maker, user_auth)
    left = await all_tx(maker)
    assert [t.source_account_id for t in left] == [uuid.UUID(card["id"])]  # the card leg survives
    assert left[0].description == "Corner Cafe Limited"
    rows = [e for e in await evidence(maker) if e.transaction_id == left[0].id]
    assert {(e.kind, e.link) for e in rows} == {("sms", "primary"), ("email", "duplicate")}
    dup_row = next(e for e in rows if e.link == "duplicate")
    assert dup_row.merge["rule"] == "linked_twin" and dup_row.merge["auto"] is True and dup_row.merge["snapshot"]
    assert (await task_of(maker, mail_task)).linked_transaction_id == left[0].id
    assert (await task_of(maker, mail_task)).parsed_result.get("duplicate_of")  # the wallet's read is the copy
    async with maker() as s:
        sms_task = (await s.execute(select(AITask).where(AITask.type == "sms"))).scalar_one()
    # the card's read is booked as itself, never shown as a duplicate on the Processing page
    assert sms_task.linked_transaction_id == left[0].id and "duplicate_of" not in (sms_task.parsed_result or {})
    assert not flagged(await evidence(maker))
    # listed under Auto-added with an undo
    items = (await client.get("/review/auto-added", headers=H(user_auth))).json()
    pairs = [i for i in items if i["kind"] == "wallet_pair"]
    assert len(pairs) == 1 and pairs[0]["evidence_id"] == str(dup_row.id) and pairs[0]["can_undo"] is True
    assert pairs[0]["transaction"]["id"] == str(left[0].id)
    undo = await client.post(f"/review/duplicates/{dup_row.id}/undo", headers=H(user_auth))
    assert undo.status_code == 200, undo.text
    back = {t.source_account_id: t for t in await all_tx(maker)}
    assert set(back) == {uuid.UUID(card["id"]), uuid.UUID(wallet["id"])}
    assert back[uuid.UUID(card["id"])].description == "CORNER CAFE"
    assert not [i for i in (await client.get("/review/auto-added", headers=H(user_auth))).json() if i["kind"] == "wallet_pair"]


async def test_one_counterpart_carrying_two_copies_is_still_one_counterpart(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    await leg(maker, user_auth)  # 17:10:00
    await leg(maker, user_auth)  # the same SMS again: a second evidence row on the same card transaction
    await wallet_mail(maker, user_auth, txn="P04-0000108-0000108")  # 17:02:16
    left = await all_tx(maker)
    assert [t.source_account_id for t in left] == [uuid.UUID(card["id"])]
    assert not flagged(await evidence(maker))


async def test_two_counterparts_go_to_review_never_automatic(client, user_auth, maker, wallet, card):
    await make_account(client, H(user_auth), type="credit_card", name="Other Card", last_four_digits="8765")
    await linked_wallet(client, user_auth, maker, wallet)
    await leg(maker, user_auth, clock="17:10:00")
    await leg(maker, user_auth, clock="17:12:00", last_four="8765")
    await wallet_mail(maker, user_auth, txn="P04-0000104-0000104")
    assert len(flagged(await evidence(maker))) == 1
    assert len(await all_tx(maker)) == 3


async def test_a_pair_twelve_minutes_apart_is_review_not_automatic(client, user_auth, maker, wallet, card):
    await linked_wallet(client, user_auth, maker, wallet)
    await wallet_mail(maker, user_auth, txn="P04-0000105-0000105")  # 17:02:16
    await leg(maker, user_auth, clock="17:14:30")
    assert len(flagged(await evidence(maker))) == 1 and len(await all_tx(maker)) == 2


async def test_the_same_account_twin_rule_is_unchanged(client, user_auth, maker, wallet):
    await linked_wallet(client, user_auth, maker, wallet)
    await wallet_mail(maker, user_auth, txn="P04-0000106-0000106")
    await wallet_mail(maker, user_auth, txn="P04-0000107-0000107", clock="17:02:40")
    rows = flagged(await evidence(maker))
    assert len(rows) == 1 and rows[0].possible_reason.startswith("Same account, amount and direction")


async def test_review_create_merges_an_obvious_wallet_pair_by_itself(client, user_auth, maker, wallet, card):
    await leg(maker, user_auth)  # card debit 17:10:00
    mail = await unl(maker, user_auth, clock="17:05:00", merchant="Corner Cafe Limited")
    resp = await assign(client, user_auth, wallet["id"], [mail], group=GROUP_KEY)
    data = resp.json()
    assert data["booked"] == 1 and data["flagged"] == 0, data
    left = await all_tx(maker)
    assert [t.source_account_id for t in left] == [uuid.UUID(card["id"])] and left[0].description == "Corner Cafe Limited"
    assert (await task_of(maker, uuid.UUID(mail))).linked_transaction_id == left[0].id


# ------------------------------------------------------------------ Merge all


async def potential(client, user_auth, acct, maker, data_dir, amount, receipt_total, *, day=DEC):
    tx = await make_tx(client, user_auth, acct, amount=amount, day=day)
    tid = await receipt(maker, user_auth, data_dir, receipt_total, day=day.isoformat(), time=None)
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == uuid.UUID(tx) and t.parsed_result["merge"]["merged"] is False
    return tid, tx


async def test_merge_all_merges_only_single_candidate_items_and_one_failure_does_not_undo_the_others(
    client, user_auth, acct, maker, data_dir
):
    a, tx_a = await potential(client, user_auth, acct, maker, data_dir, "114.00", "113.57", day=date(2025, 12, 1))
    b, tx_b = await potential(client, user_auth, acct, maker, data_dir, "300.00", "299.50", day=date(2025, 12, 5))
    # a tie: two candidates of nearly the same amount on one day
    await make_tx(client, user_auth, acct, amount="520.00", day=date(2025, 12, 20))
    await make_tx(client, user_auth, acct, amount="521.00", day=date(2025, 12, 20))
    tied = await receipt(maker, user_auth, data_dir, "520.00", day="2025-12-20", time=None)
    assert (await task_of(maker, tied)).parsed_result["merge"]["tie"] is True
    bogus = str(uuid.uuid4())
    resp = await client.post("/review/merge-many", json={"task_ids": [str(a), str(tied), bogus, str(b)]}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["merged"] == 2 and set(data["merged_ids"]) == {str(a), str(b)}
    assert data["skipped"] == 1 and data["skipped_ids"] == [str(tied)]
    assert [f["task_id"] for f in data["failed"]] == [bogus]  # the failure undid nothing
    for tid in (a, b):
        assert (await task_of(maker, tid)).parsed_result["merge"]["merged"] is True
    assert (await task_of(maker, tied)).parsed_result["merge"]["merged"] is False
    # merged ones undo as usual
    assert (await client.post(f"/review/tasks/{a}/unmerge", headers=H(user_auth))).status_code == 200


async def test_merge_all_is_owner_scoped(client, user_auth, acct, maker, data_dir):
    a, _ = await potential(client, user_auth, acct, maker, data_dir, "114.00", "113.57")
    other = await register_other(client)
    resp = await client.post("/review/merge-many", json={"task_ids": [str(a)]}, headers=other)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["merged"] == 0 and len(data["failed"]) == 1
    assert (await task_of(maker, a)).parsed_result["merge"]["merged"] is False


async def test_merge_all_refuses_more_than_500(client, user_auth):
    ids = [str(uuid.uuid4()) for _ in range(501)]
    resp = await client.post("/review/merge-many", json={"task_ids": ids}, headers=H(user_auth))
    assert resp.status_code == 422
