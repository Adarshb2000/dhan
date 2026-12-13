"""Phase 18.2 - receipts: printed time and payment line, receipt evidence, the time gate in both directions,
receipt-to-receipt duplicates, undo, migration. Mocked providers only."""

import asyncio
import itertools
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import select, text

from app.ai import duplicates as dup
from app.ai import receipt_evidence, receipt_processor as rp, reverse_link
from app.ai import transaction_matcher as matcher
from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.processing import get_item
from app.ai.worker_main import run_once
from app.config import settings
from app.models import AITask, DuplicatePair, Transaction, TransactionComponent, TransactionEvidence
from app.review import duplicates as review_dup
from app.review import service as review
from tests import test_release_prep as release_prep
from tests.test_phase_18_1 import (  # noqa: F401 - fixtures and helpers
    _secrets_key, acct, card, card_sms, drain, evidence, maker, sms, task_of, txs, uid, utc,
)
from tests.test_receipt_flow import STRUCT_KEY, CAT_KEY, add_receipt, leaf_id

IST = timezone(timedelta(hours=5, minutes=30))
_files = itertools.count()
GROCERIES = "expenses/essentials/groceries"


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


def ocr_text(total="250.00", printed="08:47 PM", card="XXXX4321", extra="", date="05/12/2025"):
    lines = ["FRESH MART", f"Date {date}"]
    if printed:
        lines.append(f"Time {printed}")
    lines += ["Milk 100.00", "Bread 120.00", f"TOTAL {total}"]
    if card:
        lines.append(f"Card {card}")
    if extra:
        lines.append(extra)
    return "\n".join(lines)


def llm(total="250.00", day="2025-12-05", time="20:47", method=None, last_four=None, items=None, store="Fresh Mart"):
    items = items if items is not None else [{"name": "Milk", "total": "100"}, {"name": "Bread", "total": "120"}]
    return MockProvider({
        STRUCT_KEY: {
            "store_name": store, "date": day, "total_amount": total, "currency": "INR", "items": items, "tax": "30",
            "time": time, "payment_method": method, "card_last_four": last_four,
        },
        CAT_KEY: {"categories": [GROCERIES] * len(items)},
    })


async def receipt(maker, user_auth, *, text_=None, provider=None, content=None, name=None):
    """One receipt through both stages (OCR, then text)."""
    name = name or f"r{next(_files)}.jpg"
    content = content if content is not None else b"\xff\xd8\xff\xe0" + uuid.uuid4().bytes
    tid = await add_receipt(maker, uid(user_auth), settings.data_dir, filename=name, content=content)
    provider = provider or llm()
    ocr = MockOCRProvider(text_ if text_ is not None else ocr_text())
    assert await run_once(maker, "w1", provider, ocr) is True
    await run_once(maker, "w1", provider, ocr)
    return tid


async def evidence_of(maker, kind=None):
    rows = await evidence(maker)
    return [e for e in rows if kind is None or e.kind == kind]


async def bank_sms(maker, user_auth, *, time="20:52:00", amount="250.00"):
    tid = await sms(maker, user_auth, card_sms(time=time, amount=amount, merchant="FRESH MART"))
    await drain(maker)
    return (await task_of(maker, tid)).linked_transaction_id


# ------------------------------------------------------------------ the prompt: time and payment line


def test_printed_time_is_a_real_24_hour_time():
    assert str(rp.clean_print_time("20:47")) == "20:47:00"
    assert str(rp.clean_print_time("8:47 PM")) == "20:47:00"
    assert str(rp.clean_print_time("12:05 AM")) == "00:05:00"
    assert str(rp.clean_print_time("12:05 PM")) == "12:05:00"
    assert str(rp.clean_print_time("20:47:59")) == "20:47:00"
    for bad in ("25:00", "20:61", "13:00 PM", "0:30 AM", "noon", "2047", "", None, 2047, "20:47 xx"):
        assert rp.clean_print_time(bad) is None


def test_the_model_time_must_be_in_the_text_and_the_text_decides_am_pm():
    claimed = rp.clean_print_time("20:47")
    assert rp.verified_print_time(claimed, "Time 08:47 PM") == claimed
    assert rp.verified_print_time(claimed, "Time 20:47:12") == claimed
    # the model forgot to add 12 hours: the print says PM
    assert str(rp.verified_print_time(rp.clean_print_time("08:47"), "Time 08:47 PM")) == "20:47:00"
    # the model invented a time, or the text prints it without AM/PM differently: no time at all
    assert rp.verified_print_time(claimed, "TOTAL 250.00\nGSTIN 07AAAAA0000A1Z5") is None
    assert rp.verified_print_time(rp.clean_print_time("20:47"), "Time 08:47") is None
    assert rp.verified_print_time(None, "Time 08:47") is None
    fuel = rp.clean_print_time("07:12")
    assert rp.verified_print_time(fuel, "Date:20/11/2026 Time:07:12\nNozzle: 3") == fuel  # a colon right before the time
    assert rp.verified_print_time(fuel, "opened 12:07:12") is None  # the minutes and seconds of another time


def test_payment_line_is_validated():
    assert [rp.clean_method(v) for v in ("Card", "UPI", " cash ", "GPay", "cheque", None, 3)] == ["card", "upi", "cash", "upi", None, None, None]
    assert rp.clean_card_digits("1234") == "1234" and rp.clean_card_digits("XXXX1234") == "1234"
    for bad in ("123", "12345", "12ab", "", None, True, "x1234x"):
        assert rp.clean_card_digits(bad) is None
    data = rp.validate_structure({"total_amount": "10", "time": "9:15 pm", "payment_method": "debit card", "card_last_four": "4 digits"})
    assert str(data.time) == "21:15:00" and data.payment_method == "card" and data.card_last_four is None


