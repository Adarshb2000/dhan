"""Phase 13.3: every locked PDF waits for a password in one place (receipts and statements)."""

import json
import uuid

import pdfplumber
from pathlib import Path

import pytest
from sqlalchemy import select

from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.worker_main import run_once
from app.models import AITask, HoldingImport, Receipt, Transaction, UserSecret
from app.secrets import crypto
from tests.pdf_fixtures import encrypt, text_pdf
from tests.test_phase_12_1 import PW, ingest, make_account, make_mail, mail_on, maker, new_user  # noqa: F401
from tests.test_phase_9_2 import PAN, ZERODHA_STATEMENT, build_pdf, email
from tests.test_receipt_flow import add_receipt, llm_for, task_of

RECEIPT_TEXT = "Fresh Mart\nPaid by card XXXX1234\nTotal 250.00"
OTHER = "other-pass-77"


def shim(u):
    return {"user": {"id": str(u["id"])}, "headers": u["headers"]}


async def locked_receipt(maker, u, data_dir, password=PAN, name="r.pdf"):
    pdf = encrypt(text_pdf(RECEIPT_TEXT), password)
    tid = await add_receipt(maker, u["id"], data_dir, filename=name, content=pdf, ftype="pdf")
    assert await run_once(maker, "w1", llm_for(), MockOCRProvider(RECEIPT_TEXT)) is True
    return tid


async def locked_statement(maker, u, data_dir, password=PAN):
    task = await email(maker, shim(u), data_dir, "Your holdings statement", pdf=encrypt(build_pdf(ZERODHA_STATEMENT), password))
    assert task.parsed_result["unlinked_reason"] == "pdf_locked"


async def receipt_row(maker, tid) -> Receipt:
    async with maker() as s:
        return (await s.execute(select(Receipt).where(Receipt.ai_task_id == tid))).scalar_one()


async def listing(client, u):
    r = await client.get("/documents/locked", headers=u["headers"])
    assert r.status_code == 200, r.text
    return r.json()


def unlock_url(kind, doc_id):
    return f"/documents/locked/{kind}/{doc_id}/unlock"


@pytest.fixture
async def user(client, session):
    return await new_user(client, session)


async def test_locked_receipt_sets_needs_password(user, maker, mail_on):
    tid = await locked_receipt(maker, user, mail_on)
    t = await task_of(maker, tid)
    assert t.status == "completed" and t.parsed_result["unlinked_reason"] == "pdf_locked"
    assert (await receipt_row(maker, tid)).needs_password is True


async def test_list_returns_both_kinds_without_paths(client, user, maker, mail_on):
    tid = await locked_receipt(maker, user, mail_on)
    await locked_statement(maker, user, mail_on)
    items = await listing(client, user)
    assert {i["kind"] for i in items} == {"receipt", "statement"}
    rec = next(i for i in items if i["kind"] == "receipt")
    st = next(i for i in items if i["kind"] == "statement")
    assert rec["id"] == str(tid) and rec["title"] == "orig-name.jpg" and rec["source"] == "upload"
    assert st["title"] == "Your holdings statement" and st["source"] == "mail" and st["sender_domain"] == "mail.zerodha.com"
    blob = json.dumps(items)
    assert str(mail_on) not in blob and "file_path" not in blob and ".pdf" not in blob
    assert all(set(i) == {"kind", "id", "title", "source", "inbox_message_id", "sender_domain", "received_at"} for i in items)
    # newest first
    assert [i["received_at"] for i in items] == sorted((i["received_at"] for i in items), reverse=True)


async def test_other_users_documents_are_invisible(client, session, user, maker, mail_on):
    tid = await locked_receipt(maker, user, mail_on)
    bob = await new_user(client, session, username="bob")
    assert await listing(client, bob) == []
    r = await client.post(unlock_url("receipt", tid), json={"password": PAN, "remember": False}, headers=bob["headers"])
    assert r.status_code == 404
    assert (await client.post(f"/documents/locked/receipt/{tid}/discard", headers=bob["headers"])).status_code == 404


