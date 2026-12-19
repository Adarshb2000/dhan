"""Receipt task end-to-end through run_once: mock OCR + mock LLM, real DB."""

import base64
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.accounts.service import get_account_balance
from app.ai import receipt_processor, service as ai_service, transaction_matcher as matcher
from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.worker_main import run_once
from app.categories.service import aggregate_net_by_category
from app.config import settings
from app.models import AITask, Receipt, Split, Transaction, TransactionComponent
from tests.pdf_fixtures import encrypt, text_pdf

STRUCT_KEY = "Extract the receipt as JSON"
CAT_KEY = "Categorize each receipt item"
DEC = date(2025, 12, 10)
IST = timezone(timedelta(hours=5, minutes=30))
PRINTED = "20:40"  # the receipts here print a time shortly before the bank time 20:52 (Phase 18.2 time gate)
PRINTED_TEXT = "Fresh Mart\nTotal 250.00\nTime " + PRINTED


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


_MAKER = {}


@pytest.fixture
def maker(test_engine):
    _MAKER["maker"] = async_sessionmaker(test_engine, expire_on_commit=False)
    return _MAKER["maker"]


@pytest_asyncio.fixture
async def acct(client, user_auth):
    resp = await client.post(
        "/accounts",
        json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1000.00"},
        headers=user_auth["headers"],
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def uid(user_auth) -> uuid.UUID:
    return uuid.UUID(user_auth["user"]["id"])


async def leaf_id(client, user_auth, path):
    cats = (await client.get("/categories", headers=user_auth["headers"])).json()
    return next(c["id"] for c in cats if c["path"] == path)


async def make_tx(client, user_auth, acct, amount="250.00", day=DEC, category="expenses/essentials/groceries", status=None, desc="Bank debit", at_time=True):
    cat = await leaf_id(client, user_auth, category)
    resp = await client.post(
        "/transactions",
        json={
            "date": datetime(day.year, day.month, day.day, 20, 52, tzinfo=IST).isoformat(),
            "description": desc,
            "total_amount": amount,
            "type": "expense",
            "source_account_id": acct["id"],
            "components": [{"category_id": cat, "amount": amount, "description": "orig"}],
        },
        headers=user_auth["headers"],
    )
    assert resp.status_code == 201, resp.text
    if at_time:  # the API books a bare date; a bank message carries its time (minute precision)
        async with _MAKER["maker"]() as s:
            await s.execute(text("UPDATE transactions SET time_precision='minute' WHERE id=:i"), {"i": resp.json()["id"]})
            await s.commit()
    return resp.json()["id"]


async def set_status(maker, tx_id, status):
    async with maker() as s:
        await s.execute(text("UPDATE transactions SET status=:s WHERE id=:i"), {"s": status, "i": tx_id})
        await s.commit()


def llm_for(total="250.00", day="2025-12-10", items=None, paths=None, currency="INR", store="Fresh Mart", time=PRINTED):
    items = items if items is not None else [{"name": "Milk", "total": "100"}, {"name": "Bread", "total": "120"}]
    paths = paths if paths is not None else ["expenses/essentials/groceries"] * len(items)
    return MockProvider(
        {
            STRUCT_KEY: {"store_name": store, "date": day, "total_amount": total, "currency": currency, "items": items, "tax": "30", "time": time},
            CAT_KEY: {"categories": paths},
        }
    )


async def add_receipt(maker, user_id, data_dir, filename="r.jpg", content=b"\xff\xd8\xff\xe0" + b"0" * 20, ftype="image"):
    path = Path(data_dir) / "receipts" / str(user_id) / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    task, receipt = ai_service.new_receipt_rows(user_id, str(path), ftype, "orig-name.jpg")
    async with maker() as s:
        s.add(task)
        await s.flush()
        s.add(receipt)
        await s.commit()
    return task.id


async def task_of(maker, task_id) -> AITask:
    async with maker() as s:
        return (await s.execute(select(AITask).where(AITask.id == task_id))).scalar_one()


async def comps(maker, tx_id):
    async with maker() as s:
        rows = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == tx_id))).scalars().all()
    return sorted((str(c.category_id), D(c.amount), c.description) for c in rows)


