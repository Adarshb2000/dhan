"""Phase 8.1: vlm OCR provider, SMS/email categorisation, non-transaction emails,
receipt item sanity, card-digit matching, Splits-account legs, Frankfurter URL."""

import base64
import io
import json
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal as D

import httpx
import pytest
from sqlalchemy import select

from tests.conftest import REAL_FETCH_LATEST_RATES
from app.ai.llm.base import LLMError
from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr import get_ocr_provider
from app.ai.ocr.base import OCRError
from app.ai.ocr.vlm_provider import MAX_SIDE, VLMOCRProvider
from app.ai.receipt_processor import ReceiptItem, find_last_four, items_plausible
from app.ai.worker_main import run_once
from app.models import AITask, Category, Transaction, TransactionComponent
from tests.test_ai_worker import HDFC_CREDIT, HDFC_DEBIT, UNKNOWN_SMS, acct, add_task, all_txns, maker, reload_task, uid  # noqa: F401
from tests.test_receipt_flow import CAT_KEY, STRUCT_KEY, add_receipt, comps, llm_for, task_of
from app.ai.ocr.mock_provider import MockOCRProvider
from tests.test_splits import create_expense_with_split, setup_account, splits_account, get_categories, cat_by_path

CAT = "merchant or payee"  # the message (SMS/email) categoriser prompt


# ------------------------------------------------------------------ A2 vlm provider


def png_bytes(size=(40, 20)):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, (200, 10, 10)).save(buf, "PNG")
    return buf.getvalue()


def jpeg_bytes(size=(40, 20)):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, (10, 200, 10)).save(buf, "JPEG")
    return buf.getvalue()


def vlm(handler):
    return VLMOCRProvider("http://ocr:8080/v1/", "glm-ocr", "Text Recognition:", 5, transport=httpx.MockTransport(handler))


def ok(text="  line one\nline two \n"):
    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    return handler


async def test_vlm_request_shape_and_data_url(tmp_path):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return ok()(request)

    path = tmp_path / "r.png"
    path.write_bytes(png_bytes())
    assert await vlm(handler).extract_text(str(path)) == "line one\nline two"
    assert seen["url"] == "http://ocr:8080/v1/chat/completions"
    body = seen["body"]
    assert body["model"] == "glm-ocr" and body["temperature"] == 0 and body["max_tokens"] == 2048
    (msg,) = body["messages"]
    assert msg["role"] == "user"
    image, text = msg["content"]
    assert text == {"type": "text", "text": "Text Recognition:"}
    assert image["type"] == "image_url"
    url = image["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == png_bytes()  # small image: untouched


async def test_vlm_jpeg_mime(tmp_path):
    seen = {}

    def handler(request):
        seen["url"] = json.loads(request.content)["messages"][0]["content"][0]["image_url"]["url"]
        return ok()(request)

    path = tmp_path / "r.jpg"
    path.write_bytes(jpeg_bytes())
    await vlm(handler).extract_text(str(path))
    assert seen["url"].startswith("data:image/jpeg;base64,")


@pytest.mark.parametrize("make,mime", [(png_bytes, "png"), (jpeg_bytes, "jpeg")])
async def test_vlm_downscales_large_images(tmp_path, make, mime):
    from PIL import Image

    seen = {}

    def handler(request):
        seen["url"] = json.loads(request.content)["messages"][0]["content"][0]["image_url"]["url"]
        return ok()(request)

    path = tmp_path / f"big.{mime}"
    path.write_bytes(make((3200, 800)))
    await vlm(handler).extract_text(str(path))
    assert seen["url"].startswith(f"data:image/{mime};base64,")
    sent = Image.open(io.BytesIO(base64.b64decode(seen["url"].split(",", 1)[1])))
    assert max(sent.size) == MAX_SIDE == 1600 and sent.size == (1600, 400)


async def test_vlm_image_at_limit_is_not_resized(tmp_path):
    path = tmp_path / "edge.png"
    data = png_bytes((MAX_SIDE, 10))
    path.write_bytes(data)
    seen = {}

    def handler(request):
        seen["url"] = json.loads(request.content)["messages"][0]["content"][0]["image_url"]["url"]
        return ok()(request)

    await vlm(handler).extract_text(str(path))
    assert base64.b64decode(seen["url"].split(",", 1)[1]) == data


async def test_vlm_error_mapping(tmp_path):
    path = tmp_path / "r.png"
    path.write_bytes(png_bytes())

    def boom(request):
        raise httpx.ConnectError("down")

    def timeout(request):
        raise httpx.ReadTimeout("slow")

    cases = [
        boom,
        timeout,
        lambda r: httpx.Response(500, text="oops"),
        lambda r: httpx.Response(200, text="not json"),
        lambda r: httpx.Response(200, json={"choices": []}),
        lambda r: httpx.Response(200, json={"nope": 1}),
        lambda r: httpx.Response(200, json=[1]),
        lambda r: httpx.Response(200, json={"choices": [{"message": {"content": None}}]}),
    ]
    for handler in cases:
        with pytest.raises(OCRError):
            await vlm(handler).extract_text(str(path))
    with pytest.raises(OCRError):
        await vlm(ok()).extract_text(str(tmp_path / "missing.png"))
    bad = tmp_path / "x.png"
    bad.write_bytes(b"GIF89a....")
    with pytest.raises(OCRError):
        await vlm(ok()).extract_text(str(bad))
    corrupt = tmp_path / "c.png"
    corrupt.write_bytes(b"\x89PNG\r\n\x1a\n" + b"garbage")
    with pytest.raises(OCRError):
        await vlm(ok()).extract_text(str(corrupt))


async def test_vlm_empty_content_returns_empty_string(tmp_path):
    path = tmp_path / "r.png"
    path.write_bytes(png_bytes())
    assert await vlm(ok("  \n ")).extract_text(str(path)) == ""


def test_factory_builds_vlm_provider():
    from types import SimpleNamespace

    provider = get_ocr_provider(
        SimpleNamespace(
            ocr_backend="vlm", ocr_vlm_base_url="http://x/v1", ocr_vlm_model="m", ocr_vlm_prompt="p", ocr_vlm_timeout=12
        )
    )
    assert isinstance(provider, VLMOCRProvider)


def test_vlm_settings_defaults():
    from app.config import Settings

    f = Settings.model_fields
    assert f["ocr_vlm_base_url"].default == "http://ocr:8080/v1"
    assert f["ocr_vlm_model"].default == "glm-ocr"
    assert f["ocr_vlm_prompt"].default == "Text Recognition:"
    assert f["ocr_vlm_timeout"].default == 300
    assert f["ocr_backend"].default == "paddle"


# ------------------------------------------------------------------ B1 categorise messages


async def comp_path(maker, tx):
    async with maker() as s:
        comp = (await s.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == tx.id))).scalar_one()
        return (await s.execute(select(Category.path).where(Category.id == comp.category_id))).scalar_one()


ZORBA = "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA zorbaz@icici (UPI Ref No 1)"  # no built-in rule
G1, G2 = "Allowed groups", "Allowed category paths"


def two_stage(group="Food & Dining", category="expenses/food-and-dining/dining-out"):
    return MockProvider({G1: {"group": group}, G2: {"category": category}})


async def test_regex_sms_is_categorised_by_two_stage_llm(maker, user_auth, acct):
    llm = two_stage()
    task_id = await add_task(maker, uid(user_auth), body=ZORBA)
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "expenses/food-and-dining/dining-out"
    assert (await reload_task(maker, task_id)).parsed_result["category_source"] == "llm"
    stage1, stage2 = (c["prompt"] for c in llm.calls)
    assert "Merchant: VPA zorbaz@icici" in stage1 and "Type: debit" in stage1 and "Food & Dining" in stage1
    # stage 2 only offers leaves of the chosen group
    assert "expenses/food-and-dining/dining-out" in stage2 and "expenses/essentials/groceries" not in stage2


