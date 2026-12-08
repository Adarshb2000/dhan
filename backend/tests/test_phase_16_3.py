"""Phase 16.3 - PDF bank statements: tables, locked files, pages read by the model, scanned pages."""

import asyncio
import datetime
import io
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Table, TableStyle
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import undefer

from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.worker_main import run_once
from app.config import settings
from app.models import AITask, StatementImport, Transaction
from app.statements import pages as model_pages
from app.statements import pdf
from tests import test_release_prep as release_prep
from tests.pdf_fixtures import blank_pdf, encrypt

HEADER = ["Date", "Narration", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"]
PAGE_ONE = [
    ["01/03/2026", "UPI-SWIGGY-swiggy@icici-430211111111-Order", "450.00", "", "9,550.00"],
    ["02/03/2026", "NEFT CR-ACME CORP-SALARY", "", "50,000.00", "59,550.00"],
    ["03/03/2026", "ATM CASH WITHDRAWAL SOME LONG", "2,000.00", "", "57,550.00"],
    ["", "BRANCH NAME CONTINUED", "", "", ""],
]
PAGE_TWO = [["05/03/2026", "UPI-BIGBASKET-bigbasket@axis-430611111111", "1,200.50", "", "56,349.50"]]


@pytest.fixture(autouse=True)
def storage(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())
    return tmp_path


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


def table_pdf(pages: list[list[list[str]]], header=HEADER) -> bytes:
    """A statement with a ruled table per page and the header repeated on every page."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4)
    story = [Paragraph("Account statement")]
    for index, rows in enumerate(pages):
        if index:
            story.append(PageBreak())
        table = Table([header, *rows])
        table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black), ("FONTSIZE", (0, 0), (-1, -1), 7)]))
        story.append(table)
    doc.build(story)
    return buf.getvalue()


def prose_pdf(*page_texts: str) -> bytes:
    """Pages of plain text lines, no table."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4)
    story = []
    for index, text in enumerate(page_texts):
        if index:
            story.append(PageBreak())
        for line in text.split("\n"):
            story.append(Paragraph(line))
    doc.build(story)
    return buf.getvalue()


NO_TABLE_TEXT = "Statement of account\n05/03/2026 UPI-ZOMATO-order 350.00 debit\n06/03/2026 NEFT CR-REFUND 100.00 credit"
MODEL_ROWS = {
    "rows": [
        {"date": "2026-03-05", "description": "UPI-ZOMATO-order", "reference": None, "amount": 350, "direction": "debit", "balance": 9000},
        {"date": "2026-03-06", "description": "NEFT CR-REFUND", "reference": "R1", "amount": "100.00", "direction": "credit", "balance": None},
        {"date": "not a date", "description": "bad", "amount": 5, "direction": "debit"},
        {"date": "2026-03-07", "description": "bad amount", "amount": "abc", "direction": "debit"},
    ]
}


async def make_account(client, headers, name="HDFC Savings"):
    resp = await client.post("/accounts", json={"name": name, "type": "bank", "currency": "INR", "bank_name": "HDFC"}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def upload(client, headers, account_id, content, filename="stmt.pdf"):
    return await client.post(
        "/statements/imports", data={"account_id": str(account_id)}, files={"file": (filename, content)}, headers=headers
    )


async def upload_ok(client, headers, account_id, content, filename="stmt.pdf"):
    resp = await upload(client, headers, account_id, content, filename)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def other_headers(client):
    resp = await client.post(
        "/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"}
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def import_row(maker, import_id) -> StatementImport:
    async with maker() as s:
        return (
            await s.execute(
                select(StatementImport).where(StatementImport.id == uuid.UUID(import_id)).options(undefer(StatementImport.rows))
            )
        ).scalar_one()


async def page_tasks(maker, import_id) -> list[AITask]:
    async with maker() as s:
        return list(
            (
                await s.execute(
                    select(AITask).where(AITask.statement_import_id == uuid.UUID(import_id)).order_by(AITask.created_at, AITask.id)
                )
            ).scalars()
        )


async def drain(maker, llm, ocr=None):
    ocr = ocr or MockOCRProvider("")
    while await run_once(maker, "w1", llm, ocr):
        pass


def stored_files(root: Path) -> list[Path]:
    return [p for p in (root / "receipts").rglob("*.pdf")] if (root / "receipts").exists() else []


async def get_import(client, headers, import_id):
    resp = await client.get(f"/statements/imports/{import_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- tables -----------------------------------------------------------------------------------------------------


def test_tables_join_across_pages_drop_the_repeated_header_and_merge_wrapped_rows(tmp_path):
    path = tmp_path / "s.pdf"
    path.write_bytes(table_pdf([PAGE_ONE, PAGE_TWO]))
    read = pdf.read_pdf(str(path), [("empty", "")])
    assert not read.locked and len(read.pages) == 2
    plan = pdf.plan(read.pages, "credit")
    assert plan.model_pages == []
    header_rows = [r for r in plan.cells if r[:2] == ["Date", "Narration"]]
    assert len(header_rows) == 1  # the page-2 header is gone
    usable = [r for r in plan.rows if r["skip"] is None]
    assert [r["amount"] for r in usable] == ["450.00", "50000.00", "2000.00", "1200.50"]
    assert [r["direction"] for r in usable] == ["debit", "credit", "debit", "debit"]
    assert "ATM CASH WITHDRAWAL SOME LONG BRANCH NAME CONTINUED" in [r["description"] for r in usable]
    assert not any(r["skip"] == "Repeated header row" for r in plan.rows)


def test_a_page_with_a_table_the_columns_do_not_match_goes_to_the_model():
    pages = [
        pdf.Page(1, "x", [HEADER, *PAGE_ONE[:2]]),
        pdf.Page(2, "05/03/2026 something 10.00", [["foo", "bar"], ["a", "b"]]),
        pdf.Page(3, "Terms and conditions apply. No dates here.", []),
    ]
    plan = pdf.plan(pages, "credit")
    assert [(m.number, m.text) for m in plan.model_pages] == [(2, "05/03/2026 something 10.00")]


async def test_text_pdf_import_through_the_api(client, user_auth, storage):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], table_pdf([PAGE_ONE, PAGE_TWO]))
    assert data["file_type"] == "pdf" and data["status"] == "pending_review" and data["pages"] is None
    assert data["counts"] == {"new": 4, "duplicate": 0, "skipped": 0}
    assert all(r["low_confidence"] is False for r in data["preview"])
    assert len(stored_files(storage)) == 1
    done = await client.post(f"/statements/imports/{data['id']}/apply", headers=h)
    assert done.status_code == 200 and done.json()["added"] == 4
    assert stored_files(storage) == []  # deleted on apply


async def test_pdf_upload_validation(client, user_auth, storage):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    assert (await upload(client, h, acct["id"], b"not a pdf at all", "a.pdf")).status_code == 422
    assert (await upload(client, h, acct["id"], b"%PDF-1.4 garbage", "a.pdf")).status_code == 422
    assert stored_files(storage) == []
    assert (await upload(client, h, acct["id"], b"x", "a.doc")).status_code == 415


async def test_more_than_fifty_pages_is_rejected(client, user_auth, storage, monkeypatch):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    monkeypatch.setattr(pdf, "MAX_PAGES", 1)
    resp = await upload(client, h, acct["id"], table_pdf([PAGE_ONE, PAGE_TWO]))
    assert resp.status_code == 422 and "pages" in resp.json()["detail"]
    assert stored_files(storage) == []


# --- locked PDFs ------------------------------------------------------------------------------------------------


async def test_a_saved_password_opens_an_encrypted_statement(client, user_auth, storage):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    r = await client.post("/secrets", json={"kind": "pdf_password", "label": "bank", "value": "hunter22pw"}, headers=h)
    assert r.status_code == 201, r.text
    data = await upload_ok(client, h, acct["id"], encrypt(table_pdf([PAGE_ONE, PAGE_TWO]), "hunter22pw"))
    assert data["status"] == "pending_review" and data["counts"]["new"] == 4
    (stored,) = stored_files(storage)
    assert b"/Encrypt" not in stored.read_bytes()  # an unprotected copy; the original is gone


async def test_a_locked_statement_waits_unlocks_and_is_discarded(client, user_auth, storage):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], encrypt(table_pdf([PAGE_ONE, PAGE_TWO]), "s3cret-pw"))
    assert data["status"] == "needs_password" and data["preview"] == [] and "locked" in data["message"]
    assert len(stored_files(storage)) == 1
    apply_resp = await client.post(f"/statements/imports/{data['id']}/apply", headers=h)
    assert apply_resp.status_code == 409

    locked = (await client.get("/documents/locked", headers=h)).json()
    assert [(i["kind"], i["id"], i["title"], i["source"]) for i in locked] == [("statement_import", data["id"], "stmt.pdf", "upload")]
    assert "file_path" not in str(locked)

    url = f"/documents/locked/statement_import/{data['id']}/unlock"
    wrong = await client.post(url, json={"password": "nope", "remember": False}, headers=h)
    assert wrong.status_code == 422 and wrong.json()["detail"] == "Wrong password" and "nope" not in wrong.text
    ok = await client.post(url, json={"password": "s3cret-pw", "remember": True}, headers=h)
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"kind": "statement_import", "id": data["id"], "status": "pending_review", "remembered": True, "also_unlocked": 0}
    assert "s3cret-pw" not in ok.text
    assert (await client.get("/documents/locked", headers=h)).json() == []
    (stored,) = stored_files(storage)
    assert b"/Encrypt" not in stored.read_bytes()
    view = await get_import(client, h, data["id"])
    assert view["status"] == "pending_review" and view["counts"]["new"] == 4
    # the password was remembered: the next encrypted upload opens by itself
    second = await upload_ok(client, h, acct["id"], encrypt(table_pdf([PAGE_TWO]), "s3cret-pw"))
    assert second["status"] == "pending_review"

    third = await upload_ok(client, h, acct["id"], encrypt(table_pdf([PAGE_ONE]), "other-pw-1"))
    assert third["status"] == "needs_password"
    n_before = len(stored_files(storage))
    gone = await client.post(f"/documents/locked/statement_import/{third['id']}/discard", headers=h)
    assert gone.status_code == 200
    assert len(stored_files(storage)) == n_before - 1
    assert (await get_import(client, h, third["id"]))["status"] == "discarded"
    assert (await client.get("/documents/locked", headers=h)).json() == []