async def test_receipt_unlock_makes_an_open_copy_and_the_worker_books_it(client, user, maker, mail_on):
    await make_account(client, user["headers"])
    tid = await locked_receipt(maker, user, mail_on)
    before = Path((await receipt_row(maker, tid)).file_path)
    r = await client.post(unlock_url("receipt", tid), json={"password": PAN.lower(), "remember": False}, headers=user["headers"])
    assert r.status_code == 200, r.text
    assert r.json() == {"kind": "receipt", "id": str(tid), "status": "queued", "remembered": False, "also_unlocked": 0}
    assert PAN not in r.text
    row = await receipt_row(maker, tid)
    after = Path(row.file_path)
    assert after != before and not before.exists() and after.is_file()
    assert not list(after.parent.glob("*.tmp"))
    assert row.needs_password is False and row.is_password_protected is True and row.password_used == "entered"
    assert b"/Encrypt" not in after.read_bytes()
    with pdfplumber.open(after) as opened:
        assert "Total 250.00" in opened.pages[0].extract_text()
    t = await task_of(maker, tid)
    assert t.status == "queued" and t.parsed_result is None
    assert await listing(client, user) == []

    assert await run_once(maker, "w1", llm_for(), MockOCRProvider(RECEIPT_TEXT)) is True  # read
    assert await run_once(maker, "w1", llm_for(), MockOCRProvider(RECEIPT_TEXT)) is True  # structured
    t = await task_of(maker, tid)
    assert t.status == "completed" and t.linked_transaction_id is not None
    async with maker() as s:
        tx = (await s.execute(select(Transaction).where(Transaction.id == t.linked_transaction_id))).scalar_one()
    assert tx.status == "pending_review"
    row = await receipt_row(maker, tid)
    assert row.is_password_protected is True and row.password_used == "entered" and row.needs_password is False


async def test_wrong_password_is_422_and_shares_the_hourly_limit(client, user, maker, mail_on):
    h = user["headers"]
    tid = await locked_receipt(maker, user, mail_on)
    await locked_statement(maker, user, mail_on)
    (imp,) = (await client.get("/investments/imports?status=needs_password", headers=h)).json()
    for n in range(10):
        kind, doc = ("receipt", tid) if n % 2 == 0 else ("statement", imp["id"])
        r = await client.post(unlock_url(kind, doc), json={"password": "nope", "remember": False}, headers=h)
        assert r.status_code == 422 and r.json()["detail"] == "Wrong password", (n, r.text)
    assert (await receipt_row(maker, tid)).needs_password is True  # still waiting
    r = await client.post(unlock_url("receipt", tid), json={"password": PAN, "remember": False}, headers=h)
    assert r.status_code == 429
    r = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": PAN, "remember": False}, headers=h)
    assert r.status_code == 429  # the old endpoint shares the same gate


async def test_remember_saves_the_right_kind(client, user, maker, mail_on, session):
    h = user["headers"]
    pan_doc = await locked_receipt(maker, user, mail_on, PAN, name="a.pdf")
    pw_doc = await locked_receipt(maker, user, mail_on, OTHER, name="b.pdf")
    ok = await client.post(unlock_url("receipt", pan_doc), json={"password": PAN, "remember": True}, headers=h)
    assert ok.status_code == 200 and ok.json()["remembered"] is True
    ok = await client.post(unlock_url("receipt", pw_doc), json={"password": OTHER, "remember": True}, headers=h)
    assert ok.status_code == 200 and ok.json()["remembered"] is True
    rows = (await session.execute(select(UserSecret).order_by(UserSecret.kind))).scalars().all()
    assert [(r.kind, r.label) for r in rows] == [("pan", "receipt"), ("pdf_password", "receipt")]
    assert {crypto.decrypt(r.ciphertext) for r in rows} == {PAN, OTHER}
    listed = (await client.get("/secrets", headers=h)).json()["items"]
    assert PAN not in json.dumps(listed) and OTHER not in json.dumps(listed)


