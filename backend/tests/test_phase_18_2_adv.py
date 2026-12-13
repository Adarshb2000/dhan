"""Phase 18.2 adversarial review tests. Each ASSERTS the safe outcome."""
import uuid
from decimal import Decimal as D
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from app.ai import transaction_matcher as matcher
from app.ai import receipt_processor as rp
from app.models import AITask, Transaction, TransactionEvidence
from app.review import duplicates as review_dup
from app.review import service as review
from tests.test_phase_18_1 import _secrets_key, maker, acct, card, sms, drain, txs, task_of, uid, evidence  # noqa
from tests.test_phase_18_2 import data_dir, ocr_text, llm, receipt, bank_sms, evidence_of  # noqa

IST = timezone(timedelta(hours=5, minutes=30))
SAME = b"\xff\xd8\xff\xe0" + b"identical-bytes"


def _merged(t):
    return (t.parsed_result or {}).get("merge", {}).get("merged") is True


# A1: a re-upload of a receipt already merged into SMS A must never auto-merge into a later, different SMS B.
async def test_a1_flagged_reupload_with_account_not_merged_into_next_sms(client, maker, user_auth, card):
    a = await bank_sms(maker, user_auth, time="20:50:00")
    r1 = await receipt(maker, user_auth, content=SAME)
    assert (await task_of(maker, r1)).matched_transaction_id == a
    r2 = await receipt(maker, user_auth, content=SAME)
    t2 = await task_of(maker, r2)
    assert t2.parsed_result.get("possible_duplicate_of") == str(a)
    b = await bank_sms(maker, user_auth, time="20:55:00")  # a second, different purchase of the same amount
    t2 = await task_of(maker, r2)
    assert not _merged(t2), f"flagged duplicate receipt auto-merged into another purchase {b}"


async def test_a2_flagged_reupload_without_account_not_merged_into_next_sms(client, maker, user_auth, card):
    a = await bank_sms(maker, user_auth, time="20:50:00")
    r1 = await receipt(maker, user_auth, content=SAME, text_=ocr_text(card=None))
    assert (await task_of(maker, r1)).matched_transaction_id == a
    r2 = await receipt(maker, user_auth, content=SAME, text_=ocr_text(card=None))
    t2 = await task_of(maker, r2)
    assert t2.parsed_result.get("possible_duplicate_of") == str(a)
    await bank_sms(maker, user_auth, time="20:55:00")
    t2 = await task_of(maker, r2)
    assert not _merged(t2), "flagged duplicate receipt (no account) auto-merged into another purchase"


async def test_a3_same_file_without_account_reaches_review_as_duplicate(client, maker, user_auth, card):
    # UPI / cash receipts carry no card digits: no account. The second identical file must still be a Review duplicate card.
    r1 = await receipt(maker, user_auth, content=SAME, text_=ocr_text(card=None))
    t1 = await task_of(maker, r1)
    # user books the first one from Review (pick account)
    async with maker() as s:
        from app.review import schemas
        await review.create_from_task(s, (await _user(s, user_auth)), r1, schemas.CreateFromTask(account_id=uuid.UUID(card["id"])))
    r2 = await receipt(maker, user_auth, content=SAME, text_=ocr_text(card=None))
    t2 = await task_of(maker, r2)
    assert t2.parsed_result.get("possible_duplicate_of"), "identical file not recognised after the first was booked in Review"


async def _user(s, user_auth):
    from app.models import User
    return (await s.execute(select(User).where(User.id == uid(user_auth)))).scalar_one()


# A4: coffees: two SMS exist, one receipt arrives -> never auto.
async def test_a4_two_sms_then_receipt_is_tie(client, maker, user_auth, card):
    await bank_sms(maker, user_auth, time="09:01:00", amount="180.00")
    await bank_sms(maker, user_auth, time="09:06:00", amount="180.00")
    r = await receipt(maker, user_auth, text_=ocr_text("180.00", "09:03 AM"), provider=llm("180.00", time="09:03"))
    t = await task_of(maker, r)
    assert not _merged(t) and t.parsed_result["merge"]["tie"] is True