@pytest.mark.parametrize(
    "responses",
    [
        {G1: {"group": "Not A Group"}},
        {G1: {"group": None}},
        {G1: {"garbage": 1}},
        {G1: "not json"},
        {G1: LLMError("boom")},
        {G1: RuntimeError("boom")},
        {G1: {"group": "Food & Dining"}, G2: {"category": "not/a/real/path"}},
        {G1: {"group": "Food & Dining"}, G2: {"category": "expenses/essentials/groceries"}},  # other group
        {G1: {"group": "Food & Dining"}, G2: {"category": "expenses/food-and-dining"}},  # a parent
        {G1: {"group": "Food & Dining"}, G2: {"category": None}},
        {G1: {"group": "Food & Dining"}, G2: LLMError("boom")},
    ],
)
async def test_bad_llm_stage_answers_fall_back_and_never_fail_task(maker, user_auth, acct, responses):
    task_id = await add_task(maker, uid(user_auth), body=ZORBA)
    await run_once(maker, "w1", MockProvider(responses))
    task = await reload_task(maker, task_id)
    assert task.status == "completed" and task.parsed_result["category_source"] == "fallback"
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "expenses/miscellaneous/other"


async def test_credit_without_income_leaves_keeps_fallback_and_makes_no_call(maker, user_auth, acct):
    llm = MockProvider()
    await add_task(maker, uid(user_auth), body=HDFC_CREDIT)
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert tx.type == "income" and await comp_path(maker, tx) == "expenses/miscellaneous/other"
    assert llm.calls == []


async def test_credit_uses_income_leaves_only(maker, user_auth, acct):
    async with maker() as s:
        for name, path in (("Salary", "income/salary"), ("Other income", "income/other")):
            s.add(Category(user_id=uid(user_auth), name=name, path=path, level=1, is_leaf=True))
        await s.commit()
    llm = MockProvider({CAT: {"category": "income/salary"}})
    await add_task(maker, uid(user_auth), body=HDFC_CREDIT)
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "income/salary"
    assert "income/salary" in llm.calls[0]["prompt"] and "expenses/essentials/groceries" not in llm.calls[0]["prompt"]

    # an expense-tree answer for a credit is outside the candidate list -> income fallback
    llm = MockProvider({CAT: {"category": "expenses/essentials/groceries"}})
    await add_task(maker, uid(user_auth), body=HDFC_CREDIT)
    await run_once(maker, "w1", llm)
    txs = [t for t in await all_txns(maker) if t.id != tx.id]
    assert await comp_path(maker, txs[0]) == "income/other"


async def test_llm_parsed_sms_is_categorised(maker, user_auth, acct):
    await add_task(maker, uid(user_auth), body=UNKNOWN_SMS)
    await run_once(maker, "w1", two_stage())
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "expenses/food-and-dining/dining-out"


# ------------------------------------------------------------------ B2 non-transaction emails


async def test_not_transaction_email_is_dismissed_and_invisible(client, maker, user_auth, acct):
    llm = MockProvider({"Subject:": {"is_transaction": False, "amount": None, "type": None, "last_four_digits": None}})
    task_id = await add_task(maker, uid(user_auth), type_="email", body="Get a pre-approved loan offer today!")
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, task_id)
    assert task.status == "completed" and task.linked_transaction_id is None
    assert task.parsed_result["unlinked_reason"] == "not_transaction"
    assert task.parsed_result["dismissed"] is True and task.parsed_result["dismissed_at"]
    assert await all_txns(maker) == []
    assert (await client.get("/review/pending", headers=user_auth["headers"])).json() == []
    assert (await client.get("/review/count", headers=user_auth["headers"])).json() == {"pending": 0}


@pytest.mark.parametrize("value", [None, "false", "no", 0, "true", True])
async def test_missing_or_non_boolean_is_transaction_keeps_old_behaviour(maker, user_auth, acct, value):
    llm = MockProvider({"Subject:": {"is_transaction": value, "amount": "250", "type": "debit", "last_four_digits": "1234", "merchant": "Shop", "date": "2025-12-05"}})
    task_id = await add_task(maker, uid(user_auth), type_="email", body="You spent INR 250")
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, task_id)
    assert task.linked_transaction_id is not None and "dismissed" not in task.parsed_result


def test_prompt_asks_for_is_transaction_and_review_text_exists():
    from app.ai.parsing import LLM_FIELDS_PROMPT
    from app.review.service import REASON_TEXT

    assert '"is_transaction"' in LLM_FIELDS_PROMPT and "OTPs" in LLM_FIELDS_PROMPT
    assert "not_transaction" in REASON_TEXT


# ------------------------------------------------------------------ B3 receipt item sanity


def test_items_plausible_band_boundaries():
    def items(*totals):
        return [ReceiptItem("x", D(t)) for t in totals]

    total = D("450.00")
    assert items_plausible(items("225.00"), total)  # exactly 0.5x
    assert not items_plausible(items("224.99"), total)
    assert items_plausible(items("675.00"), total)  # exactly 1.5x
    assert not items_plausible(items("675.01"), total)
    assert items_plausible(items("450.00"), total)


async def run_receipt(client, maker, user_auth, acct, data_dir, llm):
    ocr = MockOCRProvider("Fresh Mart\nPaid by card XXXX1234\nTotal")
    await add_receipt(maker, uid(user_auth), data_dir)
    assert await run_once(maker, "w1", llm, ocr) is True
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.type == "receipt"))).scalar_one()
    return task


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


async def test_implausible_items_are_discarded_for_single_component(client, maker, user_auth, acct, data_dir):
    items = [{"name": "Milk", "total": "900"}, {"name": "Bread", "total": "630"}]  # 1530 vs 450
    llm = llm_for(total="450.00", items=items, paths=["expenses/essentials/groceries", "expenses/essentials/groceries"])
    task = await run_receipt(client, maker, user_auth, acct, data_dir, llm)
    result = task.parsed_result
    assert result["items_discarded"] is True
    assert [i["description"] for i in result["items_original"]] == ["Milk", "Bread"]
    assert len(result["items"]) == 1 and result["items"][0]["amount"] == "450.00"
    assert result["items"][0]["category_path"] == "expenses/essentials/groceries"
    got = await comps(maker, task.linked_transaction_id)
    assert len(got) == 1 and got[0][1] == D("450.00")


async def test_discarded_items_use_most_common_category(client, maker, user_auth, acct, data_dir):
    items = [{"name": "A", "total": "100"}, {"name": "B", "total": "100"}, {"name": "C", "total": "1000"}]
    paths = ["expenses/food-and-dining/dining-out", "expenses/essentials/groceries", "expenses/essentials/groceries"]
    task = await run_receipt(client, maker, user_auth, acct, data_dir, llm_for(total="450.00", items=items, paths=paths))
    assert task.parsed_result["items_discarded"] is True
    assert task.parsed_result["items"][0]["category_path"] == "expenses/essentials/groceries"


async def test_too_low_sum_is_discarded_and_in_band_is_kept(client, maker, user_auth, acct, data_dir):
    low = [{"name": "A", "total": "10"}, {"name": "B", "total": "20"}]
    task = await run_receipt(client, maker, user_auth, acct, data_dir, llm_for(total="450.00", items=low))
    assert task.parsed_result["items_discarded"] is True


async def test_in_band_items_are_kept_and_scaled_as_before(client, maker, user_auth, acct, data_dir):
    items = [{"name": "A", "total": "200"}, {"name": "B", "total": "250"}, {"name": "C", "total": "100"}]  # 550 vs 450
    task = await run_receipt(client, maker, user_auth, acct, data_dir, llm_for(total="450.00", items=items))
    assert "items_discarded" not in task.parsed_result
    got = await comps(maker, task.linked_transaction_id)
    assert len(got) == 3 and sum(a for _, a, _ in got) == D("450.00")