async def test_remember_off_stores_nothing(client, user, maker, mail_on):
    tid = await locked_receipt(maker, user, mail_on)
    ok = await client.post(unlock_url("receipt", tid), json={"password": PAN, "remember": False}, headers=user["headers"])
    assert ok.status_code == 200 and ok.json()["remembered"] is False
    assert (await client.get("/secrets", headers=user["headers"])).json()["items"] == []


async def test_saving_a_password_opens_waiting_documents(client, user, maker, mail_on):
    h = user["headers"]
    rec = await locked_receipt(maker, user, mail_on, PAN, name="a.pdf")
    await locked_statement(maker, user, mail_on, PAN)
    stay = await locked_receipt(maker, user, mail_on, OTHER, name="c.pdf")
    assert len(await listing(client, user)) == 3
    r = await client.post("/secrets", json={"kind": "pan", "label": "mine", "value": PAN.lower()}, headers=h)
    assert r.status_code == 201, r.text
    assert r.json()["unlocked_documents"] == 2 and PAN not in r.text
    left = await listing(client, user)
    assert [(i["kind"], i["id"]) for i in left] == [("receipt", str(stay))]
    assert (await task_of(maker, rec)).status == "queued"
    assert (await receipt_row(maker, rec)).needs_password is False
    (imp,) = (await client.get("/investments/imports", headers=h)).json()
    assert imp["status"] == "pending_review" and imp["row_count"] == 2
    # the retry did not count as a failure: the limit is untouched
    for _ in range(10):
        assert (await client.post(unlock_url("receipt", stay), json={"password": "x", "remember": False}, headers=h)).status_code == 422


async def test_unlock_with_remember_also_opens_the_others(client, user, maker, mail_on):
    h = user["headers"]
    first = await locked_receipt(maker, user, mail_on, PAN, name="a.pdf")
    second = await locked_receipt(maker, user, mail_on, PAN, name="b.pdf")
    r = await client.post(unlock_url("receipt", first), json={"password": PAN, "remember": True}, headers=h)
    assert r.status_code == 200 and r.json()["also_unlocked"] == 1
    assert (await receipt_row(maker, second)).needs_password is False
    assert await listing(client, user) == []


async def test_discard_deletes_the_file(client, user, maker, mail_on):
    h = user["headers"]
    tid = await locked_receipt(maker, user, mail_on)
    path = Path((await receipt_row(maker, tid)).file_path)
    assert path.is_file()
    r = await client.post(f"/documents/locked/receipt/{tid}/discard", headers=h)
    assert r.status_code == 200 and r.json() == {"kind": "receipt", "id": str(tid)}
    row = await receipt_row(maker, tid)
    assert not path.exists() and row.file_path is None and row.needs_password is False
    assert (await task_of(maker, tid)).parsed_result["dismissed"] is True
    assert await listing(client, user) == []
    assert (await client.get("/review/pending", headers=h)).json() == []
    assert (await client.post(f"/documents/locked/receipt/{tid}/discard", headers=h)).status_code == 404

    await locked_statement(maker, user, mail_on)
    (item,) = await listing(client, user)
    spath = Path(next(iter((await _import_paths(maker)))))
    assert spath.is_file()
    assert (await client.post(f"/documents/locked/statement/{item['id']}/discard", headers=h)).status_code == 200
    assert not spath.exists() and await listing(client, user) == []


async def _import_paths(maker):
    async with maker() as s:
        return [i.file_path for i in (await s.execute(select(HoldingImport))).scalars() if i.file_path]


async def test_locked_receipt_is_not_an_ordinary_review_card(client, user, maker, mail_on):
    h = user["headers"]
    await locked_receipt(maker, user, mail_on)
    assert (await client.get("/review/pending", headers=h)).json() == []
    assert (await client.get("/review/count", headers=h)).json() == {"pending": 0}


async def test_statement_unlock_through_the_new_endpoint(client, user, maker, mail_on):
    await locked_statement(maker, user, mail_on)
    (item,) = await listing(client, user)
    r = await client.post(unlock_url("statement", item["id"]), json={"password": PAN, "remember": False}, headers=user["headers"])
    assert r.status_code == 200 and r.json()["status"] == "pending_review" and r.json()["kind"] == "statement"
    assert await listing(client, user) == []