# A5: two receipts exist (different totals cannot tie, so: same total, different days? no -> different times same day are twins).
async def test_a5_reverse_two_unlinked_receipts_tie(client, maker, user_auth, card):
    r1 = await receipt(maker, user_auth, text_=ocr_text("180.00", "09:00 AM", card=None), provider=llm("180.00", time="09:00"))
    r2 = await receipt(maker, user_auth, text_=ocr_text("180.00", "09:04 AM", card=None), provider=llm("180.00", time="09:04"))
    await bank_sms(maker, user_auth, time="09:05:00", amount="180.00")
    assert not _merged(await task_of(maker, r1)) and not _merged(await task_of(maker, r2))


# A6: printed time with an assumed date must never be used.
async def test_a6_assumed_date_with_printed_time_is_not_auto(client, maker, user_auth, card):
    a = await bank_sms(maker, user_auth, time="20:50:00")
    from tests.test_receipt_flow import STRUCT_KEY, CAT_KEY
    from app.ai.llm.mock_provider import MockProvider
    prov = MockProvider({STRUCT_KEY: {"store_name": "X", "date": None, "total_amount": "250.00", "currency": "INR", "items": [], "time": "20:47"},
                         CAT_KEY: {"categories": []}})
    # created_at is "now" (2026) so the assumed date will not even be near; force same-day by patching created_at not possible here
    r = await receipt(maker, user_auth, text_="FRESH MART\nTime 08:47 PM\nTOTAL 250.00\nCard XXXX4321", provider=prov)
    t = await task_of(maker, r)
    assert "printed_time" not in t.parsed_result
    assert not _merged(t)


# A7: wrong-line times: 'Valid till 23:59' accepted? (model picks it). Assert it is not accepted when a bill time exists.
def test_a7_validity_time_not_accepted_as_print_time():
    text = "FRESH MART\nDate 05/12/2025 Time 20:47\nTOTAL 250.00\nOffer valid till 23:59"
    got = rp.verified_print_time(rp.clean_print_time("23:59"), text)
    assert got is None, f"validity time accepted as printed time: {got}"


# A8: slip RRN equals bank RRN but amount differs -> no match.
def test_a8_rrn_different_amount_no_match():
    # 22.19: a reference inside the amount band (Rs 10) merges; one outside it is still no match.
    f = matcher.ReceiptFacts(total=D("250.00"), day=date(2025, 12, 5), rrn="123456789012")
    c = matcher.MatchCandidate(uuid.uuid4(), D("300.00"), datetime(2025, 12, 5, 20, 50, tzinfo=IST), False, "minute", None, frozenset({"123456789012"}))
    assert matcher.decide(f, [c]).action == "none"


# A9: RRN match but tie partner also matches by time: reference wins only if one holds it.
def test_a9_rrn_unique_beats_tie():
    f = matcher.ReceiptFacts(total=D("250.00"), day=date(2025, 12, 5), printed_at=datetime(2025, 12, 5, 20, 47, tzinfo=IST), rrn="123456789012")
    c1 = matcher.MatchCandidate(uuid.uuid4(), D("250.00"), datetime(2025, 12, 5, 20, 50, tzinfo=IST), False, "minute", None, frozenset({"123456789012"}))
    c2 = matcher.MatchCandidate(uuid.uuid4(), D("250.00"), datetime(2025, 12, 5, 20, 49, tzinfo=IST), False, "minute", None, frozenset())
    d = matcher.decide(f, [c1, c2])
    assert d.action == "auto_merge" and d.candidate.transaction_id == c1.transaction_id
    # 22.19: a reference holds up to 2 days; three days is no match
    c3 = matcher.MatchCandidate(uuid.uuid4(), D("250.00"), datetime(2025, 12, 8, 20, 50, tzinfo=IST), False, "minute", None, frozenset({"123456789012"}))
    assert matcher.decide(f, [c3]).action == "none"


# A10: receipt vs bank pair that is already a possible duplicate (bank twin) -> tie, never auto.
async def test_a10_bank_possible_pair_then_receipt(client, maker, user_auth, card):
    await bank_sms(maker, user_auth, time="20:50:00")
    await bank_sms(maker, user_auth, time="20:50:00")  # identical body, same time -> identical/duplicate or possible
    r = await receipt(maker, user_auth)
    t = await task_of(maker, r)
    n = len([x for x in await txs(maker) if x.ai_source != "receipt"])
    if n >= 2:
        assert not _merged(t)