async def test_no_items_categorises_store_name(client, maker, user_auth, acct, data_dir):
    llm = llm_for(total="450.00", items=[], paths=["expenses/food-and-dining/dining-out"], store="Cafe X")
    task = await run_receipt(client, maker, user_auth, acct, data_dir, llm)
    assert "items_discarded" not in task.parsed_result
    assert task.parsed_result["items"][0]["category_path"] == "expenses/food-and-dining/dining-out"
    assert "Cafe X" in llm.calls[1]["prompt"]


# ------------------------------------------------------------------ B4 card digits


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Paid by XXXX5678", "5678"),
        ("Card XXXX XXXX XXXX 5678", "5678"),
        ("Card No: **5678", "5678"),
        ("card xx5678 approved", "5678"),
        ("Card ending 5678", "5678"),
        ("Card ending in 5678", "5678"),
        ("A/c no. XXXXXX1234", "1234"),
        ("Acct No 1234", "1234"),
        ("Account number: 4321", "4321"),
        ("Card Last 4 digits 9876", "9876"),
        ("Bill No 1234", None),
        ("Invoice #4567 dated 2024", None),
        ("GSTIN 27AAPFU0939F1ZV", None),
        ("Ph: 9876543210", None),
        ("Total 1530.00", None),
        ("Card payment of 1500", None),
        ("Account no. 12345678", None),
        ("Item Maxx1234", None),
        ("Date 2024-12-10 Rs 5000", None),
        ("****\u2026\n2024-12-10 10:31\nCard XXXX5678", "5678"),
        ("*****\n1530.00", None),
        ("Rs.**1530.00", None),
        ("Total ** 1234.50", None),
        ("Card No: 4111 1111 1111 1234", "1234"),
        ("Mob: XXXXXX7890", None),
        ("Card ending 5678.", "5678"),
        ("XX 2024", None),
        ("XXXX 5678", "5678"),
        ("Card XX 5678", "5678"),
        ("", None),
    ],
)
def test_find_last_four_table(text, expected):
    assert find_last_four(text) == expected


# ------------------------------------------------------------------ C1 Splits account is never a leg


async def tx_payload(account_id, cat, *, type_="expense"):
    base = {
        "date": datetime(2025, 12, 5, tzinfo=timezone.utc).isoformat(),
        "description": "x",
        "total_amount": "10.00",
        "type": type_,
        "components": [{"category_id": cat, "amount": "10.00"}],
    }
    if type_ == "income":
        base["destination_account_id"] = account_id
    else:
        base["source_account_id"] = account_id
    return base


async def test_create_rejects_splits_account_legs(client, user_auth):
    h = user_auth["headers"]
    bank = await setup_account(client, h)
    sp = await splits_account(client, h)
    cat = cat_by_path(await get_categories(client, h), "expenses/essentials/groceries")["id"]
    assert (await client.post("/transactions", json=await tx_payload(sp["id"], cat), headers=h)).status_code == 422
    assert (await client.post("/transactions", json=await tx_payload(sp["id"], cat, type_="income"), headers=h)).status_code == 422
    transfer = {"date": datetime(2025, 12, 5, tzinfo=timezone.utc).isoformat(), "description": "t", "total_amount": "5.00",
                "type": "transfer", "source_account_id": bank["id"], "destination_account_id": sp["id"]}
    assert (await client.post("/transactions", json=transfer, headers=h)).status_code == 422
    assert (await client.post("/transactions", json=await tx_payload(bank["id"], cat), headers=h)).status_code == 201


async def test_update_rejects_changing_a_leg_to_splits_account(client, user_auth):
    h = user_auth["headers"]
    bank = await setup_account(client, h)
    sp = await splits_account(client, h)
    cat = cat_by_path(await get_categories(client, h), "expenses/essentials/groceries")["id"]
    tx = (await client.post("/transactions", json=await tx_payload(bank["id"], cat), headers=h)).json()
    resp = await client.put(f"/transactions/{tx['id']}", json={"source_account_id": sp["id"]}, headers=h)
    assert resp.status_code == 422
    assert (await client.put(f"/transactions/{tx['id']}", json={"description": "ok"}, headers=h)).status_code == 200


async def test_settlement_transfer_stays_editable(client, user_auth):
    h = user_auth["headers"]
    bank = await setup_account(client, h)
    cat = cat_by_path(await get_categories(client, h), "expenses/essentials/groceries")["id"]
    _tx, split = await create_expense_with_split(client, h, bank, cat)
    resp = await client.post(f"/splits/{split['id']}/settle", json={"account_id": bank["id"]}, headers=h)
    assert resp.status_code == 200, resp.text
    transfer_id = resp.json()["transaction_id"]
    sp = await splits_account(client, h)
    got = await client.put(f"/transactions/{transfer_id}", json={"description": "renamed"}, headers=h)
    assert got.status_code == 200, got.text
    # resending the unchanged Splits leg is not a change either
    got = await client.put(
        f"/transactions/{transfer_id}", json={"description": "again", "source_account_id": sp["id"]}, headers=h
    )
    assert got.status_code == 200, got.text
    assert got.json()["description"] == "again"


async def test_review_create_and_edit_reject_splits_account(client, maker, user_auth, acct):
    h = user_auth["headers"]
    sp = await splits_account(client, h)
    async with maker() as s:
        task = AITask(
            user_id=uid(user_auth), type="sms", status="completed", confidence=D("0.9"),
            parsed_result={"amount": "99.00", "type": "debit", "merchant": "Cafe", "date": "2025-12-05",
                           "currency": "INR", "unlinked_reason": "no_account_match"},
        )
        s.add(task)
        await s.commit()
        task_id = str(task.id)
    resp = await client.post(f"/review/tasks/{task_id}/create", json={"account_id": sp["id"]}, headers=h)
    assert resp.status_code == 422, resp.text
    resp = await client.post(f"/review/tasks/{task_id}/create", json={"account_id": acct["id"]}, headers=h)
    assert resp.status_code == 201, resp.text
    tx_id = resp.json()["transaction"]["id"]

    # pending transaction: edit may not move the leg to the Splits account
    async with maker() as s:
        tx = (await s.execute(select(Transaction).where(Transaction.id == uuid.UUID(tx_id)))).scalar_one()
        tx.status = "pending_review"
        await s.commit()
    resp = await client.post(f"/review/transactions/{tx_id}/edit", json={"source_account_id": sp["id"]}, headers=h)
    assert resp.status_code == 422, resp.text


# ------------------------------------------------------------------ C2 currency API


def test_default_currency_api_url_is_frankfurter_v1():
    from app.config import Settings

    assert Settings.model_fields["currency_api_url"].default == "https://api.frankfurter.dev/v1"