async def test_wrong_passwords_share_the_hourly_limit(client, user_auth, storage):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], encrypt(table_pdf([PAGE_ONE]), "s3cret-pw"))
    url = f"/documents/locked/statement_import/{data['id']}/unlock"
    for _ in range(10):
        assert (await client.post(url, json={"password": "bad", "remember": False}, headers=h)).status_code == 422
    limited = await client.post(url, json={"password": "s3cret-pw", "remember": False}, headers=h)
    assert limited.status_code == 429


async def test_saving_a_secret_opens_waiting_statement_imports(client, user_auth, storage):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], encrypt(table_pdf([PAGE_ONE, PAGE_TWO]), "later-pw-9"))
    assert data["status"] == "needs_password"
    r = await client.post("/secrets", json={"kind": "pdf_password", "label": "bank", "value": "later-pw-9"}, headers=h)
    assert r.status_code == 201 and r.json()["unlocked_documents"] == 1
    view = await get_import(client, h, data["id"])
    assert view["status"] == "pending_review" and view["counts"]["new"] == 4
    assert (await client.get("/documents/locked", headers=h)).json() == []


async def test_locked_statements_are_private_to_their_owner(client, user_auth, storage):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], encrypt(table_pdf([PAGE_ONE]), "s3cret-pw"))
    bob = await other_headers(client)
    assert (await client.get("/documents/locked", headers=bob)).json() == []
    url = f"/documents/locked/statement_import/{data['id']}/unlock"
    assert (await client.post(url, json={"password": "s3cret-pw", "remember": False}, headers=bob)).status_code == 404
    assert (await client.post(f"/documents/locked/statement_import/{data['id']}/discard", headers=bob)).status_code == 404
    assert (await client.get(f"/statements/imports/{data['id']}", headers=bob)).status_code == 404