def test_receipt_moment_is_ist_minute_or_the_day():
    moment, precision, source = receipt_evidence.receipt_moment(datetime(2025, 12, 5).date(), rp.clean_print_time("20:47"))
    assert (moment, precision, source) == (datetime(2025, 12, 5, 20, 47, tzinfo=IST), "minute", "receipt_print")
    assert moment.utcoffset() == timedelta(0)  # stored as UTC
    moment, precision, source = receipt_evidence.receipt_moment(datetime(2025, 12, 5).date(), None)
    assert (precision, source) == ("day", "receipt_print") and moment == datetime(2025, 12, 5, 12, tzinfo=IST)


def test_slip_reference_is_read_by_the_same_regex_as_bank_text():
    from app.ai.parsing import extract_rrn
    assert extract_rrn("CARD SALE\nRRN: 123456789012\nAUTH 99") == "123456789012"
    assert extract_rrn("UPI Ref No 123456789012") == "123456789012"
    assert extract_rrn("Invoice 123456789012") is None
    assert extract_rrn("RRN 1234567890123456") is None  # not twelve digits


def test_dead_fuzzy_window_is_gone():
    for name in ("score_match", "SCORE_WINDOW", "AMOUNT_TOLERANCE", "DATE_TOLERANCE_DAYS", "SCORE_EXACT_SAME_DAY"):
        assert not hasattr(matcher, name)


# ------------------------------------------------------------------ what a receipt stores


async def test_receipt_stores_printed_time_payment_and_evidence(client, maker, user_auth, card):
    tid = await receipt(maker, user_auth, text_=ocr_text(extra="RRN 123456789012\nCard XXXX4321"), provider=llm(method="card"))
    task = await task_of(maker, tid)
    parsed = task.parsed_result
    assert parsed["printed_time"] == "20:47" and parsed["payment_method"] == "card" and parsed["card_last_four"] == "4321"
    assert parsed["rrn"] == "123456789012" and len(parsed["file_sha256"]) == 64
    (tx,) = await txs(maker)
    assert tx.date == datetime(2025, 12, 5, 20, 47, tzinfo=IST) and (tx.time_precision, tx.time_source) == ("minute", "receipt_print")
    assert tx.status == "pending_review"
    (ev,) = await evidence_of(maker, "receipt")
    assert (ev.link, ev.transaction_id, ev.task_id) == ("primary", tx.id, tid)
    assert (ev.amount, ev.occurred_at, ev.time_precision, ev.last_four, ev.method, ev.rrn) == (
        D("250.00"), tx.date, "minute", "4321", "card", "123456789012",
    )
    assert ev.file_sha256 == parsed["file_sha256"]


async def test_receipt_without_a_printed_time_is_stored_at_day_precision(client, maker, user_auth, card):
    tid = await receipt(maker, user_auth, text_=ocr_text(printed=None), provider=llm(time=None))
    (tx,) = await txs(maker)
    assert (tx.time_precision, tx.time_source) == ("day", "receipt_print") and tx.date == datetime(2025, 12, 5, 12, tzinfo=IST)
    assert "printed_time" not in (await task_of(maker, tid)).parsed_result
    (ev,) = await evidence_of(maker, "receipt")
    assert ev.time_precision == "day"


async def test_a_time_the_text_does_not_print_is_dropped(client, maker, user_auth, card):
    tid = await receipt(maker, user_auth, text_=ocr_text(printed=None), provider=llm(time="20:47"))  # the model invented it
    assert "printed_time" not in (await task_of(maker, tid)).parsed_result
    assert (await txs(maker))[0].time_precision == "day"


async def test_a_reference_the_model_invents_is_never_used(client, maker, user_auth, card):
    provider = MockProvider({
        STRUCT_KEY: {"store_name": "X", "date": "2025-12-05", "total_amount": "250.00", "currency": "INR", "items": [],
                     "time": "20:47", "rrn": "999999999999", "reference": "999999999999"},
        CAT_KEY: {"categories": []},
    })
    tid = await receipt(maker, user_auth, provider=provider)
    assert "rrn" not in (await task_of(maker, tid)).parsed_result
    assert (await evidence_of(maker, "receipt"))[0].rrn is None


# ------------------------------------------------------------------ forward: receipt after the bank message


async def test_restaurant_bill_printed_40_minutes_before_the_sms_is_auto(client, maker, user_auth, card):
    bank = await bank_sms(maker, user_auth, time="20:52:00")
    tid = await receipt(maker, user_auth, text_=ocr_text(printed="08:12 PM"), provider=llm(time="20:12"))
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == bank and t.parsed_result["merge"]["merged"] is True
    assert t.parsed_result["merge"]["why_code"] == "time_window"
    assert len(await txs(maker)) == 1
    ev = await evidence_of(maker, "receipt")
    assert [(e.transaction_id, e.link) for e in ev] == [(bank, "duplicate")]  # evidence of the bank transaction now


async def test_twelve_hour_print_0847_pm_against_bank_2052_is_auto(client, maker, user_auth, card):
    bank = await bank_sms(maker, user_auth, time="20:52:00")
    tid = await receipt(maker, user_auth, text_=ocr_text(printed="08:47 PM"), provider=llm(time="20:47"))
    assert (await task_of(maker, tid)).matched_transaction_id == bank
    # the model slipped (08:47) but the text says PM: the text wins and it is still the same payment
    tid2 = await receipt(maker, user_auth, text_=ocr_text(printed="08:47 PM", total="400.00"), provider=llm(time="08:47", total="400.00"))
    assert (await task_of(maker, tid2)).parsed_result["printed_time"] == "20:47"