async def test_fetch_follows_redirects_and_keeps_from_param(monkeypatch):
    from app.currency import service as currency_service

    seen = []

    def handler(request):
        seen.append(str(request.url))
        if request.url.host == "old.example":
            return httpx.Response(301, headers={"Location": "https://new.example/v1/latest?from=INR"})
        return httpx.Response(200, json={"base": "INR", "rates": {"USD": 0.012}})

    monkeypatch.setattr(currency_service.settings, "currency_api_url", "https://old.example")
    real = httpx.AsyncClient
    monkeypatch.setattr(
        currency_service.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    rates = await REAL_FETCH_LATEST_RATES("INR")
    assert rates == {"USD": D("0.012000")}
    assert seen[0].startswith("https://old.example/latest?from=INR")
    assert seen[1].startswith("https://new.example/v1/latest")


# ------------------------------------------------------------------ fix round


async def test_message_prompt_is_merchant_focused_and_short(maker, user_auth, acct):
    llm = MockProvider()
    await add_task(maker, uid(user_auth), body=ZORBA + " filler" * 100)
    await run_once(maker, "w1", llm)
    prompt = llm.calls[0]["prompt"]
    assert "never decides the category" in prompt and "explicitly says fee" in prompt
    assert len(prompt.split("Description: ", 1)[1]) <= 200
    assert llm.calls[0]["system"] != "You assign shopping receipt line items to expense categories."


async def test_llm_parsed_sms_without_merchant_is_still_categorised(maker, user_auth, acct):
    llm = MockProvider({"Message:": {"amount": "250", "type": "debit", "last_four_digits": "1234", "date": "2025-12-05"},
                        G1: {"group": "Food & Dining"}, G2: {"category": "expenses/food-and-dining/dining-out"}})
    await add_task(maker, uid(user_auth), body=UNKNOWN_SMS)
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "expenses/food-and-dining/dining-out"


async def test_item_prompt_carries_store_context(client, maker, user_auth, acct, data_dir):
    items = [{"name": "Paneer Butter Masala", "total": "250"}, {"name": "Butter Naan", "total": "200"}]
    llm = llm_for(total="450.00", items=items, store="Swiggy Restaurant")
    await run_receipt(client, maker, user_auth, acct, data_dir, llm)
    prompt = next(c["prompt"] for c in llm.calls if "Categorize each receipt item" in c["prompt"])
    assert "Store: Swiggy Restaurant" in prompt and "food categories" in prompt


@pytest.mark.parametrize(
    "value,raw,expected",
    [
        ("2025-12-05", None, date(2025, 12, 5)),
        ("06-12-26", None, date(2026, 12, 6)),
        ("06/12/26", None, date(2026, 12, 6)),
        ("06/12/2026", None, date(2026, 12, 6)),
        ("06-Dec-26", None, date(2026, 12, 6)),
        ("Dec 05, 2026", None, date(2026, 12, 5)),
        ("5 Dec 2026", None, date(2026, 12, 5)),
        ("garbage", "debited on 06-12-26 to X", date(2026, 12, 6)),
        (None, "spent on 05-Dec-2026 at shop", date(2026, 12, 5)),
        (None, "on Dec 05, 2026 at shop", date(2026, 12, 5)),
        ("01-01-1999", None, None),  # outside the window, no raw text
        ("garbage", "nothing here", None),
        (12345, None, None),
    ],
)
def test_llm_dates_in_indian_formats(value, raw, expected):
    from app.ai.parsing import parse_llm_date

    assert parse_llm_date(value, raw) == expected


def test_llm_date_window_applies_to_fallback_formats():
    from app.ai.parsing import parse_llm_date

    assert parse_llm_date("06-12-99") is None  # 1999
    assert parse_llm_date("06-12-2099") is None  # far future
    assert parse_llm_date("garbage", "on 06-12-1999") is None


async def test_email_date_in_indian_format_is_kept(maker, user_auth, acct):
    llm = MockProvider({"Subject:": {"amount": "250", "type": "debit", "last_four_digits": "1234", "merchant": "Shop", "date": "06-12-26"}})
    await add_task(maker, uid(user_auth), type_="email", body="spent")
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert tx.date == datetime(2026, 12, 6, tzinfo=timezone.utc)


def test_prompt_defines_merchant_as_counterparty():
    from app.ai.parsing import LLM_FIELDS_PROMPT

    assert "the counterparty" in LLM_FIELDS_PROMPT and "never the bank or card issuer" in LLM_FIELDS_PROMPT


async def test_retyping_a_settlement_transfer_cannot_keep_its_splits_leg(client, user_auth):
    h = user_auth["headers"]
    bank = await setup_account(client, h)
    cat = cat_by_path(await get_categories(client, h), "expenses/essentials/groceries")["id"]
    _tx, split = await create_expense_with_split(client, h, bank, cat)
    resp = await client.post(f"/splits/{split['id']}/settle", json={"account_id": bank["id"]}, headers=h)
    transfer_id = resp.json()["transaction_id"]
    got = await client.put(
        f"/transactions/{transfer_id}",
        json={"type": "expense", "destination_account_id": None,
              "components": [{"category_id": cat, "amount": "250.00"}]},
        headers=h,
    )
    assert got.status_code == 422, got.text


@pytest.mark.parametrize(
    "text",
    ["*" * 200 + "\n2024-12-10", "-" * 200, "x" * 5000, "*" * 40 + "\nTotal", "* " * 3000, "card" + " " * 5000 + "no", "xx " * 3000 + "2024",
     "XX " * 3000, "** - " * 3000],
)
def test_find_last_four_is_not_a_redos_target(text):
    import time

    start = time.perf_counter()
    assert find_last_four(text) is None
    assert time.perf_counter() - start < 0.05


def test_raw_text_date_fallback_skips_due_and_validity_dates():
    from app.ai.parsing import parse_llm_date

    assert parse_llm_date(None, "Your payment due on 15-Jan-27") is None
    assert parse_llm_date("garbage", "Card valid till 31/12/2027") is None
    assert parse_llm_date(None, "Statement for 01-12-26") is None
    assert parse_llm_date(None, "Pay before 20-12-26") is None
    # from / to / by are NOT skip words: a bank message's own date is kept
    assert parse_llm_date(None, "debited from a/c XX1234 on 06-12-26") == date(2026, 12, 6)
    assert parse_llm_date(None, "sent to RAHUL on 06-12-26") == date(2026, 12, 6)
    both = "Payment due on 15-Jan-27. Spent on 06-12-26 at Shop"
    assert parse_llm_date(None, both) == date(2026, 12, 6)
    # an LLM-supplied date is still honoured regardless of the raw text
    assert parse_llm_date("2026-12-05", both) == date(2026, 12, 5)


# ------------------------------------------------------------------ round 4: F1 fail-safe dismissal

NETFLIX = {"Message:": {"is_transaction": False, "amount": "899", "type": "debit", "last_four_digits": "1234",
                        "merchant": "NETFLIX", "date": "2025-12-05", "currency": "INR"}}


async def test_model_false_with_amount_and_account_becomes_pending_not_dismissed(client, maker, user_auth, acct):
    llm = MockProvider(dict(NETFLIX))
    task_id = await add_task(maker, uid(user_auth), body="INR 899.00 spent using ICICI Bank Card XX1234 at NETFLIX")
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, task_id)
    assert task.parsed_result["model_said_not_transaction"] is True
    assert "dismissed" not in task.parsed_result and "unlinked_reason" not in task.parsed_result
    (tx,) = await all_txns(maker)
    assert tx.status == "pending_review" and task.linked_transaction_id == tx.id
    assert await comp_path(maker, tx) == "expenses/lifestyle/subscriptions"
    pending = (await client.get("/review/pending", headers=user_auth["headers"])).json()
    assert len(pending) == 1


async def test_model_false_with_amount_but_no_account_is_dismissed(maker, user_auth, acct):
    resp = dict(NETFLIX["Message:"], last_four_digits="9999")
    task_id = await add_task(maker, uid(user_auth), body="INR 899.00 spent on Card XX9999")
    await run_once(maker, "w1", MockProvider({"Message:": resp}))
    task = await reload_task(maker, task_id)
    assert task.parsed_result["unlinked_reason"] == "not_transaction" and task.parsed_result["dismissed"] is True
    assert await all_txns(maker) == []


async def test_model_false_without_amount_is_dismissed(maker, user_auth, acct):
    task_id = await add_task(maker, uid(user_auth), body="Win a free holiday, click here!")
    await run_once(maker, "w1", MockProvider({"Message:": {"is_transaction": False}}))
    task = await reload_task(maker, task_id)
    assert task.parsed_result["unlinked_reason"] == "not_transaction" and task.parsed_result["dismissed"] is True


@pytest.mark.parametrize(
    "text",
    [
        "482913 is your One Time Password for the online transaction at FLIPKART on your HDFC Bank Card ending 1234",
        "OTP: 482913 for FLIPKART, Card ending 1234",
        "OTP is 4829 to approve your login",
        "Your One Time Password is 123456 for Card ending 1234",
        "Your OTP: 774411 for login",
        "Your verification code is 99120. Card ending 1234",
    ],
)
@pytest.mark.parametrize("kind", ["sms", "email"])
async def test_otp_is_dismissed_without_llm_call(maker, user_auth, acct, kind, text):
    llm = MockProvider()
    task_id = await add_task(maker, uid(user_auth), type_=kind, body=text)
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, task_id)
    assert llm.calls == []
    assert task.status == "completed" and task.linked_transaction_id is None
    assert task.parsed_result["unlinked_reason"] == "not_transaction" and task.parsed_result["dismissed"] is True
    assert await all_txns(maker) == []