# --- pages read by the model ------------------------------------------------------------------------------------


def model_llm(answer=MODEL_ROWS):
    return MockProvider({"Page text:": answer})


async def test_a_page_without_a_table_is_read_by_the_model(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    # a PDF with a table page and a text-only page
    both = await upload_ok(client, h, acct["id"], _mixed_pdf())
    assert both["status"] == "processing" and both["pages"] == {"total": 1, "done": 0, "failed": 0}
    assert both["counts"]["new"] == 2
    (task,) = await page_tasks(maker, both["id"])
    assert task.type == "statement_page" and task.status == "queued" and "ZOMATO" in task.raw_input
    assert task.parsed_result["page"] == 2

    # still processing: apply is refused
    assert (await client.post(f"/statements/imports/{both['id']}/apply", headers=h)).status_code == 409

    llm = model_llm()
    await drain(maker, llm)
    (task,) = await page_tasks(maker, both["id"])
    assert task.status == "completed" and task.raw_input is None  # the page text is erased
    view = await get_import(client, h, both["id"])
    assert view["status"] == "pending_review" and view["pages"] == {"total": 1, "done": 1, "failed": 0}
    assert view["counts"]["new"] == 4 and view["model_rows"] == 2
    flagged = [r for r in view["preview"] if r["low_confidence"]]
    assert [(r["description"], r["direction"], r["amount"]) for r in flagged] == [
        ("UPI-ZOMATO-order", "debit", "350.00"),
        ("NEFT CR-REFUND", "credit", "100.00"),
    ]
    assert not any(r["low_confidence"] for r in view["preview"] if r["description"].startswith("UPI-SWIGGY"))
    # the processing list shows the page, without its rows
    items = (await client.get("/ai/tasks?type=statement_page", headers=h)).json()
    assert len(items) == 1 and items[0]["summary"] == "Statement page 2: stmt.pdf" and items[0]["outcome"] == "statement"
    assert "rows" not in items[0]["parsed_result"] and "ZOMATO" not in str(items[0])

    applied = await client.post(f"/statements/imports/{both['id']}/apply", headers=h)
    assert applied.status_code == 200 and applied.json()["added"] == 4
    async with maker() as s:
        txs = (await s.execute(select(Transaction).where(Transaction.statement_import_id == uuid.UUID(both["id"])))).scalars().all()
    by_desc = {t.description: t for t in txs}
    assert by_desc["ZOMATO"].ai_confidence is not None and by_desc["ZOMATO"].ai_confidence < 0.9
    assert by_desc["SWIGGY"].ai_confidence is None
    review = (await client.get("/review/pending", headers=h)).json()
    lows = {i["description"]: i["low_confidence"] for i in (review["items"] if isinstance(review, dict) else review) if i["kind"] == "transaction"}
    assert lows["ZOMATO"] is True and lows["SWIGGY"] is False


def _mixed_pdf() -> bytes:
    """Page 1 a ruled table, page 2 plain text lines."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4)
    table = Table([HEADER, *PAGE_ONE[:2]])
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black), ("FONTSIZE", (0, 0), (-1, -1), 7)]))
    story = [table, PageBreak(), *[Paragraph(line) for line in NO_TABLE_TEXT.split("\n")]]
    doc.build(story)
    return buf.getvalue()


async def test_invalid_model_json_fails_the_task_with_a_reason(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], _mixed_pdf())
    await drain(maker, model_llm("this is not json at all"))
    (task,) = await page_tasks(maker, data["id"])
    assert task.status == "failed" and "StatementPageError" in task.error_message
    assert "ZOMATO" not in task.error_message
    items = (await client.get("/ai/tasks?type=statement_page", headers=h)).json()
    assert items[0]["outcome"] == "failed" and items[0]["reason"] == "The model's answer had no list of rows."
    view = await get_import(client, h, data["id"])
    assert view["status"] == "pending_review" and view["pages"]["failed"] == 1
    assert view["counts"]["new"] == 2 and "could not read this page" in view["skipped"][0]["reason"]

    # a retry that works replaces the note with the rows
    retried = await client.post(f"/ai/tasks/{task.id}/retry", headers=h)
    assert retried.status_code == 200, retried.text
    assert (await get_import(client, h, data["id"]))["status"] == "processing"
    await drain(maker, model_llm())
    view = await get_import(client, h, data["id"])
    assert view["status"] == "pending_review" and view["counts"]["new"] == 4
    assert [s["reason"] for s in view["skipped"]] == ["Page 2: 2 rows could not be read"]  # the rows the model gave that were not usable


async def test_model_rows_that_all_fail_validation_fail_the_task():
    with pytest.raises(model_pages.StatementPageError):
        model_pages.validate_rows({"rows": [{"date": "x", "amount": 1, "direction": "debit"}]}, 1)
    assert model_pages.validate_rows({"rows": []}, 1) == ([], 0)
    rows, dropped = model_pages.validate_rows(MODEL_ROWS, 3)
    assert len(rows) == 2 and dropped == 2
    assert rows[0]["line"] == model_pages.MODEL_LINE_BASE + 30000 and rows[0]["model"] is True and rows[0]["balance"] == "9000.00"
    for bad in ("text", None, {"rows": "no"}, {"other": []}):
        with pytest.raises(model_pages.StatementPageError):
            model_pages.validate_rows(bad, 1)


async def test_the_model_page_cap(client, user_auth, storage, maker, monkeypatch):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    monkeypatch.setattr(pdf, "MAX_MODEL_PAGES", 2)
    content = prose_pdf(NO_TABLE_TEXT, NO_TABLE_TEXT.replace("05/03", "07/03"), NO_TABLE_TEXT.replace("05/03", "08/03"))
    data = await upload_ok(client, h, acct["id"], content)
    assert len(await page_tasks(maker, data["id"])) == 2
    assert data["pages"]["total"] == 2
    await drain(maker, model_llm())
    view = await get_import(client, h, data["id"])
    assert view["status"] == "pending_review"
    assert any("Not read" in s["reason"] for s in view["skipped"])


async def test_a_scanned_page_is_read_with_ocr_then_the_model(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], blank_pdf())
    assert data["status"] == "processing"
    (task,) = await page_tasks(maker, data["id"])
    assert task.raw_input is None
    ocr = MockOCRProvider(NO_TABLE_TEXT)
    llm = model_llm()
    await drain(maker, llm, ocr)
    assert len(ocr.calls) == 1 and "ZOMATO" in llm.calls[0]["prompt"]
    view = await get_import(client, h, data["id"])
    assert view["status"] == "pending_review" and view["model_rows"] == 2
    assert all(r["low_confidence"] for r in view["preview"])


async def test_discarding_stops_the_pages_and_deletes_the_file(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], _mixed_pdf())
    assert len(stored_files(storage)) == 1
    done = await client.post(f"/statements/imports/{data['id']}/discard", headers=h)
    assert done.status_code == 200 and stored_files(storage) == []
    (task,) = await page_tasks(maker, data["id"])
    assert task.raw_input is None
    llm = model_llm()
    await drain(maker, llm)
    assert llm.calls == []  # no model call for a discarded import
    assert (await get_import(client, h, data["id"]))["status"] == "discarded"


async def test_user_isolation_of_the_pdf_flow(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], _mixed_pdf())
    bob = await other_headers(client)
    assert (await client.get(f"/statements/imports/{data['id']}", headers=bob)).status_code == 404
    assert (await client.post(f"/statements/imports/{data['id']}/discard", headers=bob)).status_code == 404
    assert (await client.get("/ai/tasks?type=statement_page", headers=bob)).json() == []


async def test_a_text_only_pdf_with_no_dates_reads_nothing():
    plan = pdf.plan([pdf.Page(1, "hello world", [])], "credit")
    assert plan.model_pages == [] and plan.rows == []


# --- review round 1 ---------------------------------------------------------------------------------------------


def _numbered(start, count, long_names=False):
    out = []
    for i in range(count):
        day = (datetime.date(2026, 4, 1) + datetime.timedelta(days=start + i)).strftime("%d/%m/%y")
        name = f"NEFT CR {400000 + start + i} JOHN DOE TRADERS" if long_names else f"UPI/{400000 + start + i}/MERCHANT{start + i}"
        out.append([day, name, f"0000{start + i}", "" if i % 2 else f"{100 + i}.50", f"{200 + i}.00" if i % 2 else "", "9,999.00"])
    return out


def test_an_unruled_page_with_spaced_narrations_still_gives_every_row(tmp_path):
    head = ["Date", "Narration", "Chq/Ref No", "Withdrawal Amt", "Deposit Amt", "Closing Balance"]
    grid = TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black), ("FONTSIZE", (0, 0), (-1, -1), 7)])
    plain = TableStyle([("FONTSIZE", (0, 0), (-1, -1), 7)])
    first, second, third = _numbered(0, 12), _numbered(20, 12), _numbered(40, 10, long_names=True)
    buf = io.BytesIO()
    story = []
    for rows, style in ((first, grid), (second, grid), (third, plain)):
        story += [Paragraph("Page 1 of 3 Account 50100012345678"), Table([head, *rows], style=style), PageBreak()]
    SimpleDocTemplate(buf, pagesize=A4, topMargin=30, bottomMargin=30).build(story[:-1])
    path = tmp_path / "m.pdf"
    path.write_bytes(buf.getvalue())
    plan = pdf.plan(pdf.read_pdf(str(path), [("empty", "")]).pages, "debit")
    usable = [r for r in plan.rows if r["skip"] is None]
    assert len(usable) == 34 and plan.model_pages == [] and not [r for r in plan.rows if r["skip"]]
    assert sum(1 for r in usable if r["description"].endswith("JOHN DOE TRADERS")) == 10


def test_a_page_whose_table_has_no_usable_row_goes_to_the_model_without_double_counting():
    good = pdf.Page(1, "x", [HEADER, *PAGE_ONE[:2]])
    bad = pdf.Page(2, "05/03/2026 something", [HEADER, ["05/03/2026", "thing", "n/a", "n/a", "n/a"]])
    plan = pdf.plan([good, bad], "credit")
    assert [m.number for m in plan.model_pages] == [2]
    assert not any(r["description"] == "thing" for r in plan.cells for r in [dict(description=r[1] if len(r) > 1 else "")])
    assert [r["amount"] for r in plan.rows if r["skip"] is None] == ["450.00", "50000.00"]


def test_a_page_with_other_columns_is_mapped_by_its_own_header():
    other = ["Txn Date", "Particulars", "Amount", "Balance"]
    pages = [
        pdf.Page(1, "x", [HEADER, *PAGE_ONE[:2]]),
        pdf.Page(2, "x", [other, ["05/03/2026", "UPI-X", "75.00 Dr", "100.00"]]),
    ]
    plan = pdf.plan(pages, "credit")
    usable = [r for r in plan.rows if r["skip"] is None]
    assert [(r["amount"], r["direction"]) for r in usable] == [("450.00", "debit"), ("50000.00", "credit"), ("75.00", "debit")]
    assert plan.model_pages == [] and usable[2]["fixed"] is True


def test_wrapped_rows_do_not_swallow_page_counters():
    rows = [HEADER, PAGE_ONE[0], ["", "Page 1 of 3", "", "", ""], ["", "Account No 12345678", "", "", ""]]
    plan = pdf.plan([pdf.Page(1, "x", rows)], "credit")
    assert [r["description"] for r in plan.rows if r["skip"] is None] == [PAGE_ONE[0][1]]


def test_wrapped_rows_join_across_a_page_break_only_at_the_top_of_the_page():
    top = pdf.plan([pdf.Page(1, "x", [HEADER, PAGE_ONE[0]]), pdf.Page(2, "x", [HEADER, ["", "CONTINUED NARRATION", "", "", ""]])], "credit")
    assert [r["description"] for r in top.rows if r["skip"] is None] == [f"{PAGE_ONE[0][1]} CONTINUED NARRATION"]
    # a stray line in the middle of the second page is not a wrap of the previous page's last row
    mid = pdf.plan(
        [pdf.Page(1, "x", [HEADER, PAGE_ONE[0]]), pdf.Page(2, "x", [HEADER, PAGE_TWO[0], ["", "TAIL", "", "", ""]])], "credit"
    )
    assert [r["description"] for r in mid.rows if r["skip"] is None][-1].endswith("TAIL")  # it wraps the row above it, on its own page


def test_page_text_is_split_on_line_boundaries():
    lines = [f"05/03/2026 line {i} " + "x" * 90 for i in range(100)]
    pieces = model_pages.chunks("\n".join(lines))
    assert len(pieces) > 1 and all(len(p) <= pdf.PAGE_TEXT_LIMIT for p in pieces)
    assert "\n".join(pieces).split("\n") == lines
    assert [len(c) for c in model_pages.chunks("y" * 9000)] == [4000, 4000, 1000]
    assert model_pages.chunks("") == []


async def test_a_long_page_is_read_in_chunks_and_lost_rows_are_reported(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    lines = [f"05/03/2026 UPI-SHOP{i:03d} {'x' * 80} {i + 1}.00 debit" for i in range(120)]
    data = await upload_ok(client, h, acct["id"], prose_pdf(*["\n".join(lines[:60]), "\n".join(lines[60:])]))
    long_text = "\n".join(lines)
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.statement_import_id == uuid.UUID(data["id"])).order_by(AITask.created_at))).scalars().first()
        task.raw_input = long_text  # a page longer than one call can take
        await s.commit()

    calls = []

    class Counting(MockProvider):
        async def generate_json(self, prompt, system="", schema=None):
            calls.append(prompt)
            return {"rows": [{"date": "2026-03-05", "description": f"row {len(calls)}", "amount": 5, "direction": "debit"}, {"date": "bad", "amount": 1, "direction": "debit"}]}

    await drain(maker, Counting())
    assert len(calls) >= 3 and all(len(c.split("Page text:\n")[1]) <= pdf.PAGE_TEXT_LIMIT for c in calls)
    view = await get_import(client, h, data["id"])
    assert view["status"] == "pending_review"
    assert any("rows could not be read" in s["reason"] or s["text"].startswith("Page 1") for s in view["skipped"])
    assert view["model_rows"] >= 3


async def test_two_sessions_collecting_the_same_import_do_it_once(client, user_auth, storage, maker):
    from app.statements import service

    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], _mixed_pdf())
    uid = uuid.UUID(user_auth["user"]["id"])
    # finish the page task without letting the API collect its rows
    while await run_once(maker, "w1", model_llm(), MockOCRProvider("")):
        pass

    async def collect():
        async with maker() as s:
            return (await service.refresh_processing(s, uid, uuid.UUID(data["id"]))).status

    results = await asyncio.gather(collect(), collect(), collect())
    assert results == ["pending_review"] * 3
    row = await import_row(maker, data["id"])
    assert sum(1 for r in row.rows if r.get("model") and r["skip"] is None) == 2


async def test_mapping_is_refused_while_processing_and_keeps_model_rows(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], _mixed_pdf())
    assert data["status"] == "processing"
    put = await client.put(f"/statements/imports/{data['id']}/mapping", json=data["mapping"], headers=h)
    assert put.status_code == 409
    await drain(maker, model_llm())
    view = await get_import(client, h, data["id"])
    kept = await client.put(f"/statements/imports/{data['id']}/mapping", json=view["mapping"], headers=h)
    assert kept.status_code == 200 and kept.json()["model_rows"] == 2


async def test_a_failed_page_reads_in_plain_words(client, user_auth, storage, maker):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    data = await upload_ok(client, h, acct["id"], _mixed_pdf())
    await drain(maker, model_llm("not json"))
    view = await get_import(client, h, data["id"])
    (note,) = view["skipped"]
    assert note["reason"] == "The model could not read this page (invalid output)." and note["text"] == "Page 2"


# --- migration --------------------------------------------------------------------------------------------------


async def test_migration_head_down_one_head_and_base():
    db_url = await release_prep._scratch_db(create=True)
    try:
        for args in (("upgrade", "head"), ("check",), ("downgrade", "0005"), ("upgrade", "head"), ("check",), ("downgrade", "base"), ("upgrade", "head")):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            task_types = {r["v"] for r in await conn.fetch("SELECT unnest(enum_range(NULL::ai_task_type))::text AS v")}
            statuses = {r["v"] for r in await conn.fetch("SELECT unnest(enum_range(NULL::statement_import_status))::text AS v")}
            columns = await conn.fetch(
                "SELECT column_name FROM information_schema.columns WHERE (table_name, column_name) IN "
                "(('ai_tasks', 'statement_import_id'), ('statement_imports', 'file_path'))"
            )
        finally:
            await conn.close()
        assert "statement_page" in task_types and {"needs_password", "processing"} <= statuses and len(columns) == 2
    finally:
        await release_prep._scratch_db(create=False)