async def test_twelve_hour_misread_0847_am_against_2052_is_a_possible_match_not_auto(client, maker, user_auth, card):
    # 22.19: there is no time veto any more; a wrong print only keeps it out of auto and Review decides.
    bank = await bank_sms(maker, user_auth, time="20:52:00")
    tid = await receipt(maker, user_auth, text_=ocr_text(printed="08:47 AM"), provider=llm(time="08:47"))
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == bank and t.parsed_result["merge"]["merged"] is False
    assert t.parsed_result["merge"]["why_code"] == "time_outside_window"
    assert t.linked_transaction_id is None  # a forward possible match makes no transaction of its own


async def test_no_printed_time_is_a_possible_match_never_auto(client, maker, user_auth, card):
    bank = await bank_sms(maker, user_auth)
    tid = await receipt(maker, user_auth, text_=ocr_text(printed=None), provider=llm(time=None))
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == bank and t.parsed_result["merge"]["merged"] is False
    assert t.parsed_result["merge"]["why_code"] == "no_printed_time" and t.linked_transaction_id is None
    async with maker() as s:
        item = await get_item(s, uid(user_auth), tid)
        assert item["outcome"] == "review" and "no time" in item["reason"]


async def test_slip_reference_equal_to_the_bank_reference_is_auto_even_two_hours_apart(client, maker, user_auth, acct):
    body = "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA fresh@icici (UPI Ref No 123456789012)"
    await sms(maker, user_auth, body, received="2025-12-05T15:22:00+00:00")  # 20:52 IST
    await drain(maker)
    (bank_tx,) = await txs(maker)
    tid = await receipt(
        maker, user_auth, text_=ocr_text(printed="06:50 PM", card="XXXX1234", extra="UPI Ref No 123456789012"), provider=llm(time="18:50"),
    )
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == bank_tx.id and t.parsed_result["merge"]["merged"] is True
    assert t.parsed_result["merge"]["why_code"] == "same_reference"


async def test_slip_reference_that_differs_from_the_bank_reference_changes_nothing(client, maker, user_auth, acct):
    body = "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA fresh@icici (UPI Ref No 123456789012)"
    await sms(maker, user_auth, body, received="2025-12-05T15:22:00+00:00")
    await drain(maker)
    tid = await receipt(
        maker, user_auth, text_=ocr_text(printed="06:50 PM", card="XXXX1234", extra="RRN 555566667777"), provider=llm(time="18:50"),
    )
    t = await task_of(maker, tid)
    assert t.parsed_result["merge"]["merged"] is False  # two hours apart and no shared reference: possible only


async def test_cash_receipt_against_a_card_sms_with_the_same_amount_is_not_auto(client, maker, user_auth, card):
    bank = await bank_sms(maker, user_auth, time="20:52:00")
    tid = await receipt(maker, user_auth, text_=ocr_text(printed="08:47 PM", card=None, extra="PAID BY CASH"), provider=llm(method="cash"))
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == bank and t.parsed_result["merge"]["merged"] is False
    assert t.parsed_result["merge"]["why_code"] == "cash"


async def test_card_last_four_mismatch_is_not_auto(client, maker, user_auth, card):
    bank = await bank_sms(maker, user_auth, time="20:52:00")
    tid = await receipt(maker, user_auth, text_=ocr_text(printed="08:47 PM", card="XXXX9999"), provider=llm())
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == bank and t.parsed_result["merge"]["merged"] is False
    assert t.parsed_result["merge"]["why_code"] == "other_card"
    assert t.parsed_result["card_last_four"] == "9999"


async def test_two_coffees_five_minutes_apart_are_never_cross_merged(client, maker, user_auth, card):
    first = await bank_sms(maker, user_auth, time="09:01:00", amount="180.00")
    second = await bank_sms(maker, user_auth, time="09:06:00", amount="180.00")
    assert first != second
    r1 = await receipt(maker, user_auth, text_=ocr_text("180.00", "09:00 AM"), provider=llm("180.00", time="09:00"))
    r2 = await receipt(maker, user_auth, text_=ocr_text("180.00", "09:05 AM"), provider=llm("180.00", time="09:05"))
    for rid in (r1, r2):
        t = await task_of(maker, rid)
        merge = t.parsed_result.get("merge") or {}
        assert merge.get("merged") is not True, "a receipt was merged although two payments fit it"
        assert merge.get("tie") is True or t.linked_transaction_id is not None
    for tx_id in (first, second):
        async with maker() as s:  # neither bank transaction took a receipt
            n = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == tx_id))).scalars().all()
            assert len(n) == 1


async def test_two_coffees_six_hours_apart_are_a_tie_now_there_is_no_veto(client, maker, user_auth, card):
    first = await bank_sms(maker, user_auth, time="09:01:00", amount="180.00")
    second = await bank_sms(maker, user_auth, time="15:30:00", amount="180.00")  # 6 h later: 22.19, no veto, so a tie
    r1 = await receipt(maker, user_auth, text_=ocr_text("180.00", "09:00 AM"), provider=llm("180.00", time="09:00"))
    t = await task_of(maker, r1)
    assert t.matched_transaction_id == first and t.parsed_result["merge"]["merged"] is False
    assert t.parsed_result["merge"]["tie"] is True and second is not None  # the nearer one is offered first


async def test_a_split_bearing_transaction_is_never_auto_merged(client, maker, user_auth, card):
    from app.models import Split
    bank = await bank_sms(maker, user_auth)
    async with maker() as s:
        s.add(Split(transaction_id=bank, person_name="Asha", amount=D("50.00"), type="owed_to_me", is_settled=True))
        await s.commit()
    t = await task_of(maker, await receipt(maker, user_auth))
    assert t.matched_transaction_id == bank and t.parsed_result["merge"]["merged"] is False