# ------------------------------------------------------------------ round 4: F2 categorisation pipeline


def test_normalise_merchant_table():
    from app.ai.merchant_rules import normalise_merchant as n

    assert n("VPA swiggy@icici") == "swiggy"
    assert n("  Swiggy  ") == "swiggy"
    assert n("BigBasket Pvt Ltd") == "bigbasket"
    assert n("Amazon Seller Services Private Limited") == "amazon seller services"
    assert n("Uber India") == "uber"
    assert n("Netflix.com") == "netflix"
    assert n("Apple.com/bill") == "apple com bill"
    assert n("MORE-RETAIL, LTD.") == "more retail"
    assert n("ltd") == "ltd"  # never empties a key
    assert n(None) == "" and n("") == ""


def test_rules_use_token_boundaries_and_user_leaves():
    from app.ai.merchant_rules import rule_category

    leaves = {p: 1 for p in (
        "expenses/essentials/transportation", "expenses/essentials/groceries",
        "expenses/food-and-dining/order-in-delivery", "expenses/travel/flights",
        "expenses/lifestyle/fitness-and-sports", "expenses/lifestyle/subscriptions",
    )}
    assert rule_category(leaves, "ola cabs") == "expenses/essentials/transportation"
    assert rule_category(leaves, "coca cola") is None  # not the token "ola"
    assert rule_category(leaves, "gola") is None
    assert rule_category(leaves, "Uber India", "UBER INDIA") == "expenses/essentials/transportation"
    assert rule_category(leaves, "more retail") == "expenses/essentials/groceries"
    assert rule_category(leaves, "morethan retail") is None
    assert rule_category(leaves, "cult fit") == rule_category(leaves, "cultfit") == "expenses/lifestyle/fitness-and-sports"
    assert rule_category(leaves, "indigo") == "expenses/travel/flights"
    assert rule_category(leaves, "apple com bill") == "expenses/lifestyle/subscriptions"
    assert rule_category(leaves, "amazon") is None and rule_category(leaves, "flipkart") is None
    # a rule whose leaf the user no longer has is skipped
    assert rule_category({"expenses/essentials/groceries": 1}, "swiggy") is None
    assert rule_category(leaves, None, "") is None


async def make_confirmed(client, headers, account, category_path, description, amount="100.00"):
    cats = (await client.get("/categories", headers=headers)).json()
    cat = next(c["id"] for c in cats if c["path"] == category_path)
    resp = await client.post(
        "/transactions",
        json={"date": datetime(2025, 12, 1, tzinfo=timezone.utc).isoformat(), "description": description,
              "total_amount": amount, "type": "expense", "source_account_id": account["id"],
              "components": [{"category_id": cat, "amount": amount}]},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def leaves_of(session, user_auth):
    from app.ai.categorizer import load_leaf_paths

    return await load_leaf_paths(session, uid(user_auth))


async def test_history_beats_rules_and_records_source(client, maker, session, user_auth, acct):
    await make_confirmed(client, user_auth["headers"], acct, "expenses/essentials/groceries", "Swiggy Pvt Ltd")
    llm = MockProvider()
    task_id = await add_task(maker, uid(user_auth))  # HDFC_DEBIT: "VPA swiggy@icici"; rule would say order-in-delivery
    await run_once(maker, "w1", llm)
    (tx,) = [t for t in await all_txns(maker) if t.ai_source == "sms"]
    assert await comp_path(maker, tx) == "expenses/essentials/groceries"
    assert (await reload_task(maker, task_id)).parsed_result["category_source"] == "history"
    assert llm.calls == []


async def test_rule_beats_llm_and_llm_runs_only_when_nothing_known(maker, user_auth, acct):
    llm = two_stage()
    task_id = await add_task(maker, uid(user_auth))  # swiggy -> rule
    await run_once(maker, "w1", llm)
    assert llm.calls == []
    assert (await reload_task(maker, task_id)).parsed_result["category_source"] == "rule"


async def test_history_uses_largest_component_and_ignores_unconfirmed(client, maker, session, user_auth, acct):
    from app.ai.merchant_rules import history_category
    from sqlalchemy import text

    h = user_auth["headers"]
    cats = (await client.get("/categories", headers=h)).json()
    cid = {c["path"]: c["id"] for c in cats}
    resp = await client.post(
        "/transactions",
        json={"date": datetime(2025, 12, 1, tzinfo=timezone.utc).isoformat(), "description": "Big Mart",
              "total_amount": "300.00", "type": "expense", "source_account_id": acct["id"],
              "components": [{"category_id": cid["expenses/essentials/groceries"], "amount": "100.00"},
                             {"category_id": cid["expenses/lifestyle/personal-care"], "amount": "200.00"}]},
        headers=h,
    )
    leaves = await leaves_of(session, user_auth)
    assert await history_category(session, uid(user_auth), "BIG MART LTD", leaves) == "expenses/lifestyle/personal-care"
    assert await history_category(session, uid(user_auth), "Other Place", leaves) is None
    assert await history_category(session, uid(user_auth), None, leaves) is None
    async with maker() as s:
        await s.execute(text("UPDATE transactions SET status='pending_review'"))
        await s.commit()
    assert await history_category(session, uid(user_auth), "Big Mart", leaves) is None


async def test_history_is_scoped_by_user(client, session, user_auth, acct):
    from app.ai.merchant_rules import history_category

    resp = await client.post("/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"})
    other = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    other_acct = (await client.post("/accounts", json={"name": "B", "type": "bank", "opening_balance": "10.00"}, headers=other)).json()
    await make_confirmed(client, other, other_acct, "expenses/lifestyle/personal-care", "Zorbaz")
    mine = await leaves_of(session, user_auth)
    assert await history_category(session, uid(user_auth), "Zorbaz", mine) is None
    other_id = uuid.UUID((await client.get("/auth/me", headers=other)).json()["id"])
    from app.ai.categorizer import load_leaf_paths

    assert await history_category(session, other_id, "Zorbaz", await load_leaf_paths(session, other_id)) == "expenses/lifestyle/personal-care"


async def test_history_query_count_is_constant(client, session, test_engine, user_auth, acct):
    from sqlalchemy import event

    from app.ai.merchant_rules import history_category

    leaves = await leaves_of(session, user_auth)
    counts = []
    for extra in (1, 25):
        for n in range(extra):
            await make_confirmed(client, user_auth["headers"], acct, "expenses/essentials/groceries", f"Shop {extra}-{n}")
        seen = []
        listener = lambda *a, **k: seen.append(1)  # noqa: E731
        event.listen(test_engine.sync_engine, "before_cursor_execute", listener)
        try:
            assert await history_category(session, uid(user_auth), f"Shop {extra}-0", leaves) == "expenses/essentials/groceries"
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", listener)
        counts.append(len(seen))
    assert counts[0] == counts[1] <= 2


async def test_income_credits_skip_history_and_rules(client, maker, user_auth, acct):
    await make_confirmed(client, user_auth["headers"], acct, "expenses/essentials/groceries", "rahul")
    llm = MockProvider()
    await add_task(maker, uid(user_auth), body=HDFC_CREDIT)  # "VPA rahul@upi"
    await run_once(maker, "w1", llm)
    (tx,) = [t for t in await all_txns(maker) if t.type == "income"]
    assert await comp_path(maker, tx) == "expenses/miscellaneous/other" and llm.calls == []


# ------------------------------------------------------------------ round 4: F3 receipt store default