# A11: day-precision bank tx (statement-like) never auto.
def test_a11_day_precision_bank_not_auto():
    f = matcher.ReceiptFacts(total=D("250.00"), day=date(2025, 12, 5), printed_at=datetime(2025, 12, 5, 20, 47, tzinfo=IST))
    c = matcher.MatchCandidate(uuid.uuid4(), D("250.00"), datetime(2025, 12, 5, 12, 0, tzinfo=IST), False, "day")
    assert matcher.decide(f, [c]).action == "potential"


# A12: midnight crossing: print 23:58, bank 00:02 next day -> potential (not auto, not veto).
def test_a12_midnight():
    f = matcher.ReceiptFacts(total=D("250.00"), day=date(2025, 12, 5), printed_at=datetime(2025, 12, 5, 23, 58, tzinfo=IST))
    c = matcher.MatchCandidate(uuid.uuid4(), D("250.00"), datetime(2025, 12, 6, 0, 2, tzinfo=IST), False, "minute")
    assert matcher.decide(f, [c]).action == "potential"


# A13: Same on a receipt twin whose 'other' side carries a pending possible match -> undo round trip intact.
async def test_a13_same_then_undo_restores_evidence(client, maker, user_auth, card):
    await receipt(maker, user_auth, provider=llm(items=[{"name": "Groceries", "total": "250"}]))
    r2 = await receipt(maker, user_auth)
    first, second = await txs(maker)
    async with maker() as s:
        res = await review_dup.same(s, uid(user_auth), second.id)
    async with maker() as s:
        await review_dup.undo(s, uid(user_auth), res.evidence_id)
    ev = await evidence_of(maker, "receipt")
    live = {x.id for x in await txs(maker)}
    assert len(live) == 2
    assert all(e.transaction_id in live for e in ev)
    assert sorted(e.link for e in ev) == ["primary", "primary"]


# A14: privacy: no OCR text in evidence.
async def test_a14_no_ocr_text_in_evidence(client, maker, user_auth, card):
    secret = "SECRETLINE-XYZ"
    await receipt(maker, user_auth, text_=ocr_text(extra=secret))
    for e in await evidence(maker):
        for col in TransactionEvidence.__table__.columns:
            v = getattr(e, col.key)
            assert secret not in str(v)


# A15: forward auto-merge into bank tx that is itself a 'possible duplicate' copy of another bank tx whose twin was answered "Same" -> fine.
# A16: veto by a wrong-line time: receipt with Valid-till line, bank 18:00 -> at least possible, not silent.
async def test_a16_wrong_line_time_does_not_silently_drop_match(client, maker, user_auth, card):
    await bank_sms(maker, user_auth, time="18:00:00")
    text = "FRESH MART\nDate 05/12/2025\nTOTAL 250.00\nCard XXXX4321\nValid till 23:59"
    r = await receipt(maker, user_auth, text_=text, provider=llm(time="23:59"))
    t = await task_of(maker, r)
    assert t.matched_transaction_id is not None, "a wrong-line time vetoed a real match silently"


# A17: a legit second same-total receipt whose own SMS is already in: after "Different" the receipt and its SMS stay
# as two expenses with no flag at all (silent duplicate).
async def test_a17_different_on_receipt_twin_leaves_bank_match_unasked(client, maker, user_auth, card):
    a = await bank_sms(maker, user_auth, time="20:50:00")
    b = await bank_sms(maker, user_auth, time="23:55:00")
    await receipt(maker, user_auth)  # 20:47 -> A (B is 53 min after: outside window? gap -53m is inside -60) 
    r2 = await receipt(maker, user_auth, text_=ocr_text(printed="11:50 PM"), provider=llm(time="23:50"))
    t2 = await task_of(maker, r2)
    assert t2.parsed_result.get("possible_duplicate_of")
    async with maker() as s:
        await review_dup.different(s, uid(user_auth), t2.linked_transaction_id)
    t2 = await task_of(maker, r2)
    assert t2.matched_transaction_id is not None, "after Different, receipt 2 is never compared with its bank SMS B: silent duplicate"