# ------------------------------------------------------------------ reverse: the receipt arrives first


async def test_receipt_first_then_sms_inside_the_window_auto_merges(client, maker, user_auth, card):
    tid = await receipt(maker, user_auth, text_=ocr_text(printed="08:12 PM"), provider=llm(time="20:12"))
    own = (await task_of(maker, tid)).linked_transaction_id
    bank = await bank_sms(maker, user_auth, time="20:52:00")
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == bank and t.parsed_result["merge"]["merged"] is True and t.parsed_result["merge"]["reverse"] is True
    assert t.parsed_result["merge"]["why_code"] == "time_window"
    assert [x.id for x in await txs(maker)] == [bank]
    ev = await evidence_of(maker, "receipt")
    assert [(e.transaction_id, e.link) for e in ev] == [(bank, "duplicate")]  # moved off the deleted own transaction
    assert own != bank


async def test_receipt_first_then_sms_far_apart_is_possible_only(client, maker, user_auth, card):
    # 22.19: no veto; a print 12 hours off is a possible match for Review, never merged by itself.
    tid = await receipt(maker, user_auth, text_=ocr_text(printed="08:47 AM"), provider=llm(time="08:47"))
    bank = await bank_sms(maker, user_auth, time="20:52:00")
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == bank and t.parsed_result["merge"]["merged"] is False and t.linked_transaction_id is not None
    assert len(await txs(maker)) == 2


async def test_receipt_first_then_sms_outside_the_window_is_possible_only(client, maker, user_auth, card):
    tid = await receipt(maker, user_auth, text_=ocr_text(printed="06:30 PM"), provider=llm(time="18:30"))  # 2 h 22 before
    bank = await bank_sms(maker, user_auth, time="20:52:00")
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == bank and t.parsed_result["merge"]["merged"] is False
    assert t.parsed_result["merge"]["why_code"] == "time_outside_window" and t.linked_transaction_id is not None


async def test_receipt_first_with_no_time_is_possible_only(client, maker, user_auth, card):
    tid = await receipt(maker, user_auth, text_=ocr_text(printed=None), provider=llm(time=None))
    bank = await bank_sms(maker, user_auth)
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == bank and t.parsed_result["merge"]["merged"] is False


async def test_two_receipts_for_one_payment_never_auto_merge_either(client, maker, user_auth, card):
    # Different totals would not tie; the same total on the same day is a possible duplicate of the receipts.
    r1 = await receipt(maker, user_auth, text_=ocr_text(printed="08:12 PM"), provider=llm(time="20:12"))
    r2 = await receipt(maker, user_auth, text_=ocr_text(printed="08:20 PM"), provider=llm(time="20:20"))
    await bank_sms(maker, user_auth, time="20:52:00")
    for rid in (r1, r2):
        assert (await task_of(maker, rid)).parsed_result.get("merge", {}).get("merged") is not True


async def test_reverse_reference_beats_the_time_gate(client, maker, user_auth, acct):
    tid = await receipt(
        maker, user_auth, text_=ocr_text(printed="06:50 PM", card="XXXX1234", extra="UPI Ref No 123456789012"), provider=llm(time="18:50"),
    )
    body = "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA fresh@icici (UPI Ref No 123456789012)"
    await sms(maker, user_auth, body, received="2025-12-05T15:22:00+00:00")
    await drain(maker)
    t = await task_of(maker, tid)
    assert t.parsed_result["merge"]["merged"] is True and t.parsed_result["merge"]["why_code"] == "same_reference"
    # the receipt's reference never took the UPI key: the bank row still owns it
    rows = [e for e in await evidence(maker) if e.rrn == "123456789012" and e.kind != "receipt"]
    assert len(rows) == 1 and rows[0].link == "primary"


# ------------------------------------------------------------------ receipt to receipt


async def test_the_same_receipt_photographed_twice_goes_to_review_not_to_the_books(client, maker, user_auth, card):
    r1 = await receipt(maker, user_auth)
    r2 = await receipt(maker, user_auth)  # a second photograph: other bytes, same total, day and printed time
    first, second = await txs(maker)
    t2 = await task_of(maker, r2)
    assert t2.parsed_result["possible_duplicate_of"] == str(first.id)
    assert second.status == "pending_review"
    (flag,) = [e for e in await evidence_of(maker, "receipt") if e.possible_of]
    assert flag.transaction_id == second.id and flag.possible_of == first.id
    assert "same day" in flag.possible_reason and "20:47" in flag.possible_reason
    async with maker() as s:
        kinds = [i.kind for i in await review.list_pending(s, uid(user_auth))]
        assert kinds.count("possible_duplicate") == 1
        item = await get_item(s, uid(user_auth), r2)
        assert item["outcome"] == "review" and "same receipt" in item["reason"]
    assert (await task_of(maker, r1)).parsed_result.get("possible_duplicate_of") is None


async def test_the_same_file_uploaded_twice_is_flagged_as_the_same_file_never_dropped(client, maker, user_auth, card):
    same = b"\xff\xd8\xff\xe0" + b"same-bytes"
    await receipt(maker, user_auth, content=same)
    r2 = await receipt(maker, user_auth, content=same, text_=ocr_text(printed=None), provider=llm(time=None))  # even if the totals read differently
    t2 = await task_of(maker, r2)
    assert t2.linked_transaction_id is not None  # never auto-dropped: it has its own pending transaction
    (flag,) = [e for e in await evidence_of(maker, "receipt") if e.possible_of]
    assert "same file" in flag.possible_reason
    assert len(await txs(maker)) == 2