async def test_receipt_items_fall_back_to_store_default(client, maker, user_auth, acct, data_dir):
    await make_confirmed(client, user_auth["headers"], acct, "expenses/essentials/groceries", "Fresh Mart")
    items = [{"name": "Thing A", "total": "200"}, {"name": "Thing B", "total": "250"}]
    llm = llm_for(total="450.00", items=items, store="Fresh Mart", paths=["nonsense/path", "expenses/lifestyle/subscriptions"])
    task = await run_receipt(client, maker, user_auth, acct, data_dir, llm)
    got = [i["category_path"] for i in task.parsed_result["items"]]
    assert got == ["expenses/essentials/groceries", "expenses/lifestyle/subscriptions"]
    prompt = next(c["prompt"] for c in llm.calls if "Categorize each receipt item" in c["prompt"])
    assert "Default category for this store: expenses/essentials/groceries" in prompt


async def test_receipt_store_default_from_rules_and_absent(client, maker, user_auth, acct, data_dir):
    llm = llm_for(total="450.00", items=[{"name": "X", "total": "450"}], store="Zomato", paths=["bad"])
    task = await run_receipt(client, maker, user_auth, acct, data_dir, llm)
    assert task.parsed_result["items"][0]["category_path"] == "expenses/food-and-dining/order-in-delivery"


async def test_receipt_without_known_store_has_no_hint(client, maker, user_auth, acct, data_dir):
    llm = llm_for(total="450.00", items=[{"name": "X", "total": "450"}], store="Unknown Shop", paths=["bad"])
    task = await run_receipt(client, maker, user_auth, acct, data_dir, llm)
    assert task.parsed_result["items"][0]["category_path"] == "expenses/miscellaneous/other"
    assert "Default category for this store" not in llm.calls[1]["prompt"]


# ------------------------------------------------------------------ round 4: F4 merchant fallback


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Rs 250 debited to VPA swiggy@icici on 05-12-25", "swiggy@icici"),
        ("Rs 250 debited to VPA swiggy@icici SWIGGY on 05-12-25", "SWIGGY"),
        ("debited to VPA zomato@hdfcbank (UPI Ref 1)", "zomato@hdfcbank"),
        ("ICICI Bank Acct XX1234 debited Rs 5. Info: UPI-MORE RETAIL-123. Avl Bal 10", "UPI-MORE RETAIL-123"),
        ("Spent Rs 899 using Card XX1234 at NETFLIX on 05-12-25.", "NETFLIX"),
        ("Rs 100 spent at Cafe Coffee Day.", "Cafe Coffee Day"),
        ("IMPS Rs 500 sent to RAHUL K on 05-12-25 Ref 1", "RAHUL K"),
        ("Sent Rs 500 to Priya Sharma. Avl Bal 1", "Priya Sharma"),
        ("Rs 100 debited from a/c XX1234", None),
        ("", None),
    ],
)
def test_extract_merchant_table(text, expected):
    from app.ai.parsing import extract_merchant

    assert extract_merchant(text) == expected


def test_extract_merchant_is_linear():
    import time

    from app.ai.parsing import extract_merchant

    for text in ["to " * 5000, "at " + "A" * 5000, "to VPA " + "x" * 5000, "Info:" * 5000, "at A" + " " * 5000,
                 "to X" + "a " * 3000, " " * 6000 + "at", "at " + "Aa " * 3000]:
        start = time.perf_counter()
        extract_merchant(text)
        assert time.perf_counter() - start < 0.05, text[:20]


@pytest.mark.parametrize(
    "llm_merchant,subject,expected",
    [
        (None, None, "NETFLIX"),
        ("State Bank of India", None, "NETFLIX"),
        ("HDFC Bank", None, "NETFLIX"),
        ("Kotak Bank Alert: Cash withdrawal", "Kotak Bank Alert: Cash withdrawal", "NETFLIX"),
        ("Zomato", "Alert", "Zomato"),
    ],
)
def test_resolve_merchant(llm_merchant, subject, expected):
    from app.ai.parsing import resolve_merchant

    assert resolve_merchant(llm_merchant, "Spent Rs 899 at NETFLIX on 05-12-25", subject) == expected
    assert resolve_merchant("State Bank of India", "nothing useful here", None) is None


async def test_bank_name_merchant_is_replaced_in_the_transaction(maker, user_auth, acct):
    llm = MockProvider({"Subject:": {"amount": "250", "type": "debit", "last_four_digits": "1234",
                                     "merchant": "State Bank of India", "date": "2025-12-05"}})
    await add_task(maker, uid(user_auth), type_="email", body="Rs 250 sent to RAHUL K on 05-12-25 Ref 1")
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert tx.description == "RAHUL K"


# ------------------------------------------------------------------ round 5

FOOTER_SMS_1 = "Rs.500.00 debited from A/c XX1234 on 05-12-25 to VPA swiggy@icici. Never share OTP with anyone -HDFC"
FOOTER_SMS_2 = "INR 1,200 spent on ICICI Card XX1234 at AMAZON on 05-Dec-25. Do not share your OTP, CVV."


@pytest.mark.parametrize("kind", ["sms", "email"])
@pytest.mark.parametrize("text", [FOOTER_SMS_1, FOOTER_SMS_2])
async def test_security_footer_is_not_an_otp_message(maker, user_auth, acct, kind, text):
    llm = MockProvider()
    task_id = await add_task(maker, uid(user_auth), type_=kind, body=text)
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, task_id)
    assert "dismissed" not in task.parsed_result
    assert task.linked_transaction_id is not None
    (tx,) = await all_txns(maker)
    assert tx.status in ("confirmed", "pending_review")


async def test_regex_alert_with_footer_is_confirmed_and_never_an_otp(maker, user_auth, acct):
    llm = MockProvider()
    await add_task(maker, uid(user_auth), body=FOOTER_SMS_1)
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert tx.status == "confirmed" and tx.total_amount == D("500.00") and llm.calls == []


def test_is_otp_message_table():
    from app.ai.service import is_otp_message as f

    assert f("482913 is your One Time Password for the online transaction at FLIPKART")
    assert f("OTP: 482913") and f("OTP is 482913") and f("Your verification code is 99120")
    assert not f("Never share OTP with anyone")
    assert not f("Rs 5 debited. 482913 is your OTP")  # a movement verb: normal pipeline
    assert not f("Do not share your OTP, CVV.")
    assert not f("Your OTP will be sent shortly")
    assert not f("Order 123456 confirmed")
    # helpline numbers next to a footer are not an OTP statement
    assert not f("Do not share OTP with anyone; helpline 1800 123 1234")
    assert not f("Never share OTP. Call 1800 258 6161")
    assert not f("INR 500 deducted for UPI. OTP is never asked, 1800 123 1234")
    assert f("482913 is your One Time Password for the online transaction at FLIPKART on your HDFC Bank Card ending 1234")
    # any currency amount keeps it out of the no-LLM dismiss
    assert not f("482913 is your One Time Password for the online transaction of Rs. 4,999.00 at FLIPKART")
    assert not f("OTP: 482913 for INR 500") and not f("OTP: 482913 for \u20b9 99")
    assert not f("Rs 1,499 used on Card XX1234 at CROMA. Your OTP is 4821 for disputes")
    assert not f("Order of Rs 899 placed with card XX1234. Delivery OTP: 482913")
    assert f("OTP: 774411 for login")


def test_otp_patterns_are_linear():
    import time

    from app.ai.service import is_otp_message

    for text in ["otp " * 5000, "1234 " * 5000, "12345 otp " * 2000, "OTP" + " " * 6000 + "1", "x" * 8000, "otp" + "a" * 5000]:
        start = time.perf_counter()
        is_otp_message(text)
        assert time.perf_counter() - start < 0.05, text[:12]


async def test_misc_other_history_does_not_shadow_rules(client, maker, user_auth, acct):
    await make_confirmed(client, user_auth["headers"], acct, "expenses/miscellaneous/other", "Swiggy")
    llm = MockProvider()
    task_id = await add_task(maker, uid(user_auth))  # swiggy rule
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, task_id)
    assert task.parsed_result["category_source"] == "rule"
    tx = next(t for t in await all_txns(maker) if t.ai_source == "sms")
    assert await comp_path(maker, tx) == "expenses/food-and-dining/order-in-delivery"


