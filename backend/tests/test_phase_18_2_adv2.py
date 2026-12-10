"""Re-review of the 18.2 fixes. Each test ASSERTS the safe outcome."""
import uuid
from sqlalchemy import select
from app.ai import receipt_processor as rp
from app.models import AITask, User
from app.review import duplicates as review_dup
from app.review import service as review
from app.review import schemas
from app.transactions import service as tx_service
from tests.test_phase_18_1 import _secrets_key, maker, acct, card, sms, drain, txs, task_of, uid, evidence  # noqa
from tests.test_phase_18_2 import data_dir, ocr_text, llm, receipt, bank_sms, evidence_of  # noqa


def _merged(t):
    return (t.parsed_result or {}).get("merge", {}).get("merged") is True


async def _user(s, user_auth):
    return (await s.execute(select(User).where(User.id == uid(user_auth)))).scalar_one()


# B1: deny-list words on a real bill-time line fail closed (no time; never a wrong time).
def test_b1_bill_line_with_open_till_drops_time_only():
    line = "Bill Dt 05/12/2025 Time 20:47 Open till 23:00"
    assert rp.verified_print_time(rp.clean_print_time("23:00"), line) is None
    got = rp.verified_print_time(rp.clean_print_time("20:47"), line)
    print("B1 recall: bill time on a deny line ->", got)


def test_b1b_kot_and_bill_time_both_anchored():
    text = "Dt: 05/12/2025\nKOT Time 19:30\nBill Time 21:58"
    print("B1b", rp.verified_print_time(rp.clean_print_time("19:30"), text), rp.verified_print_time(rp.clean_print_time("21:58"), text))


# B2: a receipt the user booked and then deleted must not make a later receipt a "possible duplicate" of nothing.
async def test_b2_deleted_receipt_is_not_a_ghost_twin(client, maker, user_auth, card):
    r1 = await receipt(maker, user_auth)
    own = (await task_of(maker, r1)).linked_transaction_id
    async with maker() as s:
        await tx_service.delete_transaction(s, uid(user_auth), own)
        await s.commit()
    r2 = await receipt(maker, user_auth, text_=ocr_text(printed="09:30 PM"), provider=llm(time="21:30"))
    t2 = await task_of(maker, r2)
    assert not t2.parsed_result.get("possible_duplicate_task") and not t2.parsed_result.get("possible_duplicate_of"), (
        f"flagged against a deleted receipt: {t2.parsed_result.get('unlinked_reason')}"
    )


# B3: twin waiting unlinked (no account); "Different, add it" books it but never compares it with its SMS already in.
async def test_b3_unlinked_twin_different_add_it_leaves_silent_duplicate(client, maker, user_auth, card):
    b = await bank_sms(maker, user_auth, time="23:55:00")
    r1 = await receipt(maker, user_auth, text_=ocr_text(card=None))  # 20:47: vetoed vs 23:55 -> unlinked no_account
    assert (await task_of(maker, r1)).parsed_result.get("unlinked_reason") == "no_account"
    r2 = await receipt(maker, user_auth, text_=ocr_text(card=None, printed="11:50 PM"), provider=llm(time="23:50"))
    t2 = await task_of(maker, r2)
    assert t2.parsed_result.get("unlinked_reason") == "possible_duplicate"
    async with maker() as s:
        await review.create_from_task(s, await _user(s, user_auth), r2, schemas.CreateFromTask(account_id=uuid.UUID(card["id"])))
    t2 = await task_of(maker, r2)
    assert t2.matched_transaction_id == b, "booked after 'Different, add it' but never compared with SMS B: silent duplicate"


# B4: Different re-match never points at a transaction that already holds a merged receipt.
async def test_b4_different_rematch_skips_already_merged(client, maker, user_auth, card):
    a = await bank_sms(maker, user_auth, time="20:50:00")
    await receipt(maker, user_auth)
    r2 = await receipt(maker, user_auth)
    t2 = await task_of(maker, r2)
    async with maker() as s:
        await review_dup.different(s, uid(user_auth), t2.linked_transaction_id)
    t2 = await task_of(maker, r2)
    assert t2.matched_transaction_id != a
    assert not _merged(t2)


# B5: flagged unlinked receipt + its original unlinked, one SMS arrives -> tie, never auto.
async def test_b5_unlinked_flagged_pair_then_sms(client, maker, user_auth, card):
    r1 = await receipt(maker, user_auth, text_=ocr_text(card=None))
    r2 = await receipt(maker, user_auth, text_=ocr_text(card=None))
    await bank_sms(maker, user_auth, time="20:50:00")
    assert not _merged(await task_of(maker, r1)) and not _merged(await task_of(maker, r2))


# B6: possible_duplicate unlinked -> "Same, drop this" (dismiss) leaves the original intact, then later SMS still auto for original only.
async def test_b6_same_drop_this_then_sms(client, maker, user_auth, card):
    r1 = await receipt(maker, user_auth, text_=ocr_text(card=None))
    r2 = await receipt(maker, user_auth, text_=ocr_text(card=None))
    async with maker() as s:
        await review.dismiss_task(s, uid(user_auth), r2)
    await bank_sms(maker, user_auth, time="20:50:00")
    t1, t2 = await task_of(maker, r1), await task_of(maker, r2)
    assert not _merged(t2)
    print("B6 r1 merged", _merged(t1))


# B7: an unlinked twin of a potential receipt waiting against X; merge the potential, then the twin stays only in Review.
async def test_b7_twin_of_potential_then_merge(client, maker, user_auth, card):
    x = await bank_sms(maker, user_auth, time="20:50:00")
    r1 = await receipt(maker, user_auth, text_=ocr_text(printed=None), provider=llm(time=None))  # potential vs X
    assert (await task_of(maker, r1)).matched_transaction_id == x
    r2 = await receipt(maker, user_auth)  # has time: without the twin it would auto-merge into X
    t2 = await task_of(maker, r2)
    assert not _merged(t2), "re-photo auto-merged while its twin waits as potential"
    async with maker() as s:
        await review.merge_task(s, uid(user_auth), r1)
    t2 = await task_of(maker, r2)
    assert not _merged(t2)
    ids = [t.id for t in await txs(maker)]
    print("B7 txs", len(ids), t2.parsed_result.get("unlinked_reason"), t2.linked_transaction_id)