async def test_two_different_receipts_with_the_same_total_on_another_day_are_not_flagged(client, maker, user_auth, card):
    await receipt(maker, user_auth)
    await receipt(maker, user_auth, text_=ocr_text(date="06/12/2025"), provider=llm(day="2025-12-06"))
    assert not [e for e in await evidence_of(maker, "receipt") if e.possible_of]


async def test_a_different_total_is_never_a_receipt_twin(client, maker, user_auth, card):
    await receipt(maker, user_auth)
    await receipt(maker, user_auth, text_=ocr_text("251.00"), provider=llm("251.00"))
    assert not [e for e in await evidence_of(maker, "receipt") if e.possible_of]


async def test_e_bill_pdf_and_a_screenshot_with_the_same_total_and_date_go_to_review(client, maker, user_auth, card):
    await receipt(maker, user_auth, text_=ocr_text(printed=None), provider=llm(time=None), name="bill.jpg")
    await receipt(maker, user_auth, text_=ocr_text(printed=None), provider=llm(time=None), name="screenshot.png")
    (flag,) = [e for e in await evidence_of(maker, "receipt") if e.possible_of]
    assert "no printed time" in flag.possible_reason


async def test_receipt_twin_of_a_receipt_already_merged_into_a_bank_transaction(client, maker, user_auth, card):
    bank = await bank_sms(maker, user_auth)
    await receipt(maker, user_auth)  # merged automatically
    r2 = await receipt(maker, user_auth)  # photographed again: must not become a second expense
    t2 = await task_of(maker, r2)
    assert t2.parsed_result["possible_duplicate_of"] == str(bank)
    assert t2.matched_transaction_id is None and t2.linked_transaction_id is not None


async def test_receipts_on_different_cards_with_the_same_total_are_still_only_a_review_card(client, maker, user_auth, card):
    # never merged, only asked: same total, same day
    await receipt(maker, user_auth)
    await receipt(maker, user_auth, text_=ocr_text(printed="09:30 PM"), provider=llm(time="21:30"))
    (flag,) = [e for e in await evidence_of(maker, "receipt") if e.possible_of]
    assert "21:30" in flag.possible_reason


# ------------------------------------------------------------------ review answers and undo


async def _flagged_pair(maker, user_auth, items_second=None):
    await receipt(maker, user_auth)
    provider = llm(items=items_second) if items_second is not None else llm()
    r2 = await receipt(maker, user_auth, provider=provider)
    first, second = await txs(maker)
    return first, second, r2


async def test_same_removes_the_copy_and_undo_restores_it(client, maker, user_auth, card):
    first, second, r2 = await _flagged_pair(maker, user_auth)
    async with maker() as s:
        res = await review_dup.same(s, uid(user_auth), second.id)
    assert [x.id for x in await txs(maker)] == [first.id]
    rows = await evidence_of(maker, "receipt")
    assert {e.transaction_id for e in rows} == {first.id} and sorted(e.link for e in rows) == ["duplicate", "primary"]
    t2 = await task_of(maker, r2)
    assert t2.linked_transaction_id == first.id and t2.parsed_result["duplicate_of"]["transaction_id"] == str(first.id)
    async with maker() as s:
        undone = await review_dup.undo(s, uid(user_auth), res.evidence_id)
    assert len(await txs(maker)) == 2
    restored = undone.transaction
    assert restored.id != first.id
    row = [x for x in await txs(maker) if x.id == restored.id][0]
    assert (row.ai_source, row.time_precision, row.time_source) == ("receipt", "minute", "receipt_print")
    assert row.date == datetime(2025, 12, 5, 20, 47, tzinfo=IST)
    t2 = await task_of(maker, r2)
    assert t2.linked_transaction_id == restored.id
    async with maker() as s:  # the pair is remembered: not flagged again
        assert (await s.execute(select(DuplicatePair))).scalars().first() is not None


async def test_same_keeps_the_receipt_with_more_items(client, maker, user_auth, card):
    # the first receipt read badly (one line), the second read the items
    await receipt(maker, user_auth, provider=llm(items=[{"name": "Groceries", "total": "250"}]))
    r2 = await receipt(maker, user_auth)
    first, second = await txs(maker)
    async with maker() as s:
        res = await review_dup.same(s, uid(user_auth), second.id)
    survivors = await txs(maker)
    assert [x.id for x in survivors] == [second.id]  # the richer one stays; the poorer is gone
    assert len(await evidence_of(maker, "receipt")) == 2
    assert (await task_of(maker, r2)).linked_transaction_id == second.id
    async with maker() as s:
        await review_dup.undo(s, uid(user_auth), res.evidence_id)
    assert len(await txs(maker)) == 2


async def test_same_keeps_the_other_when_it_was_edited_by_the_user(client, maker, user_auth, card):
    await receipt(maker, user_auth, provider=llm(items=[{"name": "Groceries", "total": "250"}]))
    await receipt(maker, user_auth)
    first, second = await txs(maker)
    async with maker() as s:
        await s.execute(text("UPDATE transactions SET notes = 'mine' WHERE id = :i"), {"i": first.id})
        await s.commit()
    async with maker() as s:
        await review_dup.same(s, uid(user_auth), second.id)
    assert [x.id for x in await txs(maker)] == [first.id]


async def test_different_keeps_both_and_remembers(client, maker, user_auth, card):
    first, second, _ = await _flagged_pair(maker, user_auth)
    async with maker() as s:
        await review_dup.different(s, uid(user_auth), second.id)
    assert len(await txs(maker)) == 2
    assert not [e for e in await evidence_of(maker, "receipt") if e.possible_of]
    async with maker() as s:
        assert "possible_duplicate" not in [i.kind for i in await review.list_pending(s, uid(user_auth))]