async def test_history_prefers_user_booked_rows(client, maker, session, user_auth, acct):
    from sqlalchemy import text

    from app.ai.merchant_rules import history_category

    h = user_auth["headers"]
    manual = await make_confirmed(client, h, acct, "expenses/food-and-dining/dining-out", "Zorbaz")
    ai = await make_confirmed(client, h, acct, "expenses/essentials/groceries", "Zorbaz")
    async with maker() as s:  # the AI-booked one is newer
        await s.execute(text("UPDATE transactions SET ai_source='sms', date=date + interval '5 days' WHERE id=:i"), {"i": ai})
        await s.commit()
    leaves = await leaves_of(session, user_auth)
    assert await history_category(session, uid(user_auth), "Zorbaz", leaves) == "expenses/food-and-dining/dining-out"
    # a newer user row in the fallback category is skipped, scanning continues
    await make_confirmed(client, h, acct, "expenses/miscellaneous/other", "Zorbaz")
    assert await history_category(session, uid(user_auth), "Zorbaz", leaves) == "expenses/food-and-dining/dining-out"
    async with maker() as s:
        await s.execute(text("UPDATE transactions SET status='pending_review' WHERE id=:i"), {"i": manual})
        await s.commit()
    assert await history_category(session, uid(user_auth), "Zorbaz", leaves) == "expenses/essentials/groceries"


async def test_store_default_ignores_fallback_history(client, session, user_auth, acct):
    from app.ai.categorizer import store_default_category

    await make_confirmed(client, user_auth["headers"], acct, "expenses/miscellaneous/other", "Zomato")
    leaves = await leaves_of(session, user_auth)
    assert await store_default_category(session, uid(user_auth), leaves, "Zomato") == "expenses/food-and-dining/order-in-delivery"


async def test_database_errors_propagate_from_categoriser(session, user_auth, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    from app.ai import categorizer

    async def boom(*a, **k):
        raise SQLAlchemyError("db down")

    monkeypatch.setattr(categorizer, "known_category", boom)
    leaves = await leaves_of(session, user_auth)
    with pytest.raises(SQLAlchemyError):
        await categorizer.categorize_message(session, MockProvider(), uid(user_auth), leaves, "debit", "X", "x")


async def test_rules_use_merchant_not_footer_text(maker, user_auth, acct):
    llm = MockProvider({"Subject:": {"amount": "250", "type": "debit", "last_four_digits": "1234",
                                     "merchant": "MORE RETAIL", "date": "2025-12-05"}})
    body = "Thanks for shopping. Watch Prime Video. Visit our hospital partners."
    task_id = await add_task(maker, uid(user_auth), type_="email", body=body)
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, task_id)
    assert task.parsed_result["category_source"] == "rule"
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "expenses/essentials/groceries"


def test_description_is_used_only_without_a_merchant():
    from app.ai.merchant_rules import rule_category

    leaves = {"expenses/lifestyle/subscriptions": 1, "expenses/essentials/groceries": 1}
    # merchant given but unmatched: the description (footer) must not decide
    import asyncio

    from app.ai import merchant_rules

    async def go(merchant):
        return await merchant_rules.known_category(None, None, leaves, merchant, "Watch Prime Video")

    # history needs a session only when a merchant key exists; with none it is skipped
    assert asyncio.run(go(None)) == ("expenses/lifestyle/subscriptions", "rule")


# ------------------------------------------------------------------ G6 abstain and non-spend rules

IMPS = "Rs 500 sent via IMPS to RAHUL K on 05-12-25 Ref 1"


@pytest.mark.parametrize(
    "merchant,description,expected",
    [
        ("ATM KOTAK MG ROAD", "x", "cash"),
        (None, "Cash withdrawal of Rs 5000 at ATM", "cash"),
        (None, "Rs 5000 withdrawn from your account at the ATM", "cash"),
        ("Swiggy", "ATM cash withdrawal", "cash"),  # merchant OR description
        ("CROMA", "Never share your ATM PIN", None),  # bare "atm" in free text is not cash
        ("CROMA", "ATM WDL Rs 500", "cash"),
        ("ATM", None, "cash"),
        ("Amazon Pay India Private", IMPS, "marketplace"),
        ("AMAZON", "x", "marketplace"),
        ("Flipkart Internet", "x", "marketplace"),
        ("VPA meesho@axl", "x", "marketplace"),
        (None, "Spent at Snapdeal on card", "marketplace"),
        ("Tata CLiQ", "x", "marketplace"),
        ("Swiggy", "Amazon Pay offers", None),  # description ignored when a merchant exists
        ("Amazonia Foods", "x", None),  # token boundary
        ("ATM MG ROAD", None, "cash"),
        ("RAHUL K", IMPS, None),  # people are the LLM's job (answers none), not a rule
        ("BURGER KING", "UPI txn to BURGER KING", None),
        ("INDIAN OIL", IMPS, None),
        ("SWIGGY", IMPS, None),
        ("Batman Stores", "bought batmans", None),
        (None, None, None),
    ],
)
def test_non_spend_rules_table(merchant, description, expected):
    from app.ai.merchant_rules import non_spend_reason

    assert non_spend_reason(merchant, description) == expected


def test_atm_rule_is_linear():
    import time

    from app.ai.merchant_rules import non_spend_reason

    for merchant, description in [
        ("A " * 5000, IMPS), ("x" * 8000, IMPS), (None, "withdrawn " * 3000),
        (None, "withdrawn " + "a" * 8000), ("ATM" * 3000, ""), ("atm " * 3000, "withdrawn atm " * 1000),
    ]:
        start = time.perf_counter()
        non_spend_reason(merchant, description)
        assert time.perf_counter() - start < 0.05


async def test_atm_goes_straight_to_fallback_without_llm(maker, user_auth, acct):
    llm = MockProvider({"Message:": {"amount": "500", "type": "debit", "last_four_digits": "1234",
                                     "merchant": "ATM MG ROAD", "date": "2025-12-05"}})
    task_id = await add_task(maker, uid(user_auth), body="Rs 500 debited")
    await run_once(maker, "w1", llm)
    assert len(llm.calls) == 1  # the extraction call only, no categorisation call
    assert (await reload_task(maker, task_id)).parsed_result["category_source"] == "rule"
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "expenses/miscellaneous/other"


@pytest.mark.parametrize("merchant", ["BURGER KING", "Pizza Hut", "INDIAN OIL", "CHAI POINT", "Third Wave Coffee", "DOMINOS PIZZA"])
async def test_brand_named_like_a_person_reaches_the_llm_stage(maker, user_auth, acct, merchant):
    llm = MockProvider({"Message:": {"amount": "500", "type": "debit", "last_four_digits": "1234",
                                     "merchant": merchant, "date": "2025-12-05"},
                        G1: {"group": "Food & Dining"}, G2: {"category": "expenses/food-and-dining/dining-out"}})
    task_id = await add_task(maker, uid(user_auth), body=f"UPI txn to {merchant}")
    await run_once(maker, "w1", llm)
    assert any(G1 in c["prompt"] for c in llm.calls)  # stage 1 ran: no rule swallowed it
    assert (await reload_task(maker, task_id)).parsed_result["category_source"] == "llm"


@pytest.mark.parametrize("none_word", ["none", "None", " NONE "])
async def test_none_at_stage_1_abstains(maker, user_auth, acct, none_word):
    llm = MockProvider({G1: {"group": none_word}})
    task_id = await add_task(maker, uid(user_auth), body=ZORBA)
    await run_once(maker, "w1", llm)
    assert (await reload_task(maker, task_id)).parsed_result["category_source"] == "llm_abstain"
    assert len(llm.calls) == 1  # stage 2 never runs
    assert "general marketplace" in llm.calls[0]["prompt"] and "answer none" in llm.calls[0]["prompt"]
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "expenses/miscellaneous/other"


async def test_none_at_stage_2_abstains(maker, user_auth, acct):
    llm = MockProvider({G1: {"group": "Essentials"}, G2: {"category": "none"}})
    task_id = await add_task(maker, uid(user_auth), body=ZORBA)
    await run_once(maker, "w1", llm)
    assert (await reload_task(maker, task_id)).parsed_result["category_source"] == "llm_abstain"
    assert "or none" in llm.calls[1]["prompt"]
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "expenses/miscellaneous/other"


