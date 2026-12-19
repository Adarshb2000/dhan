"""Phase 22.26 - a receipt's date comes from its text, and a misread date still finds its payment (as a possible match only).

The bills here are synthetic: the layout of a pharmacy invoice (batch and expiry columns), never a real one."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import select, text

from app.ai import reverse_link, transaction_matcher as matcher
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.parsing import IST
from app.ai.processing import recheck_review
from app.ai.receipt_processor import parse_receipt_date, validate_structure, verified_date
from app.ai.worker_main import run_once
from app.models import AITask, Receipt, Transaction
from app.review import schemas, service as review
from tests.test_receipt_flow import acct, add_receipt, comps, data_dir, llm_for, maker, task_of, tx_of, uid  # noqa: F401

HEADER = "INVOICE\nBill No: 4471\nPayment UPI\n18-12-26 08:56 PM"
BODY = """PATIENT NAME COUNTER SALE
Sr. Medicines Manuf. Packing Batch Exp MRP QTY. D.Price GST Amount
1 SOFT TOOTHBRUSH GLOBA 1 piece OMB-09-26 01/30 115.00 1 115.00 5% 115.00
2 COLD TABLET GLAXO 15 tablet B61561 02/28 32.13 15 28.92 5% 28.92
Medicine once sold can be only exchange within 7 day of purchase.
Net Payable Rs. 429.00"""
BILL = f"Asha Medicos\n{HEADER}\n{BODY}"
NO_HEADER = f"Asha Medicos\n{BODY}"  # what the OCR model returns when it skips the invoice box
PAID = datetime(2026, 12, 18, 20, 57, tzinfo=IST)
SEEN = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)
ITEMS = [{"name": "Toothbrush", "total": "400.18"}, {"name": "Cold tablet", "total": "28.92"}]


# ------------------------------------------------------------------ the date


@pytest.mark.parametrize(
    "printed",
    ["18-12-26", "18/12/2026", "18.12.26", "2026-12-18", "18-Dec-2026", "18 Dec 26", "18th December 2026", "Dec 18, 2026", "12/18/2026"],
)
def test_the_models_copy_of_an_indian_date_is_read(printed):
    # the model is asked for YYYY-MM-DD and copies the print: it used to be thrown away
    assert validate_structure({"date": printed}).date == date(2026, 12, 18)


def test_day_comes_first_and_codes_are_no_dates():
    assert parse_receipt_date("05/12/26") == date(2026, 12, 5)
    for junk in ("02/28", "OMB-09-26", "01/30", "", None, 20261218, "31/31/26", "18-12-1926"):
        assert parse_receipt_date(junk) is None


def test_a_date_the_text_does_not_print_is_dropped():
    # both were really returned, at full confidence, for a bill whose header the OCR had missed
    assert verified_date(date(2027, 2, 2), NO_HEADER) is None
    assert verified_date(date(2026, 2, 8), NO_HEADER) is None
    assert verified_date(None, NO_HEADER) is None


def test_the_printed_date_wins_over_an_invented_one():
    assert verified_date(date(2026, 12, 18), BILL) == date(2026, 12, 18)
    assert verified_date(date(2026, 2, 8), BILL) == date(2026, 12, 18)  # beside a clock time
    assert verified_date(None, "Shop\nDate: 18/12/2026\nTotal 10") == date(2026, 12, 18)  # beside a label


def test_month_first_slip_is_read_day_first_only_for_an_indian_bill():
    assert verified_date(date(2026, 5, 12), "Date: 05/12/2026") == date(2026, 12, 5)
    assert verified_date(date(2026, 5, 12), "Date: 05/12/2026", currency="EUR") == date(2026, 5, 12)


def test_no_guess_between_two_labelled_dates_nor_from_an_expiry():
    assert verified_date(date(2026, 2, 8), "Date: 18/12/2026\nDate: 17/12/2026") is None
    assert verified_date(None, "Expiry Date: 18/12/2027\nValid till 01/01/2027 10:00") is None
    assert verified_date(None, "Lot 18/12/2026") is None  # nothing says what it is


# ------------------------------------------------------------------ the rule (pure)


def facts(**kw):
    kw = {"total": D("429.00"), "day": date(2026, 2, 8), "store": "Asha Medicos", "seen_on": date(2026, 12, 19), **kw}
    return matcher.ReceiptFacts(**kw)


def cand(amount="429.00", when=PAID, name="ASHA MEDICOS", **kw):
    return matcher.MatchCandidate(uuid.uuid4(), D(amount), when, False, "minute", name=name, **kw)


def test_wrong_date_same_shop_and_amount_is_possible_never_auto():
    d = matcher.decide(facts(printed_at=datetime(2026, 2, 8, 20, 56, tzinfo=IST)), [cand()])
    assert (d.action, d.code, d.day_gap) == ("potential", "date_disagrees", 313)


@pytest.mark.parametrize(
    "f, c",
    [
        ({"seen_on": None}, {}),  # imported mail, order mails: never
        ({}, {"amount": "430.00"}),  # Rs 1 off is not the same amount here
        ({}, {"name": "SHYAM MEDICOS"}),  # shares only a generic word
        ({"store": "Medical Store"}, {"name": "MEDICAL STORE"}),  # names no shop
        ({"store": None}, {}),
        ({"method": "cash"}, {}),
        ({"last_four": "1111"}, {"last_fours": ("2222",)}),
        ({}, {"when": PAID - timedelta(days=8)}),  # more than a week before it was added
        ({}, {"when": PAID + timedelta(days=4)}),
        ({"seen_on": date(2026, 2, 9)}, {}),  # an old receipt added then: this month's equal payment is another purchase
    ],
)
def test_wrong_date_needs_everything_else_to_agree(f, c):
    assert matcher.decide(facts(**f), [cand(**c)]).action == "none"


def test_a_shared_reference_replaces_the_name_but_is_still_only_possible():
    d = matcher.decide(facts(store="x", rrn="123456789012"), [cand(name="UPI", rrns=frozenset({"123456789012"}))])
    assert (d.action, d.code) == ("potential", "date_disagrees")


def test_a_payment_on_the_receipts_own_day_wins():
    own_day = cand(when=datetime(2026, 2, 8, 12, tzinfo=IST), name="other")
    d = matcher.decide(facts(), [cand(), own_day])
    assert d.candidate is own_day and d.code != "date_disagrees" and d.tied_ids == []


def test_two_equal_payments_are_a_tie():
    later, earlier = cand(), cand(when=PAID - timedelta(days=3))
    d = matcher.decide(facts(), [earlier, later])
    assert d.action == "potential" and d.code == "tie" and d.candidate is later and len(d.tied_ids) == 2


# ------------------------------------------------------------------ end to end


async def set_added(maker, task_id, when=SEEN):  # noqa: F811
    async with maker() as s:
        await s.execute(text("UPDATE ai_tasks SET created_at=:w WHERE id=:i"), {"w": when, "i": task_id})
        await s.commit()


async def receipt(maker, user_auth, data_dir, *, ocr=BILL, day="18-12-26", time="20:56", store="Asha Medicos", **kw):  # noqa: F811
    tid = await add_receipt(maker, uid(user_auth), data_dir, filename=f"{uuid.uuid4()}.jpg", content=b"\xff\xd8\xff\xe0" + uuid.uuid4().bytes)
    await set_added(maker, tid)
    llm = llm_for(total="429.00", day=day, store=store, time=time, items=ITEMS, **kw)
    for _ in range(2):
        assert await run_once(maker, "w1", llm, MockOCRProvider(ocr)) is True
    return tid


async def bank(maker, user_auth, acct, *, amount="429.00", when=PAID, desc="ASHA MEDICOS", link=False):  # noqa: F811
    """A debit as a bank mail books it, then what every booking path calls (``link``)."""
    async with maker() as s:
        tx = Transaction(
            user_id=uid(user_auth), date=when, description=desc, total_amount=D(amount), currency="INR", exchange_rate=D("1"),
            type="expense", source_account_id=uuid.UUID(acct["id"]), status="confirmed", ai_source="email", time_precision="minute",
        )
        s.add(tx)
        await s.flush()
        tx_id = tx.id
        if link:
            await reverse_link.link_receipts(s, tx)
        await s.commit()
    return tx_id


@pytest.mark.parametrize("receipt_first", [True, False])
async def test_the_owners_bill_now_merges_by_itself_in_both_orders(client, user_auth, acct, maker, data_dir, receipt_first):  # noqa: F811
    if receipt_first:
        rid = await receipt(maker, user_auth, data_dir)
        tx = await bank(maker, user_auth, acct, link=True)
    else:
        tx = await bank(maker, user_auth, acct)
        rid = await receipt(maker, user_auth, data_dir)
    task = await task_of(maker, rid)
    assert task.matched_transaction_id == tx
    assert task.parsed_result["date"] == "2026-12-18" and task.parsed_result["printed_time"] == "20:56"
    assert task.parsed_result["merge"]["merged"] is True and task.parsed_result["merge"]["auto"] is True


@pytest.mark.parametrize("receipt_first", [True, False])
async def test_header_missed_by_the_ocr_is_a_possible_match_in_both_orders(client, user_auth, acct, maker, data_dir, receipt_first):  # noqa: F811
    kw = dict(ocr=NO_HEADER, day="2026-02-08", time="11:54")
    if receipt_first:
        rid = await receipt(maker, user_auth, data_dir, **kw)
        tx = await bank(maker, user_auth, acct, link=True)
    else:
        tx = await bank(maker, user_auth, acct)
        rid = await receipt(maker, user_auth, data_dir, **kw)
    task = await task_of(maker, rid)
    parsed = task.parsed_result
    assert parsed["date"] is None and parsed["date_assumed"] == "2026-12-19" and "printed_time" not in parsed
    assert parsed["confidence"] < 0.9  # no longer 95%
    assert task.matched_transaction_id == tx and parsed["merge"]["merged"] is False
    async with maker() as s:
        (item,) = await review.list_pending(s, uid(user_auth))
        assert item.kind == "potential_match" and "No date could be read" in item.date_note


@pytest.mark.parametrize("receipt_first", [True, False])
async def test_a_misprinted_date_is_possible_and_left_out_of_merge_all(client, user_auth, acct, maker, data_dir, receipt_first):  # noqa: F811
    kw = dict(ocr=BILL.replace("18-12-26", "08-02-26"), day="08-02-26")  # the text itself says February
    if receipt_first:
        rid = await receipt(maker, user_auth, data_dir, **kw)
        assert (await task_of(maker, rid)).parsed_result["unlinked_reason"] == "no_account"
        tx = await bank(maker, user_auth, acct, link=True)
    else:
        tx = await bank(maker, user_auth, acct)
        rid = await receipt(maker, user_auth, data_dir, **kw)
    task = await task_of(maker, rid)
    merge = task.parsed_result["merge"]
    assert task.matched_transaction_id == tx and merge["merged"] is False
    assert merge["why_code"] == "date_disagrees" and merge["day_gap"] == 313
    async with maker() as s:
        (item,) = await review.list_pending(s, uid(user_auth))
        assert "314 days before you added this receipt" in item.date_note
        out = await review.merge_many(s, uid(user_auth), schemas.MergeMany(task_ids=[rid]))
        assert out.merged == 0 and out.skipped_ids == [rid]
    async with maker() as s:  # the owner merges it by hand, and can take it back
        await review.merge_task(s, uid(user_auth), rid)
    assert len(await comps(maker, tx)) >= 2
    async with maker() as s:
        await review.unmerge_task(s, uid(user_auth), rid)


async def test_a_misread_receipt_with_its_own_transaction_is_found_too(client, user_auth, acct, maker, data_dir):  # noqa: F811
    ocr = BILL.replace("18-12-26", "08-02-26") + "\nCard XXXX1234"
    rid = await receipt(maker, user_auth, data_dir, ocr=ocr, day="08-02-26")
    own = (await task_of(maker, rid)).linked_transaction_id
    assert own is not None
    async with maker() as s:  # booked when it was read
        await s.execute(text("UPDATE transactions SET created_at=:w, updated_at=:w WHERE id=:i"), {"w": SEEN, "i": own})
        await s.commit()
    tx = await bank(maker, user_auth, acct, link=True)
    task = await task_of(maker, rid)
    assert task.matched_transaction_id == tx and task.linked_transaction_id == own
    assert task.parsed_result["merge"]["merged"] is False and (await tx_of(maker, own)).status == "pending_review"


async def test_another_shops_equal_payment_is_left_alone(client, user_auth, acct, maker, data_dir):  # noqa: F811
    kw = dict(ocr=BILL.replace("18-12-26", "08-02-26"), day="08-02-26")
    rid = await receipt(maker, user_auth, data_dir, **kw)
    await bank(maker, user_auth, acct, desc="BLUE CAFE", link=True)
    task = await task_of(maker, rid)
    assert task.matched_transaction_id is None and task.parsed_result["unlinked_reason"] == "no_account"


async def test_an_imported_receipt_never_looks_past_its_date(client, user_auth, acct, maker, data_dir):  # noqa: F811
    task = AITask(type="receipt", mail_import_id=uuid.uuid4(), created_at=SEEN, parsed_result={})
    assert matcher.seen_day(task) is None
    assert matcher.seen_day(AITask(type="receipt", created_at=SEEN, parsed_result={"order_mail": True})) is None
    assert matcher.seen_day(AITask(type="receipt", created_at=SEEN, parsed_result={})) == date(2026, 12, 19)


# ------------------------------------------------------------------ receipts read before this


async def stored_wrong(maker, user_auth, data_dir, *, ocr):  # noqa: F811
    """As production stored it: an invented date, 95%, no account."""
    rid = await receipt(maker, user_auth, data_dir, ocr=ocr, day=None)
    async with maker() as s:
        task = await s.get(AITask, rid)
        parsed = {k: v for k, v in task.parsed_result.items() if k not in ("date_assumed", "printed_time")}
        task.parsed_result = {**parsed, "date": "2026-02-08", "confidence": 0.95, "unlinked_reason": "no_account"}
        task.matched_transaction_id = None
        assert (await s.execute(select(Receipt.ocr_text).where(Receipt.ai_task_id == rid))).scalar_one()
        await s.commit()
    return rid


@pytest.mark.parametrize("ocr, day", [(BILL, "2026-12-18"), (NO_HEADER, None)])
async def test_check_review_again_repairs_a_stored_receipt(client, user_auth, acct, maker, data_dir, ocr, day):  # noqa: F811
    rid = await stored_wrong(maker, user_auth, data_dir, ocr=ocr)
    tx = await bank(maker, user_auth, acct)  # booked by the old version: it did not link
    async with maker() as s:
        assert await recheck_review(s, uid(user_auth)) == 1
    task = await task_of(maker, rid)
    parsed = task.parsed_result
    assert task.matched_transaction_id == tx and parsed["merge"]["merged"] is False and "unlinked_reason" not in parsed
    assert parsed["date"] == day and parsed["date_read"] == "2026-02-08"
    async with maker() as s:
        assert await recheck_review(s, uid(user_auth)) == 0  # nothing left to do


async def test_creating_with_a_corrected_date_finds_the_payment(client, user_auth, acct, maker, data_dir):  # noqa: F811
    rid = await receipt(maker, user_auth, data_dir, ocr=BILL.replace("18-12-26", "08-02-26"), day="08-02-26", store="Unreadable")
    tx = await bank(maker, user_auth, acct)
    resp = await client.post(
        f"/review/tasks/{rid}/create", headers=user_auth["headers"],
        json={"account_id": acct["id"], "overrides": {"date": "2026-12-18T00:00:00"}},
    )
    assert resp.status_code == 201, resp.text
    task = await task_of(maker, rid)
    assert task.parsed_result["date"] == "2026-12-18" and task.parsed_result["date_read"] == "2026-02-08"
    assert task.matched_transaction_id == tx and task.parsed_result["merge"]["merged"] is False  # offered, not two silent expenses


# ------------------------------------------------------------------ review fixes


@pytest.mark.parametrize(
    "printed",
    [
        "18-12-2608:56 PM", "18/12/202608:56 PM", "2026-12-18T20:56:00", "Date18/12/2026", "DATE:18-12-2026TIME:20:56", "18-12-\n2026",
        "18 Dec\n2026", "18\u201312\u201326", "18 12 2026", "20261218", "Fri, 18 Dec, 8:56 PM", "Dec 18,\u00a02026", "18-12-26-08:56",
        "x" * 2100 + " Date: 18/12/2026",
    ],
)
def test_a_date_ocr_or_a_pdf_mangled_is_still_printed(printed):
    # the model read all of these before, and the text does print them: dropping them would lose the day and the time
    assert verified_date(date(2026, 12, 18), f"Shop\n{printed}\nTotal 429.00") == date(2026, 12, 18)


@pytest.mark.parametrize("invented", [date(2026, 2, 8), date(2027, 2, 2), date(2026, 9, 26), date(2026, 2, 28), date(2030, 1, 15)])
def test_expiry_and_quantity_columns_never_confirm_a_date(invented):
    assert verified_date(invented, NO_HEADER + "\n3 X TABLET 02/26 08 10.00\n4 Y 02/28 2 15 26") is None


def test_the_receipts_own_date_wins_over_a_due_or_expiry_date():
    assert verified_date(date(2026, 12, 25), "Bill Date: 18/12/2026\nDue Date: 25/12/2026") == date(2026, 12, 18)
    assert verified_date(date(2027, 11, 30), "Date: 18/12/2026\nExpiry Date: 30/11/2027") == date(2026, 12, 18)
    assert verified_date(None, "Delivery address: 4 Main Road, Invoice Date: 18/12/2026") == date(2026, 12, 18)
    for other in ("Next visit Date: 25/12/2026", "Date of Journey: 25/12/2026 06:00", "Warranty Date: 25/12/2026", "12 Marie 20 10:00"):
        assert verified_date(None, other) is None


def test_a_dollar_bill_is_read_month_first():
    assert validate_structure({"date": "05/12/2026", "currency": "USD"}).date == date(2026, 5, 12)
    assert validate_structure({"date": "05/12/2026", "currency": "EUR"}).date == date(2026, 12, 5)
    assert verified_date(None, "Date: 05/12/2026", currency="USD") == date(2026, 5, 12)


def test_hostile_text_is_read_in_bounded_time():
    import time as clock

    started = clock.monotonic()
    for piece in ("01/02/26 ", "date ", "18 12 ", "18 - ", "Dec 18 "):
        verified_date(date(2025, 12, 18), ((piece * 2000)[:1999] + "\n") * 100)
    assert clock.monotonic() - started < 5


@pytest.mark.parametrize(
    "a, b, same",
    [
        ("Ram Medicals", "UPI RAM MEDICALS", True), ("Ram Medicals", "Ram Medical Store", True), ("Blue Tokai Cafe", "BLUE TOKAI COFFEE BLR", True),
        ("Ram Medicals", "RAM KUMAR", False), ("Health Care", "HEALTH CARE", False), ("City Hospital", "CITY HOSPITAL", False),
        ("Food Court", "FOOD COURT", False), ("Tax Invoice", "INVOICE", False), ("Dr Lal", "DR PATHAK", False),
    ],
)
def test_same_shop(a, b, same):
    assert matcher.same_shop(a, b) is matcher.same_shop(b, a) is same


def test_last_weeks_equal_payment_is_another_purchase_when_the_date_was_read():
    f = facts(day=date(2026, 12, 18))
    assert matcher.decide(f, [cand(when=PAID - timedelta(days=6))]).action == "none"
    assert matcher.decide(facts(day=date(2026, 12, 13)), [cand()]).code == "date_disagrees"  # billed first, paid on delivery
    assumed = facts(day=date(2026, 12, 19), day_assumed=True)
    assert matcher.decide(assumed, [cand(when=PAID - timedelta(days=6))]).code == "date_disagrees"


async def test_last_weeks_equal_payment_does_not_stop_the_automatic_merge(client, user_auth, acct, maker, data_dir):  # noqa: F811
    await bank(maker, user_auth, acct, when=PAID - timedelta(days=6))
    rid = await receipt(maker, user_auth, data_dir)
    assert (await task_of(maker, rid)).parsed_result["unlinked_reason"] == "no_account"
    tx = await bank(maker, user_auth, acct, link=True)
    task = await task_of(maker, rid)
    assert task.matched_transaction_id == tx and task.parsed_result["merge"]["merged"] is True


@pytest.mark.parametrize("earlier", [1, 2])
async def test_the_payment_of_its_own_day_replaces_one_that_only_fits_a_wrong_date(client, user_auth, acct, maker, data_dir, earlier):  # noqa: F811
    for n in range(earlier):  # two of them are a tie
        await bank(maker, user_auth, acct, when=PAID - timedelta(days=5 + n))
    rid = await receipt(maker, user_auth, data_dir, ocr=NO_HEADER, day=None, time=None)
    first = await task_of(maker, rid)
    assert first.matched_transaction_id is not None and first.parsed_result["merge"]["date_disagrees"] is True
    await bank(maker, user_auth, acct, when=PAID - timedelta(days=4), link=True)  # no better: left as it was
    assert (await task_of(maker, rid)).matched_transaction_id == first.matched_transaction_id
    tx = await bank(maker, user_auth, acct, link=True)
    task = await task_of(maker, rid)
    merge = task.parsed_result["merge"]
    assert task.matched_transaction_id == tx and merge["merged"] is False and merge["why_code"] == "no_printed_time"
    assert "date_disagrees" not in merge and merge["tie"] is False


async def test_check_review_again_reads_a_date_that_was_thrown_away(client, user_auth, acct, maker, data_dir):  # noqa: F811
    rid = await stored_wrong(maker, user_auth, data_dir, ocr=BILL)
    async with maker() as s:  # added three weeks after the purchase, with no date
        task = await s.get(AITask, rid)
        task.parsed_result = {**task.parsed_result, "date": None, "date_assumed": "2027-01-08"}
        await s.commit()
    await set_added(maker, rid, SEEN + timedelta(days=20))
    tx = await bank(maker, user_auth, acct)
    async with maker() as s:
        assert await recheck_review(s, uid(user_auth)) == 1
    task = await task_of(maker, rid)
    assert task.matched_transaction_id == tx and task.parsed_result["date"] == "2026-12-18" and "date_assumed" not in task.parsed_result


async def test_another_users_payment_is_never_offered(client, user_auth, acct, maker, data_dir):  # noqa: F811
    other_auth = (
        await client.post("/auth/register", json={"email": "o2@example.com", "password": "password123", "name": "O", "default_currency": "INR"})
    ).json()
    await bank(maker, user_auth, acct)
    rid = await receipt(maker, other_auth, data_dir, ocr=NO_HEADER, day=None, time=None)
    async with maker() as s:
        assert await recheck_review(s, uid(other_auth)) == 0
    assert (await task_of(maker, rid)).matched_transaction_id is None


async def test_a_date_the_owner_corrected_is_no_longer_doubted(client, user_auth, acct, maker, data_dir):  # noqa: F811
    rid = await receipt(maker, user_auth, data_dir, ocr=BILL.replace("18-12-26", "08-02-26"), day="08-02-26")
    await bank(maker, user_auth, acct)
    async with maker() as s:  # not offered yet, as when the payment was booked by another path
        task = await s.get(AITask, rid)
        task.parsed_result = {**task.parsed_result, "unlinked_reason": "no_account"}
        await s.commit()
    resp = await client.post(
        f"/review/tasks/{rid}/create", headers=user_auth["headers"],
        json={"account_id": acct["id"], "overrides": {"date": "2026-11-10T00:00:00"}},
    )
    assert resp.status_code == 201, resp.text
    task = await task_of(maker, rid)
    assert task.matched_transaction_id is None and task.parsed_result["date_confirmed"] is True
    assert review._date_note(task) is None