async def test_not_a_purchase_discards_the_copy(client, maker, user_auth, card):
    first, second, _ = await _flagged_pair(maker, user_auth)
    async with maker() as s:
        await review_dup.not_a_purchase(s, uid(user_auth), second.id)
    assert [x.status for x in await txs(maker)].count("discarded") == 1


async def test_a_discarded_receipt_is_not_a_twin_of_a_later_one(client, maker, user_auth, card):
    first, second, _ = await _flagged_pair(maker, user_auth)
    async with maker() as s:
        await review_dup.not_a_purchase(s, uid(user_auth), second.id)
    async with maker() as s:
        await s.execute(text("UPDATE transactions SET status='discarded' WHERE id=:i"), {"i": first.id})
        await s.commit()
    await receipt(maker, user_auth)
    assert not [e for e in await evidence_of(maker, "receipt") if e.possible_of]  # both earlier ones are discarded: no flag


async def test_unmerging_a_receipt_returns_its_evidence(client, maker, user_auth, card):
    bank = await bank_sms(maker, user_auth)
    rid = await receipt(maker, user_auth)
    assert [(e.transaction_id, e.link) for e in await evidence_of(maker, "receipt")] == [(bank, "duplicate")]
    async with maker() as s:
        await review.unmerge_task(s, uid(user_auth), rid)
    assert await evidence_of(maker, "receipt") == []  # it had no transaction of its own: nothing to keep
    # and the same receipt arriving first, merged in reverse, then unmerged: back on its own transaction
    rid2 = await receipt(maker, user_auth, text_=ocr_text(total="90.00"), provider=llm(total="90.00"))
    own = (await task_of(maker, rid2)).linked_transaction_id
    bank2 = await bank_sms(maker, user_auth, amount="90.00")
    assert (await task_of(maker, rid2)).parsed_result["merge"]["merged"] is True
    async with maker() as s:
        await review.unmerge_task(s, uid(user_auth), rid2)
    (ev,) = [e for e in await evidence_of(maker, "receipt") if e.task_id == rid2]
    restored = (await task_of(maker, rid2)).linked_transaction_id
    assert restored is not None and restored != own and (ev.transaction_id, ev.link) == (restored, "primary")
    row = [x for x in await txs(maker) if x.id == restored][0]
    assert (row.time_precision, row.time_source) == ("minute", "receipt_print")
    assert bank2 != restored


# ------------------------------------------------------------------ locking


async def test_the_duplicate_lock_is_taken_before_receipts_are_matched_or_written(client, maker, user_auth, card, monkeypatch):
    order = []
    real_lock, real_find, real_twin = dup.lock_user, matcher.find_candidates, receipt_evidence.find_twin

    async def lock(*a, **k):
        order.append("lock")
        return await real_lock(*a, **k)

    async def find(*a, **k):
        order.append("candidates")
        return await real_find(*a, **k)

    async def twin(*a, **k):
        order.append("twin")
        return await real_twin(*a, **k)

    monkeypatch.setattr(dup, "lock_user", lock)
    monkeypatch.setattr(matcher, "find_candidates", find)
    monkeypatch.setattr(receipt_evidence, "find_twin", twin)
    await receipt(maker, user_auth)
    assert order[:3] == ["lock", "twin", "candidates"]


async def test_a_busy_duplicate_lock_puts_the_receipt_back_instead_of_failing_it(client, maker, user_auth, card, monkeypatch):
    async def busy(*a, **k):
        raise dup.LockBusy()

    monkeypatch.setattr(dup, "lock_user", busy)
    tid = await add_receipt(maker, uid(user_auth), settings.data_dir, filename="busy.jpg", content=b"\xff\xd8\xff\xe0busy")
    provider, ocr = llm(), MockOCRProvider(ocr_text())
    await run_once(maker, "w1", provider, ocr)
    await run_once(maker, "w1", provider, ocr)
    t = await task_of(maker, tid)
    async with maker() as s:
        stored = (await s.execute(select(AITask.ocr_text).where(AITask.id == tid))).scalar_one()
    assert t.status == "queued" and t.model == "text" and stored  # waits, keeps its text, nothing written
    assert await txs(maker) == []


# ------------------------------------------------------------------ Processing details


async def test_processing_shows_the_printed_time_and_payment_line(client, maker, user_auth, card):
    tid = await receipt(maker, user_auth, text_=ocr_text(extra="RRN 123456789012"), provider=llm(method="card"))
    async with maker() as s:
        item = await get_item(s, uid(user_auth), tid)
    d = item["details"]
    assert d["time"] == "20:47" and d["time_precision"] == "minute" and d["time_source"] == "receipt_print"
    assert d["payment"] == "Card ending 4321" and d["reference"] == "1234...012"
    assert "rrn" not in d and "file_sha256" not in d


# ------------------------------------------------------------------ migration