async def tx_of(maker, tx_id) -> Transaction:
    async with maker() as s:
        return (await s.execute(select(Transaction).where(Transaction.id == tx_id))).scalar_one()


async def count_tx(maker):
    async with maker() as s:
        return (await s.execute(select(func.count()).select_from(Transaction))).scalar_one()


def printing_its_date(ocr: MockOCRProvider, day) -> MockOCRProvider:
    """A real bill prints the date the model reads off it; one it does not print is dropped (Phase 22.26)."""
    if day and ocr.default.strip():
        ocr.default += f"\nDate: {day}"
    return ocr


async def process(maker, user_auth, data_dir, llm, ocr=None, **kw):
    task_id = await add_receipt(maker, uid(user_auth), data_dir, **kw)
    read = llm.responses.get(STRUCT_KEY)
    ocr = printing_its_date(ocr or MockOCRProvider(PRINTED_TEXT), read.get("date") if isinstance(read, dict) else None)
    assert await run_once(maker, "w1", llm, ocr) is True  # OCR stage: reads the receipt, requeues for the text model
    await run_once(maker, "w1", llm, ocr)  # text stage (a task that ended in the OCR stage leaves nothing to claim)
    return task_id


# ------------------------------------------------------------------ auto-merge


async def test_auto_merge_replaces_components_and_keeps_total(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    groceries = await leaf_id(client, user_auth, "expenses/essentials/groceries")
    other = await leaf_id(client, user_auth, "expenses/miscellaneous/other")
    async with maker() as s:
        bal_before = await get_account_balance(s, uuid.UUID(acct["id"]))
    tid = await process(maker, user_auth, data_dir, llm_for())
    t = await task_of(maker, tid)
    assert t.status == "completed", t.error_message
    assert t.matched_transaction_id == uuid.UUID(tx) and t.linked_transaction_id is None
    assert D(t.confidence) == D("0.99")
    merge = t.parsed_result["merge"]
    assert merge["merged"] is True and merge["auto"] is True and merge["previous_status"] == "confirmed"
    assert merge["previous_components"] == [{"category_id": groceries, "amount": "250.00", "description": "orig"}]
    assert len(merge["added_component_ids"]) == 3
    assert await comps(maker, tx) == sorted(
        [(groceries, D("100.00"), "Milk"), (groceries, D("120.00"), "Bread"), (other, D("30.00"), "Tax/fees/rounding")]
    )
    row = await tx_of(maker, tx)
    assert D(row.total_amount) == D("250.00") and row.status == "confirmed"
    async with maker() as s:
        assert await get_account_balance(s, uuid.UUID(acct["id"])) == bal_before
    assert await count_tx(maker) == 1


async def test_auto_merge_confirms_pending_target(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    await set_status(maker, tx, "pending_review")
    tid = await process(maker, user_auth, data_dir, llm_for())
    assert (await tx_of(maker, tx)).status == "confirmed"
    assert (await task_of(maker, tid)).parsed_result["merge"]["previous_status"] == "pending_review"


async def test_over_sum_scales_down_to_exact_total(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    items = [{"name": "A", "total": "100"}, {"name": "B", "total": "100"}, {"name": "C", "total": "100.01"}]
    await process(maker, user_auth, data_dir, llm_for(items=items))
    got = await comps(maker, tx)
    assert len(got) == 3 and sum(a for _, a, _ in got) == D("250.00")


async def test_category_aggregation_follows_merge_and_unmerge(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    groceries = uuid.UUID(await leaf_id(client, user_auth, "expenses/essentials/groceries"))
    dining = uuid.UUID(await leaf_id(client, user_auth, "expenses/food-and-dining/dining-out"))
    async with maker() as s:
        base = await aggregate_net_by_category(s, uid(user_auth))
    assert base == {groceries: D("250.00")}
    items = [{"name": "Milk", "total": "100"}, {"name": "Lunch", "total": "150"}]
    tid = await process(
        maker, user_auth, data_dir,
        llm_for(items=items, paths=["expenses/essentials/groceries", "expenses/food-and-dining/dining-out"]),
    )
    async with maker() as s:
        merged = await aggregate_net_by_category(s, uid(user_auth))
    assert merged == {groceries: D("100.00"), dining: D("150.00")}
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        await matcher.unmerge_receipt(s, task)
        await s.commit()
    async with maker() as s:
        assert await aggregate_net_by_category(s, uid(user_auth)) == base


async def test_unmerge_restores_exact_components_and_status(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    await set_status(maker, tx, "pending_review")
    before_comps, before = await comps(maker, tx), await tx_of(maker, tx)
    async with maker() as s:
        bal_before = await get_account_balance(s, uuid.UUID(acct["id"]))
    tid = await process(maker, user_auth, data_dir, llm_for())
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        await matcher.unmerge_receipt(s, task)
        await s.commit()
    assert await comps(maker, tx) == before_comps
    after = await tx_of(maker, tx)
    assert after.status == "pending_review" and D(after.total_amount) == D(before.total_amount)
    async with maker() as s:
        assert await get_account_balance(s, uuid.UUID(acct["id"])) == bal_before
    t = await task_of(maker, tid)
    assert t.parsed_result["merge"]["merged"] is False
    # not merged any more: unmerge again is refused, and the tx is a candidate again
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        with pytest.raises(matcher.MergeConflict):
            await matcher.unmerge_receipt(s, task)
        cands = await matcher.find_candidates(s, uid(user_auth), D("250"), DEC)
        assert [c.transaction_id for c in cands] == [uuid.UUID(tx)]


async def test_unmerge_refuses_when_components_changed_or_splits_added(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    tid = await process(maker, user_auth, data_dir, llm_for())
    async with maker() as s:
        comp = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == uuid.UUID(tx)))).scalars().first()
        s.add(Split(transaction_id=uuid.UUID(tx), component_id=comp.id, person_name="Bob", amount=D("10"), type="owed_to_me"))
        await s.commit()
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        with pytest.raises(matcher.MergeConflict):
            await matcher.unmerge_receipt(s, task)


# ------------------------------------------------------------------ potential / none


async def test_one_day_off_is_potential_match_only(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct, day=date(2025, 12, 9))  # bank 12-09 20:52
    before = await comps(maker, tx)
    # printed 12-10 00:10: another Indian day, 3 h 18 min after the payment: inside the veto, outside the auto window
    tid = await process(maker, user_auth, data_dir, llm_for(time="00:10"), ocr=MockOCRProvider("Fresh Mart\nTotal 250.00\nTime 00:10"))
    t = await task_of(maker, tid)
    assert t.status == "completed" and t.matched_transaction_id == uuid.UUID(tx) and t.linked_transaction_id is None
    assert t.parsed_result["merge"]["merged"] is False and t.parsed_result["merge"]["why_code"] == "time_outside_window"
    assert await comps(maker, tx) == before and await count_tx(maker) == 1


async def test_tie_is_never_auto_merged(client, user_auth, acct, maker, data_dir):
    a = await make_tx(client, user_auth, acct)
    b = await make_tx(client, user_auth, acct)
    ca, cb = await comps(maker, a), await comps(maker, b)
    tid = await process(maker, user_auth, data_dir, llm_for())
    t = await task_of(maker, tid)
    assert t.matched_transaction_id in (uuid.UUID(a), uuid.UUID(b))
    assert t.parsed_result["merge"]["merged"] is False and t.parsed_result["merge"]["tie"] is True
    assert set(t.parsed_result["merge"]["candidate_ids"]) == {a, b}
    assert await comps(maker, a) == ca and await comps(maker, b) == cb


async def test_split_bearing_target_is_never_merged(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    before = await comps(maker, tx)
    async with maker() as s:
        comp = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == uuid.UUID(tx)))).scalars().first()
        s.add(Split(transaction_id=uuid.UUID(tx), component_id=comp.id, person_name="Bob", amount=D("50"), type="owed_to_me"))
        await s.commit()
    tid = await process(maker, user_auth, data_dir, llm_for())
    t = await task_of(maker, tid)
    assert t.matched_transaction_id == uuid.UUID(tx)
    assert t.parsed_result["merge"]["merged"] is False and t.parsed_result["merge"]["has_splits"] is True
    assert await comps(maker, tx) == before
    async with maker() as s:
        with pytest.raises(matcher.MergeConflict):
            target = (await s.execute(select(Transaction).where(Transaction.id == uuid.UUID(tx)))).scalar_one()
            task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
            fb = uuid.UUID(await leaf_id(client, user_auth, "expenses/miscellaneous/other"))
            await matcher.merge_receipt_into(s, task, target, fallback_category_id=fb)


async def test_already_merged_and_other_users_are_never_candidates(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    other = (
        await client.post("/auth/register", json={"email": "o2@example.com", "password": "password123", "name": "O", "default_currency": "INR"})
    ).json()
    oh = {"Authorization": f"Bearer {other['access_token']}"}
    oacct = (await client.post("/accounts", json={"name": "X", "type": "bank", "last_four_digits": "9999"}, headers=oh)).json()
    ocat = next(c["id"] for c in (await client.get("/categories", headers=oh)).json() if c["path"] == "expenses/essentials/groceries")
    await client.post(
        "/transactions",
        json={"date": "2025-12-10T00:00:00+00:00", "description": "x", "total_amount": "250.00", "type": "expense",
              "source_account_id": oacct["id"], "components": [{"category_id": ocat, "amount": "250.00"}]},
        headers=oh,
    )
    t1 = await process(maker, user_auth, data_dir, llm_for())
    assert (await task_of(maker, t1)).matched_transaction_id == uuid.UUID(tx)
    # second receipt of the same purchase: tx is merged already, other user's tx is invisible
    t2 = await process(maker, user_auth, data_dir, llm_for(), filename="r2.jpg")
    second = await task_of(maker, t2)
    assert second.status == "completed" and second.matched_transaction_id is None
    # it is the same total and day as the receipt already merged: a possible duplicate, whose reason wins over "no account"
    assert second.parsed_result["unlinked_reason"] == "possible_duplicate"
    assert second.parsed_result["possible_duplicate_of"] == tx
    async with maker() as s:
        assert await matcher.find_candidates(s, uid(user_auth), D("250"), DEC) == []


async def test_no_match_creates_pending_txn_on_card_account(client, user_auth, acct, maker, data_dir):
    ocr = MockOCRProvider("Fresh Mart\nPaid by card XXXX1234\nTotal 250.00")
    tid = await process(maker, user_auth, data_dir, llm_for(), ocr)
    t = await task_of(maker, tid)
    assert t.status == "completed" and t.matched_transaction_id is None and t.linked_transaction_id
    tx = await tx_of(maker, t.linked_transaction_id)
    assert tx.status == "pending_review" and tx.ai_source == "receipt" and tx.ai_task_id == tid
    assert tx.type == "expense" and tx.source_account_id == uuid.UUID(acct["id"])
    assert D(tx.total_amount) == D("250.00") and tx.description == "Fresh Mart"
    got = await comps(maker, tx.id)
    assert sum(a for _, a, _ in got) == D("250.00") and len(got) == 3
    # pending_review does not touch the balance
    async with maker() as s:
        assert await get_account_balance(s, uuid.UUID(acct["id"])) == D("1000.00")
    async with maker() as s:
        receipt = (await s.execute(select(Receipt).where(Receipt.ai_task_id == tid))).scalar_one()
    assert receipt.ocr_text.startswith("Fresh Mart") and receipt.is_password_protected is False


async def test_no_card_number_means_no_account_and_no_transaction(client, user_auth, acct, maker, data_dir):
    tid = await process(maker, user_auth, data_dir, llm_for())
    t = await task_of(maker, tid)
    assert t.status == "completed" and t.parsed_result["unlinked_reason"] == "no_account"
    assert t.linked_transaction_id is None and await count_tx(maker) == 0


async def test_currency_mismatch_is_unlinked(client, user_auth, acct, maker, data_dir):
    ocr = MockOCRProvider("card XXXX1234 total")
    tid = await process(maker, user_auth, data_dir, llm_for(currency="USD"), ocr)
    t = await task_of(maker, tid)
    assert t.status == "completed" and t.parsed_result["unlinked_reason"] == "currency_mismatch"
    assert await count_tx(maker) == 0


# ------------------------------------------------------------------ untrusted model output


async def test_unknown_category_path_falls_back_to_other(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    other = await leaf_id(client, user_auth, "expenses/miscellaneous/other")
    items = [{"name": "A", "total": "100"}, {"name": "B", "total": "150"}]
    await process(maker, user_auth, data_dir, llm_for(items=items, paths=["expenses/essentials", "made/up/path"]))
    assert await comps(maker, tx) == sorted([(other, D("100.00"), "A"), (other, D("150.00"), "B")])


async def test_garbage_categorizer_output_never_crashes(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    llm = llm_for()
    llm.responses[CAT_KEY] = "not json at all"
    tid = await process(maker, user_auth, data_dir, llm)
    assert (await task_of(maker, tid)).status == "completed"
    other = await leaf_id(client, user_auth, "expenses/miscellaneous/other")
    assert all(c == other for c, _, _ in await comps(maker, tx))


@pytest.mark.parametrize("bad", ["garbage", ["x"], {"total_amount": "abc", "items": "nope"}, {"total_amount": -5, "items": [None, 3, {"total": "NaN"}]}])
async def test_garbage_structure_output_completes_as_missing_amount(client, user_auth, acct, maker, data_dir, bad):
    llm = MockProvider({STRUCT_KEY: bad})
    tid = await process(maker, user_auth, data_dir, llm)
    t = await task_of(maker, tid)
    assert t.status == "completed" and t.parsed_result["unlinked_reason"] == "missing_amount"


async def test_items_without_total_use_their_sum_and_no_items_use_total(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct, amount="100.00")
    llm = llm_for(total=None, items=[{"name": "A", "quantity": 2, "unit_price": "25.00"}, {"name": "B", "total": "50"}])
    llm.responses[STRUCT_KEY]["tax"] = None
    tid = await process(maker, user_auth, data_dir, llm)
    assert (await task_of(maker, tid)).matched_transaction_id == uuid.UUID(tx)
    assert sum(a for _, a, _ in await comps(maker, tx)) == D("100.00")


async def test_llm_provider_failure_fails_task_and_rolls_back(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    before = await comps(maker, tx)
    tid = await process(maker, user_auth, data_dir, MockProvider({STRUCT_KEY: RuntimeError("model offline")}))
    t = await task_of(maker, tid)
    # The text stage holds the receipt's text: the error column keeps the class name only.
    assert t.status == "failed" and t.error_message == "RuntimeError"
    assert await comps(maker, tx) == before


async def test_ocr_crash_fails_task(client, user_auth, acct, maker, data_dir):
    tid = await process(maker, user_auth, data_dir, llm_for(), MockOCRProvider(default="x", responses={"r.jpg": RuntimeError("ocr died")}))
    t = await task_of(maker, tid)
    assert t.status == "failed" and "ocr died" in t.error_message


async def test_missing_file_fails_task(client, user_auth, acct, maker, data_dir):
    task_id = await add_receipt(maker, uid(user_auth), data_dir, filename="gone.pdf", content=b"%PDF-1.4", ftype="pdf")
    (data_dir / "receipts" / str(uid(user_auth)) / "gone.pdf").unlink()
    await run_once(maker, "w1", llm_for(), MockOCRProvider())
    assert (await task_of(maker, task_id)).status == "failed"


async def test_empty_ocr_text_is_no_text(client, user_auth, acct, maker, data_dir):
    tid = await process(maker, user_auth, data_dir, llm_for(), MockOCRProvider(default="   "))
    t = await task_of(maker, tid)
    assert t.status == "completed" and t.parsed_result["unlinked_reason"] == "no_text"


# ------------------------------------------------------------------ PDFs and HEIC


async def test_pdf_locked_is_completed_with_reason(client, user_auth, acct, maker, data_dir):
    pdf = encrypt(text_pdf("Total 250.00"), "unguessable-pw")
    tid = await process(maker, user_auth, data_dir, llm_for(), filename="r.pdf", content=pdf, ftype="pdf")
    t = await task_of(maker, tid)
    assert t.status == "completed" and t.parsed_result["unlinked_reason"] == "pdf_locked"
    assert t.linked_transaction_id is None and await count_tx(maker) == 0
    async with maker() as s:
        receipt = (await s.execute(select(Receipt).where(Receipt.ai_task_id == tid))).scalar_one()
    assert receipt.is_password_protected is True and receipt.password_used is None


async def test_pdf_unlocked_with_dob_pattern_recorded(client, user_auth, acct, maker, data_dir):
    async with maker() as s:
        await s.execute(text("UPDATE users SET name='Ramesh Kumar', date_of_birth='1990-03-07' WHERE id=:i"), {"i": uid(user_auth)})
        await s.commit()
    tx = await make_tx(client, user_auth, acct)
    pdf = encrypt(text_pdf("Fresh Mart Total 250.00 Date: 10-12-2025"), "07031990")
    ocr = MockOCRProvider()
    tid = await process(maker, user_auth, data_dir, llm_for(), ocr, filename="r.pdf", content=pdf, ftype="pdf")
    t = await task_of(maker, tid)
    assert t.status == "completed" and t.matched_transaction_id == uuid.UUID(tx)
    assert t.parsed_result["password_pattern"] == "dob_ddmmyyyy" and ocr.calls == []
    async with maker() as s:
        receipt = (await s.execute(select(Receipt).where(Receipt.ai_task_id == tid))).scalar_one()
    assert receipt.is_password_protected is True and receipt.password_used == "dob_ddmmyyyy"
    assert "Fresh Mart" in receipt.ocr_text


async def test_heic_is_converted_in_worker_and_replaces_file_path(client, user_auth, acct, maker, data_dir, monkeypatch):
    def fake_convert(src, dst):
        Path(dst).write_bytes(b"\xff\xd8\xff jpeg")

    monkeypatch.setattr(receipt_processor, "convert_heic_to_jpeg", fake_convert)
    ocr = MockOCRProvider("Fresh Mart total")
    tid = await process(maker, user_auth, data_dir, llm_for(), ocr, filename="p.heic", content=b"\x00\x00\x00\x18ftypheic")
    t = await task_of(maker, tid)
    assert t.status == "completed", t.error_message
    async with maker() as s:
        receipt = (await s.execute(select(Receipt).where(Receipt.ai_task_id == tid))).scalar_one()
    assert receipt.file_path.endswith("p.jpg") and Path(receipt.file_path).exists()
    assert not (data_dir / "receipts" / str(uid(user_auth)) / "p.heic").exists()
    assert ocr.calls == [receipt.file_path]


# ------------------------------------------------------------------ queue protocol


async def test_receipt_merge_is_atomic_with_task_completion(client, user_auth, acct, maker, data_dir, monkeypatch):
    """If complete() loses ownership it raises TaskLost and the merge is rolled back with it."""
    from app.ai import queue

    tx = await make_tx(client, user_auth, acct)
    before = await comps(maker, tx)
    task_id = await add_receipt(maker, uid(user_auth), data_dir)
    real = queue.complete

    async def stolen(session, tid, worker_id, *a, **k):
        # Another worker owns the task now: our ownership guard matches no row.
        return await real(session, tid, "thief", *a, **k)

    monkeypatch.setattr(queue, "complete", stolen)
    await run_once(maker, "w1", llm_for(), MockOCRProvider())
    await run_once(maker, "w1", llm_for(), MockOCRProvider())
    assert await comps(maker, tx) == before
    t = await task_of(maker, task_id)
    assert t.matched_transaction_id is None and t.parsed_result is None


# ------------------------------------------------------------------ email -> receipt chain


async def test_email_with_pdf_attachment_chains_receipt_that_matches_email_txn(client, user_auth, acct, maker, data_dir):
    pdf = text_pdf("Fresh Mart Total 250.00 Date: 05-12-2025")
    resp = await client.post(
        "/ai/email",
        json={
            "from": "bank@x.com",
            "subject": "Receipt",
            "body": "Rs.250.00 debited from a/c **1234",
            "attachments": [
                {"filename": "bill.pdf", "content_base64": base64.b64encode(pdf).decode()},
                {"filename": "notes.txt", "content_base64": base64.b64encode(b"hello").decode()},
            ],
        },
        headers=user_auth["headers"],
    )
    assert resp.status_code == 202, resp.text
    email_id = uuid.UUID(resp.json()["id"])
    llm = llm_for(day="2025-12-05")  # the default mock email parse: 250.00 debit on 2025-12-05
    ocr = MockOCRProvider()
    assert await run_once(maker, "w1", llm, ocr)
    email = await task_of(maker, email_id)
    assert email.status == "completed" and email.linked_transaction_id
    chained = email.parsed_result["receipt_task_ids"]
    assert len(chained) == 1  # the .txt attachment is not a receipt
    email_tx = await tx_of(maker, email.linked_transaction_id)
    assert email_tx.status == "pending_review"

    rtask = await task_of(maker, uuid.UUID(chained[0]))
    assert rtask.type == "receipt" and rtask.user_id == uid(user_auth) and rtask.status == "queued"
    async with maker() as s:
        receipt = (await s.execute(select(Receipt).where(Receipt.ai_task_id == rtask.id))).scalar_one()
    rpath = Path(receipt.file_path)
    assert rpath.parent == data_dir / "receipts" / str(uid(user_auth)) and rpath.suffix == ".pdf"
    assert rpath.read_bytes() == pdf and receipt.original_filename == "bill.pdf" and receipt.file_type == "pdf"

    assert await run_once(maker, "w1", llm, ocr)
    assert await run_once(maker, "w1", llm, ocr)
    done = await task_of(maker, rtask.id)
    assert done.status == "completed", done.error_message
    # The mail transaction has no printed time (day precision): possible match for Review, never automatic.
    assert done.matched_transaction_id == email_tx.id and done.parsed_result["merge"]["merged"] is False
    assert (await tx_of(maker, email_tx.id)).status == "pending_review"
    assert await count_tx(maker) == 1


async def test_email_without_attachments_chains_nothing(client, user_auth, acct, maker, data_dir):
    resp = await client.post("/ai/email", json={"from": "a@b.c", "subject": "s", "body": "Rs.250.00 debited a/c **1234"}, headers=user_auth["headers"])
    await run_once(maker, "w1", MockProvider())
    t = await task_of(maker, uuid.UUID(resp.json()["id"]))
    assert t.status == "completed" and "receipt_task_ids" not in t.parsed_result
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(AITask).where(AITask.type == "receipt"))).scalar_one() == 0


# ------------------------------------------------------------------ fix round


@pytest.mark.parametrize("bad_day", ["0001-01-02", "1999-12-31", "9999-12-31"])
async def test_implausible_llm_date_is_treated_as_missing(client, user_auth, acct, maker, data_dir, bad_day):
    tx = await make_tx(client, user_auth, acct, day=datetime.now(timezone.utc).date())
    tid = await process(maker, user_auth, data_dir, llm_for(day=bad_day))
    t = await task_of(maker, tid)
    assert t.status == "completed"
    assert t.parsed_result["date_assumed"]
    assert t.matched_transaction_id == uuid.UUID(tx)


async def test_nul_bytes_stripped_from_text(client, user_auth, acct, maker, data_dir):
    from app.ai.parsing import clean_text

    assert clean_text("a\x00b  c") == "ab c"
    tid = await process(maker, user_auth, data_dir, llm_for(store="Fresh\x00Mart"), MockOCRProvider("Fresh\x00 Mart\nTotal 250.00"))
    assert (await task_of(maker, tid)).status == "completed"
    async with maker() as s:
        receipt = (await s.execute(select(Receipt).where(Receipt.ai_task_id == tid))).scalar_one()
    assert "\x00" not in receipt.ocr_text


async def test_merge_revalidates_item_categories(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct, day=date(2025, 12, 9))  # 1 day off: potential match
    tid = await process(maker, user_auth, data_dir, llm_for())
    other = await leaf_id(client, user_auth, "expenses/miscellaneous/other")
    parent = await leaf_id(client, user_auth, "expenses/essentials")  # not a leaf (or missing)
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        pr = dict(task.parsed_result)
        pr["items"] = [
            {**pr["items"][0], "category_id": str(uuid.uuid4())},
            {**pr["items"][1], "category_id": parent},
        ]
        task.parsed_result = pr
        target = (await s.execute(select(Transaction).where(Transaction.id == uuid.UUID(tx)))).scalar_one()
        await matcher.merge_receipt_into(s, task, target)
        await s.commit()
    assert {c for c, _, _ in await comps(maker, tx)} == {other}


async def test_auto_merge_race_falls_back_to_potential(client, user_auth, acct, maker, data_dir, monkeypatch):
    tx = await make_tx(client, user_auth, acct)
    first = await process(maker, user_auth, data_dir, llm_for())
    assert (await task_of(maker, first)).parsed_result["merge"]["merged"] is True
    real = matcher.find_candidates

    async def stale(*a, **k):  # the pre-merged target still looks like a candidate
        return [matcher.MatchCandidate(uuid.UUID(tx), D("250.00"), datetime(2025, 12, 10, 15, 22, tzinfo=timezone.utc), False, "minute")]

    async def no_twin(*a, **k):  # the second receipt would be caught as a twin first; this tests the match race itself
        return None

    monkeypatch.setattr(matcher, "find_candidates", stale)
    monkeypatch.setattr(receipt_processor.receipt_evidence, "find_twin", no_twin)
    tid = await process(maker, user_auth, data_dir, llm_for(), filename="r2.jpg")
    t = await task_of(maker, tid)
    assert t.status == "completed"
    assert t.matched_transaction_id == uuid.UUID(tx)
    assert t.parsed_result["merge"]["merged"] is False
    monkeypatch.setattr(matcher, "find_candidates", real)


async def test_unmerge_refuses_when_status_changed(client, user_auth, acct, maker, data_dir):
    tx = await make_tx(client, user_auth, acct)
    tid = await process(maker, user_auth, data_dir, llm_for())
    assert (await task_of(maker, tid)).parsed_result["merge"]["status_after"] == "confirmed"
    merged_comps = await comps(maker, tx)
    await set_status(maker, tx, "discarded")
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        with pytest.raises(matcher.MergeConflict):
            await matcher.unmerge_receipt(s, task)
        await s.rollback()
    assert await comps(maker, tx) == merged_comps
    assert (await tx_of(maker, tx)).status == "discarded"
    assert (await task_of(maker, tid)).parsed_result["merge"]["merged"] is True