# ------------------------------------------------------------------ round 6: strict OTP statement

HELPLINE_SMS = "INR 500 deducted from A/c XX1234 for UPI to Ravi. Do not share OTP with anyone; helpline 1800 123 1234"
UNPARSABLE_FOOTER = "Your card was used for a purchase at some shop. Never share OTP. Call 1800 258 6161"


@pytest.mark.parametrize("kind", ["sms", "email"])
@pytest.mark.parametrize("text", [HELPLINE_SMS, UNPARSABLE_FOOTER])
async def test_helpline_footers_never_dismiss_a_transaction(maker, user_auth, acct, kind, text):
    llm = MockProvider()
    task_id = await add_task(maker, uid(user_auth), type_=kind, body=text)
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, task_id)
    assert "dismissed" not in task.parsed_result and task.linked_transaction_id is not None
    assert len(llm.calls) >= 1  # it went through the normal pipeline


# ------------------------------------------------------------------ H4 marketplace and fashion rules


async def test_amazon_pay_goes_to_fallback_without_llm(maker, user_auth, acct):
    llm = MockProvider({"Message:": {"amount": "500", "type": "debit", "last_four_digits": "1234",
                                     "merchant": "Amazon Pay India Private", "date": "2025-12-05"}})
    task_id = await add_task(maker, uid(user_auth), body="Rs 500 debited")
    await run_once(maker, "w1", llm)
    assert len(llm.calls) == 1  # extraction only
    assert (await reload_task(maker, task_id)).parsed_result["category_source"] == "rule"
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "expenses/miscellaneous/other"


def test_specific_rules_beat_marketplace_and_need_the_leaf():
    from app.ai.merchant_rules import non_spend_reason, rule_category

    leaves = {p: 1 for p in ("expenses/essentials/groceries", "expenses/lifestyle/clothing-and-accessories",
                             "expenses/lifestyle/personal-care")}
    assert rule_category(leaves, "jiomart") == "expenses/essentials/groceries"
    assert rule_category(leaves, "jiomart marketplace") == "expenses/essentials/groceries"
    assert rule_category(leaves, "myntra designs") == "expenses/lifestyle/clothing-and-accessories"
    assert rule_category(leaves, "ajio") == "expenses/lifestyle/clothing-and-accessories"
    assert rule_category(leaves, "nykaa fashion") == "expenses/lifestyle/clothing-and-accessories"
    assert rule_category(leaves, "nykaa") == "expenses/lifestyle/personal-care"
    assert rule_category({"expenses/essentials/groceries": 1}, "myntra") is None  # user lacks the leaf
    assert non_spend_reason("jiomart", None) is None


async def test_jiomart_and_myntra_rules_in_the_pipeline(maker, user_auth, acct):
    for merchant, path in [("JioMart", "expenses/essentials/groceries"), ("Myntra Designs", "expenses/lifestyle/clothing-and-accessories")]:
        llm = MockProvider({"Message:": {"amount": "500", "type": "debit", "last_four_digits": "1234",
                                         "merchant": merchant, "date": "2025-12-05"}})
        task_id = await add_task(maker, uid(user_auth), body="Rs 500 debited")
        await run_once(maker, "w1", llm)
        assert len(llm.calls) == 1
        task = await reload_task(maker, task_id)
        assert task.parsed_result["category_source"] == "rule"
        tx = next(t for t in await all_txns(maker) if t.ai_task_id == task_id)
        assert await comp_path(maker, tx) == path


# ------------------------------------------------------------------ round 7: amount guard, ATM, precedence

AMOUNT_OTP_PROBES = [
    "Rs 1,499 used on Card XX1234 at CROMA on 05-12-25. Your OTP is 4821 for disputes",
    "Order of Rs 899 placed with card XX1234. Delivery OTP: 482913",
    "482913 is your One Time Password for the online transaction of Rs. 4,999.00 at FLIPKART on your HDFC Bank Card ending 1234",
]


@pytest.mark.parametrize("kind", ["sms", "email"])
@pytest.mark.parametrize("text", AMOUNT_OTP_PROBES)
async def test_otp_with_an_amount_goes_through_the_pipeline(maker, user_auth, acct, kind, text):
    llm = MockProvider()
    task_id = await add_task(maker, uid(user_auth), type_=kind, body=text)
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, task_id)
    assert len(llm.calls) >= 1  # cost: one LLM call, no deterministic dismiss
    assert "dismissed" not in task.parsed_result and task.linked_transaction_id is not None
    (tx,) = await all_txns(maker)
    assert tx.status == "pending_review"


async def test_amount_otp_mail_is_dismissed_only_if_model_false_and_nothing_to_book(maker, user_auth, acct):
    text = AMOUNT_OTP_PROBES[2]
    # model false, amount and account present: pending in Review, not dismissed
    llm = MockProvider({"Subject:": {"is_transaction": False, "amount": "4999", "type": "debit", "last_four_digits": "1234"}})
    task_id = await add_task(maker, uid(user_auth), type_="email", body=text)
    await run_once(maker, "w1", llm)
    task = await reload_task(maker, task_id)
    assert task.parsed_result["model_said_not_transaction"] is True and "dismissed" not in task.parsed_result
    # model false and no matching account: dismissed
    llm = MockProvider({"Subject:": {"is_transaction": False, "amount": "4999", "type": "debit", "last_four_digits": "9999"}})
    task_id = await add_task(maker, uid(user_auth), type_="email", body=text)
    await run_once(maker, "w1", llm)
    assert (await reload_task(maker, task_id)).parsed_result["dismissed"] is True


async def test_amount_free_otp_is_still_dismissed_with_zero_llm_calls(maker, user_auth, acct):
    llm = MockProvider()
    task_id = await add_task(maker, uid(user_auth), body="OTP: 774411 for login")
    await run_once(maker, "w1", llm)
    assert llm.calls == [] and (await reload_task(maker, task_id)).parsed_result["dismissed"] is True


def test_amount_pattern_is_linear():
    import time

    from app.ai.service import _AMOUNT

    for text in ["rs" + " " * 8000, "rs " * 3000, "inr" * 3000, "\u20b9" * 5000, "rs 1" + "," * 8000]:
        start = time.perf_counter()
        _AMOUNT.search(text)
        assert time.perf_counter() - start < 0.05


def test_rule_precedence_stops_at_first_keyword():
    from app.ai.merchant_rules import rule_category

    no_clothing = {"expenses/lifestyle/personal-care": 1, "expenses/lifestyle/subscriptions": 1}
    assert rule_category(no_clothing, "nykaa fashion") is None  # not personal-care
    assert rule_category(no_clothing, "nykaa") == "expenses/lifestyle/personal-care"
    assert rule_category(no_clothing, "AMAZON PRIME") == "expenses/lifestyle/subscriptions"
    assert rule_category(no_clothing, "amazon prime video") == "expenses/lifestyle/subscriptions"
    assert rule_category(no_clothing, "amazon") is None


async def test_amazon_prime_is_subscriptions_but_amazon_is_marketplace(maker, user_auth, acct):
    for merchant, path, source in [("AMAZON PRIME", "expenses/lifestyle/subscriptions", "rule"),
                                   ("Amazon Seller", "expenses/miscellaneous/other", "rule")]:
        llm = MockProvider({"Message:": {"amount": "500", "type": "debit", "last_four_digits": "1234",
                                         "merchant": merchant, "date": "2025-12-05"}})
        task_id = await add_task(maker, uid(user_auth), body="Rs 500 debited")
        await run_once(maker, "w1", llm)
        assert len(llm.calls) == 1
        assert (await reload_task(maker, task_id)).parsed_result["category_source"] == source
        tx = next(t for t in await all_txns(maker) if t.ai_task_id == task_id)
        assert await comp_path(maker, tx) == path