async def test_migration_0010_backfills_receipt_evidence_and_round_trips(monkeypatch, tmp_path):
    monkeypatch.setattr(release_prep, "SCRATCH_DB", "paisa_migration_scratch_182")
    db_url = await release_prep._scratch_db(create=True)
    try:
        assert release_prep._alembic(db_url, "upgrade", "0009").returncode == 0
        stored = tmp_path / "r.jpg"
        stored.write_bytes(b"\xff\xd8\xff\xe0file")
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            user, bank, own_task, merged_task = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            await conn.execute("INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1, 'x', 'n', 'INR', 'u1')", user)
            await conn.execute(
                "INSERT INTO accounts (id, user_id, name, type, currency, opening_balance, last_four_digits, is_active)"
                " VALUES ($1, $2, 'Bank', 'bank', 'INR', 0, '1234', true)", bank, user,
            )
            await conn.execute("INSERT INTO ai_tasks (id, user_id, type, status, model) VALUES ($1, $2, 'receipt', 'completed', 'text')", own_task, user)
            merged_into = uuid.uuid4()
            await conn.execute(
                "INSERT INTO transactions (id, user_id, date, description, total_amount, currency, exchange_rate, type, source_account_id,"
                " status, ai_source, ai_task_id) VALUES ($1, $2, '2025-12-05 00:00+00', 'Fresh Mart', 250, 'INR', 1, 'expense', $3, 'pending_review', 'receipt', $4)",
                uuid.uuid4(), user, bank, own_task,
            )
            await conn.execute(
                "INSERT INTO receipts (id, ai_task_id, file_path, file_type, original_filename, is_password_protected, needs_password)"
                " VALUES (gen_random_uuid(), $1, $2, 'image', 'r.jpg', false, false)", own_task, str(stored),
            )
            await conn.execute(
                "INSERT INTO transactions (id, user_id, date, description, total_amount, currency, exchange_rate, type, source_account_id,"
                " status, ai_source) VALUES ($1, $2, '2025-12-06 12:00+00', 'Bank', 99, 'INR', 1, 'expense', $3, 'confirmed', 'sms')",
                merged_into, user, bank,
            )
            await conn.execute(
                "INSERT INTO ai_tasks (id, user_id, type, status, model, parsed_result, matched_transaction_id)"
                " VALUES ($1, $2, 'receipt', 'completed', 'text', $3::jsonb, $4)", merged_task, user,
                json.dumps({"total_amount": "99.00", "date": "2025-12-06", "store_name": "Shop", "merge": {"merged": True}}), merged_into,
            )
            # a receipt transaction whose task is gone still gets its row, and a bad stored total is skipped
            await conn.execute(
                "INSERT INTO transactions (id, user_id, date, description, total_amount, currency, exchange_rate, type, source_account_id,"
                " status, ai_source) VALUES (gen_random_uuid(), $1, '2025-12-07 00:00+00', 'Orphan', 77, 'INR', 1, 'expense', $2, 'pending_review', 'receipt')",
                user, bank,
            )
            await conn.execute(
                "INSERT INTO ai_tasks (id, user_id, type, status, model, parsed_result, matched_transaction_id)"
                " VALUES (gen_random_uuid(), $1, 'receipt', 'completed', 'text', $2::jsonb, $3)", user,
                json.dumps({"total_amount": "abc", "date": "2025-12-06", "merge": {"merged": True}}), merged_into,
            )
        finally:
            await conn.close()
        for args in (("upgrade", "head"), ("check",)):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            got = await conn.fetch(
                "SELECT link, amount, last_four, time_precision, method, (file_sha256 IS NOT NULL) AS sha FROM transaction_evidence"
                " WHERE kind = 'receipt' ORDER BY amount"
            )
            assert [(r["link"], int(r["amount"]), r["last_four"], r["time_precision"], r["method"], r["sha"]) for r in got] == [
                ("primary", 77, "1234", "day", None, False),
                ("duplicate", 99, "1234", "day", None, False),  # no stored file: no hash, the row is kept
                ("primary", 250, "1234", "day", None, True),
            ]
            # a receipt's reference never takes the UPI key
            await conn.execute(
                "INSERT INTO transaction_evidence (id, user_id, transaction_id, kind, link, amount, currency, direction, occurred_at, time_precision, rrn)"
                " SELECT gen_random_uuid(), user_id, transaction_id, 'receipt', 'primary', amount, currency, direction, occurred_at, time_precision, '123456789012'"
                " FROM transaction_evidence WHERE kind = 'receipt' LIMIT 1"
            )
            await conn.execute(
                "INSERT INTO transaction_evidence (id, user_id, transaction_id, kind, link, amount, currency, direction, occurred_at, time_precision, rrn)"
                " SELECT gen_random_uuid(), user_id, transaction_id, 'receipt', 'primary', amount, currency, direction, occurred_at, time_precision, '123456789012'"
                " FROM transaction_evidence WHERE kind = 'receipt' LIMIT 1"
            )
        finally:
            await conn.close()
        for args in (("downgrade", "0009"), ("upgrade", "head"), ("check",)):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            assert await conn.fetchval("SELECT count(*) FROM transaction_evidence WHERE kind = 'receipt'") == 3  # rebuilt by the upgrade
        finally:
            await conn.close()
    finally:
        await release_prep._scratch_db(create=False)


# ------------------------------------------------------------------ review round: gaps found by the reviewer


def test_a_print_time_must_sit_on_a_print_time_line():
    claimed = rp.clean_print_time("23:59")
    assert rp.verified_print_time(claimed, "Date 05/12/2025 Time 20:47\nOffer valid till 23:59") is None
    assert rp.verified_print_time(claimed, "Time 23:59") == claimed
    assert rp.verified_print_time(claimed, "05/12/2025 23:59") == claimed  # right after the date
    assert rp.verified_print_time(claimed, "Time 23:59 (reprint)") is None
    assert rp.verified_print_time(claimed, "Delivery ETA Time 23:59") is None
    assert rp.verified_print_time(claimed, "Open 9:00 - 23:59") is None
    assert rp.verified_print_time(claimed, "Call us at 23:59") is None  # no label, no date