async def test_inbox_shows_needs_password_for_a_locked_chained_receipt(client, session, maker, mail_on):
    u = await new_user(client, session, username="carol")
    await make_account(client, u["headers"])
    pdf = encrypt(text_pdf(RECEIPT_TEXT), PAN)
    await ingest(maker, u["address"], make_mail(attachments=[("bill.pdf", "application/pdf", pdf)]))
    llm, ocr = MockProvider(), MockOCRProvider(RECEIPT_TEXT)
    while await run_once(maker, "w1", llm, ocr):
        pass
    async with maker() as s:
        locked = (await s.execute(select(Receipt).where(Receipt.needs_password.is_(True)))).scalars().all()
    assert len(locked) == 1
    (item,) = (await client.get("/mail/messages", headers=u["headers"])).json()["items"]
    assert item["summary"] == "Needs a password" and item["outcome"]["needs_password"] is True
    (doc,) = await listing(client, u)
    assert doc["kind"] == "receipt" and doc["source"] == "mail"
    # unlocking clears it
    r = await client.post(unlock_url("receipt", locked[0].ai_task_id), json={"password": PAN, "remember": False}, headers=u["headers"])
    assert r.status_code == 200
    (item,) = (await client.get("/mail/messages", headers=u["headers"])).json()["items"]
    assert item["outcome"]["needs_password"] is False and item["summary"] != "Needs a password"


async def test_locked_receipt_cannot_be_dismissed_or_created_from_review(client, user, maker, mail_on):
    h = user["headers"]
    tid = await locked_receipt(maker, user, mail_on)
    r = await client.post(f"/review/tasks/{tid}/dismiss", headers=h)
    assert r.status_code == 409 and r.json()["detail"] == "Unlock or discard this document under Needs a password"
    acct = (await client.post("/accounts", json={"name": "A", "type": "bank", "opening_balance": "0"}, headers=h)).json()
    r = await client.post(f"/review/tasks/{tid}/create", json={"account_id": acct["id"]}, headers=h)
    assert r.status_code == 409 and "Needs a password" in r.json()["detail"]
    assert (await receipt_row(maker, tid)).needs_password is True


async def locked_statement_mail(client, session, maker, username):
    u = await new_user(client, session, username=username)
    pdf = encrypt(build_pdf(ZERODHA_STATEMENT), PAN)
    raw = make_mail(
        subject="Your holdings statement",
        from_="Zerodha <no-reply@mail.zerodha.com>",
        attachments=[("s.pdf", "application/pdf", pdf)],
    )
    await ingest(maker, u["address"], raw)
    while await run_once(maker, "w1", MockProvider(), MockOCRProvider("x")):
        pass
    return u


async def test_locked_mail_statement_is_not_a_review_card_and_the_chip_says_so(client, session, maker, mail_on):
    u = await locked_statement_mail(client, session, maker, "dave")
    h = u["headers"]
    (doc,) = await listing(client, u)
    assert doc["kind"] == "statement" and doc["source"] == "mail"
    assert (await client.get("/review/pending", headers=h)).json() == []
    assert (await client.get("/review/count", headers=h)).json() == {"pending": 0}
    (item,) = (await client.get("/mail/messages", headers=h)).json()["items"]
    assert item["summary"] == "Needs a password" and item["outcome"]["needs_password"] is True
    r = await client.post(unlock_url("statement", doc["id"]), json={"password": PAN, "remember": False}, headers=h)
    assert r.status_code == 200
    (item,) = (await client.get("/mail/messages", headers=h)).json()["items"]
    assert item["outcome"]["needs_password"] is False
    assert (await client.get("/review/count", headers=h)).json() == {"pending": 0}


async def test_inbox_needs_password_is_scoped_to_the_user(client, session, maker, mail_on):
    a = await locked_statement_mail(client, session, maker, "erin")
    b = await new_user(client, session, username="frank")
    assert (await client.get("/mail/messages", headers=b["headers"])).json()["items"] == []
    assert len(await listing(client, a)) == 1