async def test_a_same_file_without_an_account_is_a_duplicate_card_with_its_reason(client, maker, user_auth, card):
    same = b"\xff\xd8\xff\xe0" + b"upi-slip"
    await receipt(maker, user_auth, content=same, text_=ocr_text(card=None))  # no card digits: no account, nothing booked
    r2 = await receipt(maker, user_auth, content=same, text_=ocr_text(card=None))
    t2 = await task_of(maker, r2)
    assert t2.parsed_result["unlinked_reason"] == "possible_duplicate" and t2.linked_transaction_id is None
    assert "same file" in t2.parsed_result["possible_duplicate_reason"] and t2.parsed_result["possible_duplicate_task"]
    async with maker() as s:
        item = await get_item(s, uid(user_auth), r2)
        assert item["outcome"] == "review" and "same file" in item["reason"] and "Possibly the same receipt" in item["reason"]
        cards = [i for i in await review.list_pending(s, uid(user_auth)) if i.task_id == r2]
        assert len(cards) == 1 and cards[0].reason == "possible_duplicate"
        assert cards[0].reason_text.startswith("Possible duplicate:") and "same file" in cards[0].reason_text


async def test_a_receipt_waiting_as_a_possible_match_is_still_recognised_by_its_file(client, maker, user_auth, card):
    same = b"\xff\xd8\xff\xe0" + b"waiting-slip"
    bank = await bank_sms(maker, user_auth)
    r1 = await receipt(maker, user_auth, content=same, text_=ocr_text(printed=None), provider=llm(time=None))
    assert (await task_of(maker, r1)).matched_transaction_id == bank  # a possible match: no transaction, no evidence yet
    assert await evidence_of(maker, "receipt") == []
    r2 = await receipt(maker, user_auth, content=same, text_=ocr_text(printed=None), provider=llm(time=None))
    t2 = await task_of(maker, r2)
    assert t2.parsed_result["possible_duplicate_of"] == str(bank) and t2.matched_transaction_id is None
    assert "same file" in t2.parsed_result["possible_duplicate_reason"]


async def test_a_receipt_booked_in_review_leaves_evidence_for_later_copies(client, maker, user_auth, card):
    from app.models import User
    from app.review import schemas
    same = b"\xff\xd8\xff\xe0" + b"booked-in-review"
    r1 = await receipt(maker, user_auth, content=same, text_=ocr_text(card=None))
    async with maker() as s:
        user = (await s.execute(select(User).where(User.id == uid(user_auth)))).scalar_one()
        await review.create_from_task(s, user, r1, schemas.CreateFromTask(account_id=uuid.UUID(card["id"])))
    (ev,) = await evidence_of(maker, "receipt")
    assert ev.link == "primary" and ev.file_sha256 and ev.time_precision == "minute" and ev.amount == D("250.00")
    r2 = await receipt(maker, user_auth, content=same, text_=ocr_text(card=None))
    assert (await task_of(maker, r2)).parsed_result["possible_duplicate_of"]


async def test_a_flagged_receipt_is_at_most_a_possible_match_for_a_later_bank_message(client, maker, user_auth, card):
    await receipt(maker, user_auth)
    r2 = await receipt(maker, user_auth)  # a twin: flagged, with its own pending transaction
    assert (await task_of(maker, r2)).parsed_result["possible_duplicate_of"]
    await bank_sms(maker, user_auth, time="20:52:00")
    t2 = await task_of(maker, r2)
    assert t2.parsed_result.get("merge", {}).get("merged") is not True  # and the first receipt ties with it


async def test_review_actions_on_receipts_take_the_duplicate_lock_first(client, maker, user_auth, card, monkeypatch):
    await bank_sms(maker, user_auth)
    rid = await receipt(maker, user_auth)
    assert (await task_of(maker, rid)).parsed_result["merge"]["merged"] is True
    calls = []
    real = dup.lock_user

    async def spy(*a, **k):
        calls.append("lock")
        return await real(*a, **k)

    monkeypatch.setattr(dup, "lock_user", spy)
    async with maker() as s:
        await review.unmerge_task(s, uid(user_auth), rid)
    assert calls == ["lock"]


async def test_merging_a_possible_match_takes_the_duplicate_lock_first(client, maker, user_auth, card, monkeypatch):
    await bank_sms(maker, user_auth)
    rid = await receipt(maker, user_auth, text_=ocr_text(printed=None), provider=llm(time=None))  # possible match
    calls = []
    real = dup.lock_user

    async def spy(*a, **k):
        calls.append("lock")
        return await real(*a, **k)

    monkeypatch.setattr(dup, "lock_user", spy)
    async with maker() as s:
        await review.merge_task(s, uid(user_auth), rid)
    assert calls[:1] == ["lock"]
    assert [e.link for e in await evidence_of(maker, "receipt")] == ["duplicate"]


async def test_the_review_card_masks_the_reference_like_processing(client, maker, user_auth, card):
    await receipt(maker, user_auth, text_=ocr_text(extra="RRN 123456789012"))
    await receipt(maker, user_auth, text_=ocr_text(extra="RRN 123456789012"))
    async with maker() as s:
        cards = [i for i in await review.list_pending(s, uid(user_auth)) if i.kind == "possible_duplicate"]
    assert cards and cards[0].duplicate.this.reference == "1234...012"


async def test_different_on_a_receipt_compares_it_with_its_bank_message_as_a_possible_match(client, maker, user_auth, card):
    bank = await bank_sms(maker, user_auth, time="23:55:00")
    await receipt(maker, user_auth)  # 20:47: more than 3 h before the bank message: vetoed, not matched
    r2 = await receipt(maker, user_auth, text_=ocr_text(printed="11:50 PM"), provider=llm(time="23:50"))
    t2 = await task_of(maker, r2)
    assert t2.parsed_result["possible_duplicate_of"] and t2.matched_transaction_id is None
    async with maker() as s:
        await review_dup.different(s, uid(user_auth), t2.linked_transaction_id)
    t2 = await task_of(maker, r2)
    assert t2.matched_transaction_id == bank
    merge = t2.parsed_result["merge"]
    assert merge["merged"] is False and merge["reverse"] is True  # possible only, never merged by Different
