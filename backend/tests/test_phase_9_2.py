"""Phase 9.2: document passwords, investment emails, statement import, broker transfers, dividends."""

import importlib.util
import io
import json
import logging
import uuid
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import select, text

from app.ai import service as ai_service
from app.ai.llm.mock_provider import MockProvider
from app.ai.merchant_rules import broker_for, income_rule_category
from app.ai.receipt_processor import password_candidates, read_pdf
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.worker_main import run_once
from app.config import settings
from app.investments import statement_parser
from app.models import AITask, Category, Holding, HoldingImport, Transaction, UserSecret
from app.secrets import crypto, service as secrets_service
from tests.pdf_fixtures import encrypt
from tests.test_ai_worker import HDFC_CREDIT, HDFC_DEBIT, acct, maker, reload_task, uid, all_txns  # noqa: F401
from tests.test_review import H  # noqa: F401

PAN = "ABCDE1234F"  # obviously fake
ZERODHA_SENDER = "Zerodha <no-reply@mail.zerodha.com>"


@pytest.fixture
def key(monkeypatch):
    k = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "secrets_key", k)
    return k


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


# ------------------------------------------------------------------ PDF builders


def build_pdf(blocks) -> bytes:
    styles = getSampleStyleSheet()
    els = []
    for kind, content in blocks:
        if kind == "text":
            els.append(Paragraph(content, styles["Normal"]))
        elif kind == "table":
            t = Table(content)
            t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black)]))
            els += [t, Spacer(1, 12)]
        elif kind == "break":
            els.append(PageBreak())
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4).build(els)
    return buf.getvalue()


EQ_TABLE = [
    ["Symbol", "ISIN", "Quantity Available", "Average Price"],
    ["INFY", "INE009A01021", "10", "1500.50"],
    ["NIFTYBEES", "INF204KB14I2", "100", "250.25"],
]
ZERODHA_STATEMENT = [
    ("text", "Holdings Statement as on 05-12-2026"),
    ("text", "Client ID: AB1234"),
    ("table", EQ_TABLE),
]
CAS = [
    ("text", "Consolidated Account Statement"),
    ("text", "Statement period from 01-11-2026 to 05-12-2026"),
    ("text", "CDSL Demat BO ID: 1208160011111111 Zerodha Broking Ltd"),
    ("table", [["ISIN", "Security Name", "Curr. Bal"], ["INE009A01021", "Infosys Ltd", "10"]]),
    ("text", "NSDL Demat DP ID: IN300476 Client ID: 44442222 Groww Nextbillion"),
    ("table", [["ISIN", "Security Name", "Free Bal"], ["INE467B01029", "Tata Consultancy", "5"]]),
    ("text", "Folio No: 1234567/89"),
    ("table", [["Scheme Name", "ISIN", "Units"], ["Flexi Cap Fund", "INF879O01027", "123.456"]]),
]


def write(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return str(path)


# ------------------------------------------------------------------ S1 secrets


async def test_secret_round_trip_and_no_value_in_responses(client, user_auth, key, caplog, session):
    caplog.set_level(logging.DEBUG)
    h = user_auth["headers"]
    r = await client.post("/secrets", json={"kind": "pan", "label": "Mine", "value": PAN.lower()}, headers=h)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["hint"] == "••••" + PAN[-1:] and body["last_used_at"] is None
    listed = await client.get("/secrets", headers=h)
    assert listed.json()["secrets_enabled"] is True and len(listed.json()["items"]) == 1
    assert PAN not in r.text + listed.text and PAN.lower() not in r.text + listed.text
    row = (await session.execute(select(UserSecret))).scalar_one()
    assert PAN.encode() not in bytes(row.ciphertext)
    cands = await secrets_service.stored_candidates(session, uid(user_auth))
    assert cands[0][:2] == ("stored_pan", PAN)  # normalised to upper case
    assert PAN not in caplog.text and PAN.lower() not in caplog.text
    assert (await client.delete(f"/secrets/{body['id']}", headers=h)).status_code == 204
    assert (await client.get("/secrets", headers=h)).json()["items"] == []


async def test_secret_validation_and_no_key(client, user_auth, monkeypatch):
    h = user_auth["headers"]
    monkeypatch.setattr(settings, "secrets_key", "")
    r = await client.post("/secrets", json={"kind": "pan", "label": "x", "value": PAN}, headers=h)
    assert r.status_code == 409 and r.json()["detail"] == "Remembering passwords is disabled: SECRETS_KEY is not set"
    assert (await client.get("/secrets", headers=h)).json()["secrets_enabled"] is False
    monkeypatch.setattr(settings, "secrets_key", "not-a-fernet-key")
    assert crypto.secrets_enabled() is False
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())
    bad = await client.post("/secrets", json={"kind": "pan", "label": "x", "value": "SECRETPAN99"}, headers=h)
    assert bad.status_code == 422 and "SECRETPAN99" not in bad.text
    long = await client.post("/secrets", json={"kind": "pdf_password", "label": "x", "value": "Z" * 300}, headers=h)
    assert long.status_code == 422 and "ZZZZZZZZ" not in long.text
    ok = await client.post("/secrets", json={"kind": "pdf_password", "label": "x", "value": "pw"}, headers=h)
    assert ok.status_code == 201
    dup = await client.post("/secrets", json={"kind": "pdf_password", "label": "x", "value": "other"}, headers=h)
    assert dup.status_code == 409


def test_key_rotation():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    token = crypto.encrypt("pw", old)
    assert crypto.decrypt(token, f"{new},{old}") == "pw"  # old key still decrypts
    fresh = crypto.encrypt("pw", f"{new},{old}")
    assert crypto.decrypt(fresh, new) == "pw"  # new key encrypts
    with pytest.raises(crypto.DecryptFailed):
        crypto.decrypt(token, new)


async def test_undecryptable_secret_skipped_and_logged_by_class(client, user_auth, session, monkeypatch, caplog):
    k1, k2 = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "secrets_key", k1)
    await client.post("/secrets", json={"kind": "pdf_password", "label": "a", "value": "hunter2xyz"}, headers=user_auth["headers"])
    monkeypatch.setattr(settings, "secrets_key", k2)  # k1 rotated away
    caplog.set_level(logging.DEBUG)
    assert await secrets_service.stored_candidates(session, uid(user_auth)) == []
    assert "hunter2xyz" not in caplog.text and "InvalidToken" in caplog.text


async def test_secrets_are_user_scoped(client, user_auth, key):
    h = user_auth["headers"]
    sid = (await client.post("/secrets", json={"kind": "pan", "label": "m", "value": PAN}, headers=h)).json()["id"]
    other = await client.post(
        "/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"}
    )
    oh = {"Authorization": f"Bearer {other.json()['access_token']}"}
    assert (await client.get("/secrets", headers=oh)).json()["items"] == []
    assert (await client.delete(f"/secrets/{sid}", headers=oh)).status_code == 404
    assert len((await client.get("/secrets", headers=h)).json()["items"]) == 1


# ------------------------------------------------------------------ S2 candidates


def test_stored_candidates_come_after_name_and_dob_guesses():
    got = password_candidates("Ramesh Kumar", date(1990, 3, 7), [("stored_pan", PAN), ("stored_password", "pw2")])
    names = [p for p, _ in got]
    assert names[-2:] == ["stored_pan", "stored_password"]
    assert names.index("name_first4_upper_ddmm") < names.index("stored_pan")
    assert password_candidates(None, None) == [("empty", "")]


async def test_stored_pan_opens_aes_pdf(tmp_path):
    sid = uuid.uuid4()
    path = write(tmp_path / "r.pdf", encrypt(build_pdf([("text", "Total 250.00")]), PAN, "AES-256"))
    out = await read_pdf(path, "Ramesh Kumar", None, MockOCRProvider(), None, [("stored_pan", PAN, sid)])
    assert "Total 250.00" in out.text and out.pattern == "stored_pan" and out.secret_id == sid and not out.locked
    locked = await read_pdf(path, "Ramesh Kumar", None, MockOCRProvider(), None, [("stored_pan", "WRONG1234X", sid)])
    assert locked.locked and locked.secret_id is None


# ------------------------------------------------------------------ S5 parser


def parse(tmp_path, blocks, candidates=(("empty", ""),), name="s.pdf"):
    return statement_parser.parse_statement_pdf(write(tmp_path / name, build_pdf(blocks)), list(candidates), date(2026, 12, 7))


def test_zerodha_style_table(tmp_path):
    res = parse(tmp_path, ZERODHA_STATEMENT)
    assert res.as_of == date(2026, 12, 5) and not res.locked
    (sec,) = res.sections
    assert sec.identifier == "AB1234" and sec.last4 == "1234"
    rows = {r.isin: r for r in sec.rows}
    assert rows["INE009A01021"].quantity == D("10") and rows["INE009A01021"].avg_cost == D("1500.5")
    assert rows["INF204KB14I2"].asset_class == "mutual_fund" or rows["INF204KB14I2"].asset_class == "etf"
    assert "quantity_guessed" not in sec.warnings


def test_cas_sections(tmp_path):
    res = parse(tmp_path, CAS)
    assert res.as_of == date(2026, 12, 5)
    by_id = {s.identifier: s for s in res.sections}
    z, g, f = by_id["1208160011111111"], by_id["IN30047644442222"], by_id["1234567/89"]
    assert (z.last4, z.broker, [r.isin for r in z.rows]) == ("1111", "zerodha", ["INE009A01021"])
    assert (g.last4, g.broker, [r.isin for r in g.rows]) == ("2222", "groww", ["INE467B01029"])
    assert f.kind == "folio" and f.rows[0].quantity == D("123.456") and f.rows[0].asset_class == "mutual_fund"


def test_text_fallback_header_position_and_guess(tmp_path):
    res = parse(
        tmp_path,
        [
            ("text", "Security Name ISIN Qty Price Value"),
            ("text", "INFOSYS LTD INE009A01021 10 1600.00 16000.00"),
        ],
    )
    (sec,) = res.sections
    assert sec.rows[0].quantity == D("10") and sec.rows[0].name == "INFOSYS LTD" and "quantity_guessed" not in sec.warnings
    res = parse(tmp_path, [("text", "TCS LTD INE467B01029 5 Rs 3000.00 on 05-12-2026")], name="g.pdf")
    (sec,) = res.sections
    assert sec.rows[0].quantity == D("5") and "quantity_guessed" in sec.warnings


def test_no_rows_found(tmp_path):
    res = parse(tmp_path, [("text", "Nothing to see here as on 01-12-2026")])
    (sec,) = res.sections
    assert sec.rows == [] and "no_holdings_found" in sec.warnings


def test_page_and_row_caps(tmp_path, monkeypatch):
    blocks = []
    for i in range(52):
        blocks += [("text", f"STOCK {i} INE{i:08d}0 1"), ("break", None)]
    res = parse(tmp_path, blocks)
    assert len(res.sections[0].rows) == 50 and "page_cap_reached" in res.sections[0].warnings
    monkeypatch.setattr(statement_parser, "MAX_ROWS", 3)
    res = parse(tmp_path, [("text", f"STOCK {i} INE{i:08d}0 1") for i in range(6)], name="r.pdf")
    assert len(res.sections[0].rows) == 3 and "row_cap_reached" in res.sections[0].warnings


def test_locked_and_unlocked(tmp_path):
    path = write(tmp_path / "e.pdf", encrypt(build_pdf(ZERODHA_STATEMENT), PAN))
    assert statement_parser.parse_statement_pdf(path, [("empty", "")]).locked
    ok = statement_parser.parse_statement_pdf(path, [("empty", ""), ("x", PAN)])
    assert not ok.locked and ok.password == PAN and ok.protected


# ------------------------------------------------------------------ S3 / S4 email flow


def test_sender_domain_matching():
    f = ai_service.is_investment_sender
    assert f("no-reply@zerodha.com") and f(ZERODHA_SENDER) and f("X <a@KFINTECH.com>") and f("a@mail.cdslindia.com")
    assert not f("a@evilzerodha.com") and not f("a@zerodha.com.evil.io") and not f("zerodha.com") and not f(None)


async def brokerage(client, user_auth, name="Zerodha", **kw):
    r = await client.post(
        "/accounts", json={"name": name, "type": "brokerage", "currency": "INR", **kw}, headers=user_auth["headers"]
    )
    assert r.status_code == 201, r.text
    return r.json()


async def email(maker, user_auth, data_dir, subject, pdf=None, sender=ZERODHA_SENDER, body="hello", filename="s.pdf", extra=()):
    task_id = uuid.uuid4()
    atts = []
    for name, data in ([(filename, pdf)] if pdf is not None else []) + list(extra):
        path = write(data_dir / "receipts" / str(task_id) / name, data)
        atts.append({"filename": name, "path": path, "size": len(data), "content_type": "application/pdf"})
    raw = {"from": sender, "subject": subject, "body": body, "attachments": atts}
    async with maker() as s:
        s.add(AITask(id=task_id, user_id=uid(user_auth), type="email", status="queued", raw_input=json.dumps(raw)))
        await s.commit()
    await run_once(maker, "w1", MockProvider())
    return await reload_task(maker, task_id)


async def test_contract_note_is_unlinked_and_books_nothing(maker, user_auth, acct, data_dir):
    task = await email(maker, user_auth, data_dir, "Contract Note for 05-12-2026", body="debited INR 250 card 1234")
    assert task.status == "completed" and task.parsed_result["unlinked_reason"] == "investment_document"
    assert await all_txns(maker) == []


async def test_other_broker_mail_uses_normal_pipeline(maker, user_auth, data_dir):
    task = await email(maker, user_auth, data_dir, "Funds added to your account", body="INR 5000 credited, card 1234")
    assert task.status == "completed" and task.parsed_result["unlinked_reason"] == "no_account_match"
    assert "investment_document" not in task.parsed_result


async def test_non_broker_sender_with_statement_subject_is_not_investment(maker, user_auth, data_dir):
    task = await email(maker, user_auth, data_dir, "Your statement", pdf=build_pdf(ZERODHA_STATEMENT), sender="a@evilzerodha.com")
    assert "investment_document" not in task.parsed_result
    async with maker() as s:
        assert (await s.execute(select(HoldingImport))).scalars().all() == []


async def test_statement_email_opened_with_stored_pan(client, maker, user_auth, data_dir, key):
    h = user_auth["headers"]
    sid = (await client.post("/secrets", json={"kind": "pan", "label": "p", "value": PAN}, headers=h)).json()["id"]
    zerodha = await brokerage(client, user_auth, last_four_digits="1234")
    pdf = encrypt(build_pdf(ZERODHA_STATEMENT), PAN)
    task = await email(maker, user_auth, data_dir, "Your holdings statement", pdf=pdf)
    assert task.parsed_result["unlinked_reason"] == "holdings_statement" and task.linked_transaction_id is None
    assert PAN not in json.dumps(task.parsed_result)
    imports = (await client.get("/investments/imports", headers=h)).json()
    assert len(imports) == 1
    imp = imports[0]
    assert imp["status"] == "pending_review" and imp["source"] == "email_statement" and imp["filename"] == "s.pdf"
    assert imp["email_subject"] == "Your holdings statement" and imp["account_id"] == zerodha["id"] and imp["row_count"] == 2
    assert imp["as_of"] == "2026-12-05"
    secrets = (await client.get("/secrets", headers=h)).json()["items"]
    assert secrets[0]["id"] == sid and secrets[0]["last_used_at"] is not None
    assert await all_txns(maker) == []
    # the review queue shows it as unlinked with the new reason
    pending = (await client.get("/review/pending", headers=h)).json()
    assert [i["reason"] for i in pending] == ["holdings_statement"]
    # applying works through the normal endpoint
    done = await client.post(f"/investments/imports/{imp['id']}/apply", headers=h)
    assert done.status_code == 200, done.text


async def test_cas_email_makes_one_import_per_section(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    z = await brokerage(client, user_auth, name="My Broker", last_four_digits="1111")
    g = await brokerage(client, user_auth, name="Groww")
    task = await email(maker, user_auth, data_dir, "Consolidated Account Statement", pdf=build_pdf(CAS))
    assert task.parsed_result["unlinked_reason"] == "holdings_statement"
    imports = (await client.get("/investments/imports", headers=h)).json()
    assert len(imports) == 3 and {i["source"] for i in imports} == {"email_cas"}
    by_label = {i["section_label"]: i for i in imports}
    assert by_label["Demat ...1111"]["account_id"] == z["id"]  # by last 4
    assert by_label["Demat ...2222"]["account_id"] == g["id"]  # by broker name in the account name
    assert by_label["Folio 1234567/89"]["account_id"] is None
    assert (await client.get("/investments/imports?status=applied", headers=h)).json() == []


async def locked_import(client, maker, user_auth, data_dir, password=PAN):
    task = await email(maker, user_auth, data_dir, "Your holdings statement", pdf=encrypt(build_pdf(ZERODHA_STATEMENT), password))
    assert task.parsed_result["unlinked_reason"] == "pdf_locked"
    (imp,) = (await client.get("/investments/imports?status=needs_password", headers=user_auth["headers"])).json()
    return imp


async def test_unlock_wrong_password_and_rate_limit(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    imp = await locked_import(client, maker, user_auth, data_dir)
    assert imp["status"] == "needs_password" and imp["row_count"] == 0
    for _ in range(10):
        r = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": "nope", "remember": False}, headers=h)
        assert r.status_code == 422 and r.json()["detail"] == "Wrong password"
    r = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": PAN, "remember": False}, headers=h)
    assert r.status_code == 429


async def test_unlock_remember_stores_secret_only_when_asked(client, maker, user_auth, data_dir, key, session):
    h = user_auth["headers"]
    imp = await locked_import(client, maker, user_auth, data_dir)
    ok = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": PAN, "remember": False}, headers=h)
    assert ok.status_code == 200 and ok.json()["status"] == "pending_review" and ok.json()["row_count"] == 2
    assert ok.json()["id"] == imp["id"] and PAN not in ok.text
    assert (await client.get("/secrets", headers=h)).json()["items"] == []  # not remembered
    again = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": PAN, "remember": True}, headers=h)
    assert again.status_code == 409  # no longer locked

    imp2 = await locked_import(client, maker, user_auth, data_dir)
    ok2 = await client.post(f"/investments/imports/{imp2['id']}/unlock", json={"password": PAN.lower(), "remember": True}, headers=h)
    assert ok2.status_code == 200 and ok2.json()["remembered"] is True
    (stored,) = (await client.get("/secrets", headers=h)).json()["items"]
    assert stored["kind"] == "pan" and stored["label"] == "mail.zerodha.com" and PAN not in json.dumps(stored)
    (row,) = (await session.execute(select(UserSecret))).scalars().all()
    assert crypto.decrypt(row.ciphertext) == PAN


async def test_unlock_multi_section_creates_siblings(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    task = await email(maker, user_auth, data_dir, "CAS statement", pdf=encrypt(build_pdf(CAS), PAN))
    assert task.parsed_result["unlinked_reason"] == "pdf_locked"
    (imp,) = (await client.get("/investments/imports", headers=h)).json()
    ok = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": PAN, "remember": False}, headers=h)
    assert ok.status_code == 200
    imports = (await client.get("/investments/imports", headers=h)).json()
    assert len(imports) == 3 and all(i["status"] == "pending_review" for i in imports)


async def test_apply_needs_account_and_rejects_non_brokerage(client, maker, user_auth, data_dir, acct):
    h = user_auth["headers"]
    task = await email(maker, user_auth, data_dir, "Your holdings statement", pdf=build_pdf(ZERODHA_STATEMENT))
    assert task.parsed_result["unlinked_reason"] == "holdings_statement"
    (imp,) = (await client.get("/investments/imports", headers=h)).json()
    assert imp["account_id"] is None
    url = f"/investments/imports/{imp['id']}/apply"
    assert (await client.post(url, headers=h)).status_code == 422
    assert (await client.post(url, json={"account_id": acct["id"]}, headers=h)).status_code == 422  # a bank account
    assert (await client.post(url, json={"account_id": str(uuid.uuid4())}, headers=h)).status_code == 404
    broker = await brokerage(client, user_auth)
    done = await client.post(url, json={"account_id": broker["id"]}, headers=h)
    assert done.status_code == 200 and done.json()["account_id"] == broker["id"]
    portfolio = (await client.get("/investments/portfolio", headers=h)).json()
    assert len(portfolio["accounts"][0]["holdings"]) == 2


async def test_empty_statement_needs_force(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    broker = await brokerage(client, user_auth)
    await email(maker, user_auth, data_dir, "Your holdings statement", pdf=build_pdf([("text", "Nothing as on 01-12-2026")]))
    (imp,) = (await client.get("/investments/imports", headers=h)).json()
    assert imp["row_count"] == 0 and "no_holdings_found" in imp["warnings"] and imp["status"] == "pending_review"
    url = f"/investments/imports/{imp['id']}/apply"
    body = {"account_id": broker["id"]}
    assert (await client.post(url, json=body, headers=h)).status_code == 409
    assert (await client.post(url + "?force=true", json=body, headers=h)).status_code == 200


async def test_imports_list_is_user_scoped(client, maker, user_auth, data_dir):
    imp = await locked_import(client, maker, user_auth, data_dir)
    other = await client.post(
        "/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"}
    )
    oh = {"Authorization": f"Bearer {other.json()['access_token']}"}
    assert (await client.get("/investments/imports", headers=oh)).json() == []
    r = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": PAN, "remember": False}, headers=oh)
    assert r.status_code == 404


# ------------------------------------------------------------------ S6 broker transfers

ZERODHA_DEBIT = "Rs.5000.00 debited from a/c **1234 on 05-12-25 to ZERODHA BROKING LTD (UPI Ref No 9)"
ZERODHA_PAYOUT = "Rs.2,000.00 credited to a/c **1234 on 05-12-25 by ZERODHA BROKING LTD"


def test_broker_for_is_token_bounded():
    assert broker_for("ZERODHA BROKING LTD") == "zerodha" and broker_for("VPA groww@icici") == "groww"
    assert broker_for("NextBillion Technology") == "groww" and broker_for("RKSV Securities") == "upstox"
    assert broker_for("Angel One Ltd") == "angelone" and broker_for("Indian Clearing Corporation") == "clearing"
    assert broker_for("ICCL") == "clearing" and broker_for("evilzerodha") is None and broker_for("Swiggy") is None


async def sms(maker, user_auth, body):
    from tests.test_ai_worker import add_task

    task_id = await add_task(maker, uid(user_auth), body=body)
    await run_once(maker, "w1", MockProvider())
    return await reload_task(maker, task_id)


async def test_broker_debit_becomes_pending_transfer(client, maker, user_auth, acct):
    broker = await brokerage(client, user_auth)
    task = await sms(maker, user_auth, ZERODHA_DEBIT)
    assert task.status == "completed" and task.parsed_result["category_source"] == "broker_transfer"
    (tx,) = await all_txns(maker)
    assert tx.type == "transfer" and tx.status == "pending_review" and tx.total_amount == D("5000.00")
    assert str(tx.source_account_id) == acct["id"] and str(tx.destination_account_id) == broker["id"]
    async with maker() as s:
        comps = (await s.execute(text("select count(*) from transaction_components"))).scalar_one()
    assert comps == 0
    pending = (await client.get("/review/pending", headers=user_auth["headers"])).json()
    assert len(pending) == 1 and pending[0]["transaction"]["type"] == "transfer"
    assert pending[0]["account_name"] == "HDFC to Zerodha"
    approved = await client.post(f"/review/transactions/{tx.id}/approve", headers=user_auth["headers"])
    assert approved.status_code == 200, approved.text


async def test_broker_payout_credit_is_reverse_transfer(client, maker, user_auth, acct):
    broker = await brokerage(client, user_auth)
    await sms(maker, user_auth, ZERODHA_PAYOUT)
    (tx,) = await all_txns(maker)
    assert tx.type == "transfer" and tx.status == "pending_review"
    assert str(tx.source_account_id) == broker["id"] and str(tx.destination_account_id) == acct["id"]


async def test_broker_debit_without_brokerage_account_is_unchanged(client, maker, user_auth, acct):
    await sms(maker, user_auth, ZERODHA_DEBIT)
    (tx,) = await all_txns(maker)
    assert tx.type == "expense"


async def test_two_matching_brokerage_accounts_is_unchanged(client, maker, user_auth, acct):
    await brokerage(client, user_auth, name="Zerodha Kite")
    await brokerage(client, user_auth, name="Zerodha Coin")
    await sms(maker, user_auth, ZERODHA_DEBIT)
    (tx,) = await all_txns(maker)
    assert tx.type == "expense"


async def test_other_brokers_account_does_not_match(client, maker, user_auth, acct):
    await brokerage(client, user_auth, name="Groww")
    await sms(maker, user_auth, ZERODHA_DEBIT)
    assert (await all_txns(maker))[0].type == "expense"


async def test_iccl_maps_to_the_single_brokerage_account(client, maker, user_auth, acct):
    broker = await brokerage(client, user_auth, name="My Demat")
    await sms(maker, user_auth, "Rs.1000.00 debited from a/c **1234 on 05-12-25 to INDIAN CLEARING CORPORATION (UPI Ref No 9)")
    (tx,) = await all_txns(maker)
    assert tx.type == "transfer" and str(tx.destination_account_id) == broker["id"]
    await brokerage(client, user_auth, name="Second")
    await sms(maker, user_auth, "Rs.1000.00 debited from a/c **1234 on 05-12-25 to ICCL (UPI Ref No 8)")
    assert sorted(t.type for t in await all_txns(maker)) == ["expense", "transfer"]


# ------------------------------------------------------------------ S7 dividends


def test_dividend_rule_order_and_shapes():
    leaves = {"income/dividends": 1, "income/interest": 2, "income/salary": 3}
    for t in ("Dividend INFY", "DIV PAY INFOSYS", "ACH C- TCS LTD DIV 2026", "Interim Div HDFC", "final div", "DIV CR ITC"):
        assert income_rule_category(leaves, t) == "income/dividends", t
    assert income_rule_category(leaves, "Interest credited") == "income/interest"
    assert income_rule_category(leaves, "dividend interest") == "income/dividends"  # before interest
    assert income_rule_category(leaves, "ACH C- RENT") is None and income_rule_category(leaves, "division") is None


async def test_dividend_sms_gets_dividends_category(client, maker, user_auth, acct):
    await sms(maker, user_auth, "Rs.150.00 credited to a/c **1234 on 05-12-25 by ACH C- INFOSYS LTD DIV 2026")
    (tx,) = await all_txns(maker)
    async with maker() as s:
        path = (
            await s.execute(
                text(
                    "select c.path from transaction_components tc join categories c on c.id = tc.category_id "
                    "where tc.transaction_id = :t"
                ),
                {"t": tx.id},
            )
        ).scalar_one()
    assert tx.type == "income" and path == "income/dividends"


_spec = importlib.util.spec_from_file_location(
    "dividends_revision", Path(__file__).parent.parent / "alembic" / "versions" / "d3e5f7a9b1c2_dividends_category.py"
)
_rev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_rev)


async def test_dividends_migration_idempotent_and_scoped(test_engine, maker, user_auth):
    user = uid(user_auth)

    async def count():
        async with maker() as s:
            return (
                await s.execute(select(Category).where(Category.user_id == user, Category.path == "income/dividends"))
            ).scalars().all()

    async def run(fn):
        async with test_engine.begin() as conn:
            await conn.run_sync(fn)

    (seeded,) = await count()
    assert seeded.is_default and seeded.is_leaf and seeded.name == "Dividends" and seeded.level == 1
    await run(_rev.remove_dividends)
    assert await count() == []
    await run(_rev.ensure_dividends)
    await run(_rev.ensure_dividends)
    (again,) = await count()
    assert again.is_default and again.is_leaf


# ------------------------------------------------------------------ fix round: real-run bugs

UPI_SMS = (
    "Rs.25000.00 debited from A/c XX1234 on 07-12-26 to VPA zerodhabroking@hdfcbank (ZERODHA BROKING LTD). "
    "UPI Ref 612345678901. Not you? Call 1800."
)


def test_broker_handles_and_counterparty_segment():
    from app.ai.merchant_rules import broker_for_message, handle_broker

    assert handle_broker("VPA zerodhabroking@hdfcbank") == "zerodha"
    assert handle_broker("groww.rzp@icici") == "groww" and handle_broker("nextbillion@yesbank") == "groww"
    assert handle_broker("upstox.ccn@axis") == "upstox" and handle_broker("angelone@hdfcbank") == "angelone"
    assert handle_broker("iccl.upi@hdfcbank") == "clearing" and handle_broker("swiggy@icici") is None
    assert handle_broker("evilzerodha@icici") is None  # prefix only, not a substring
    assert broker_for_message("VPA zerodhabroking@hdfcbank", UPI_SMS) == "zerodha"
    assert broker_for_message("VPA x@icici", "Rs.1 debited from a/c 1234 to VPA x@icici (GROWW INVEST). UPI Ref 1") == "groww"
    promo = "Rs.100 debited from a/c **1234 on 05-12-25 to SWIGGY. Open a free demat account to Zerodha today."
    assert broker_for_message("SWIGGY", promo) is None
    assert broker_for_message("SWIGGY", "Rs.100 debited from a/c 1234 to SWIGGY. Invest with Groww, upstox, zerodha@axis") is None


async def test_upi_debit_to_broker_handle_is_a_transfer(client, maker, user_auth, acct):
    broker = await brokerage(client, user_auth)
    await sms(maker, user_auth, UPI_SMS)
    (tx,) = await all_txns(maker)
    assert tx.type == "transfer" and tx.status == "pending_review" and tx.total_amount == D("25000.00")
    assert str(tx.destination_account_id) == broker["id"]


async def test_promo_footer_does_not_make_a_transfer(client, maker, user_auth, acct):
    await brokerage(client, user_auth)
    await sms(maker, user_auth, "Rs.100.00 debited from a/c **1234 on 05-12-25 to SWIGGY (UPI Ref No 1). Open a demat account with Zerodha today.")
    assert (await all_txns(maker))[0].type == "expense"


CDSL = [
    ("text", "Consolidated Account Statement"),
    ("text", "Statement for the period from 01-11-2026 to 30-11-2026"),
    ("text", "DP Name: ZERODHA BROKING LIMITED"),
    ("text", "BO ID: 1208160012344321"),
    ("table", [["ISIN", "Security Name", "Curr. Bal"], ["INE009A01021", "Infosys Ltd", "10"]]),
    ("text", "DP Name: NEXTBILLION TECHNOLOGY PRIVATE LIMITED"),
    ("text", "BO ID: 1208160099995678"),
    ("table", [["ISIN", "Security Name", "Curr. Bal"], ["INE467B01029", "Tata Consultancy", "5"]]),
]


def test_cdsl_layout_broker_name_before_identifier(tmp_path):
    res = parse(tmp_path, CDSL)
    z, g = res.sections
    assert (z.last4, z.broker) == ("4321", "zerodha") and (g.last4, g.broker) == ("5678", "nextbillion")
    assert res.as_of == date(2026, 11, 30)


async def test_cdsl_sections_map_to_accounts(client, maker, user_auth, data_dir):
    z = await brokerage(client, user_auth, name="Zerodha")
    g = await brokerage(client, user_auth, name="Groww")
    await email(maker, user_auth, data_dir, "Your CAS statement", pdf=build_pdf(CDSL))
    imports = (await client.get("/investments/imports", headers=user_auth["headers"])).json()
    by_label = {i["section_label"]: i for i in imports}
    assert by_label["Demat ...4321"]["account_id"] == z["id"] and by_label["Demat ...5678"]["account_id"] == g["id"]
    assert {i["as_of"] for i in imports} == {"2026-11-30"}


@pytest.mark.parametrize(
    "line,expected",
    [
        ("Statement for the period from 01-11-2026 to 30-11-2026", date(2026, 11, 30)),
        ("Statement period: 01/11/2026 - 30/11/2026", date(2026, 11, 30)),
        ("Period from 01-Nov-2026 to 28-Nov-2026", date(2026, 11, 28)),
        ("Statement period 01 Nov 2026 to 29 Nov 2026", date(2026, 11, 29)),
        ("Holdings as on 05-12-2026", date(2026, 12, 5)),
        ("Holdings as of 05/12/2026", date(2026, 12, 5)),
    ],
)
def test_statement_dates(line, expected):
    assert statement_parser.parse_as_of(line, date(2026, 12, 7)) == expected


# ---- review minors


async def test_unlock_attempts_are_serialised(client, maker, user_auth, data_dir):
    import asyncio

    imp = await locked_import(client, maker, user_auth, data_dir)
    h = user_auth["headers"]
    url = f"/investments/imports/{imp['id']}/unlock"
    results = await asyncio.gather(*[client.post(url, json={"password": "bad", "remember": False}, headers=h) for _ in range(14)])
    codes = sorted(r.status_code for r in results)
    assert codes.count(422) == 10 and codes.count(429) == 4


async def test_unlock_uses_the_value_as_entered(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    pdf = build_pdf(ZERODHA_STATEMENT)
    imp = await locked_import_with(client, maker, user_auth, data_dir, encrypt(pdf, "pw one"))
    url = f"/investments/imports/{imp['id']}/unlock"
    assert (await client.post(url, json={"password": " pw one ", "remember": False}, headers=h)).status_code == 422  # no trimming
    assert (await client.post(url, json={"password": "PW ONE", "remember": False}, headers=h)).status_code == 422  # no case folding
    assert (await client.post(url, json={"password": "pw one", "remember": False}, headers=h)).status_code == 200


async def locked_import_with(client, maker, user_auth, data_dir, pdf):
    await email(maker, user_auth, data_dir, "Your holdings statement", pdf=pdf)
    items = (await client.get("/investments/imports?status=needs_password", headers=user_auth["headers"])).json()
    return items[0]


async def test_unlock_remember_failure_is_not_an_error_and_file_is_deleted(client, maker, user_auth, data_dir, key, session):
    h = user_auth["headers"]
    long_pw = "x" * 200  # too long to remember
    imp = await locked_import_with(client, maker, user_auth, data_dir, encrypt(build_pdf(ZERODHA_STATEMENT), long_pw))
    row = (await session.execute(select(HoldingImport).where(HoldingImport.id == uuid.UUID(imp["id"])))).scalar_one()
    stored_file = Path(row.file_path)
    assert stored_file.exists()
    ok = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": long_pw, "remember": True}, headers=h)
    assert ok.status_code == 200 and ok.json()["remembered"] is False
    assert not stored_file.exists()
    await session.refresh(row)
    assert row.file_path is None
    assert (await client.get("/secrets", headers=h)).json()["items"] == []


async def test_hints_do_not_leak(client, user_auth, key):
    h = user_auth["headers"]
    pan = (await client.post("/secrets", json={"kind": "pan", "label": "a", "value": PAN}, headers=h)).json()
    pw = (await client.post("/secrets", json={"kind": "pdf_password", "label": "b", "value": "hunter2xyz"}, headers=h)).json()
    assert pan["hint"] == "\u2022\u2022\u2022\u2022F" and pw["hint"] == "\u2022\u2022\u2022\u2022"


_hint_spec = importlib.util.spec_from_file_location(
    "hint_revision", Path(__file__).parent.parent / "alembic" / "versions" / "e4f6a8b0c2d3_secret_hints_dividend_order.py"
)
_hint_rev = importlib.util.module_from_spec(_hint_spec)
_hint_spec.loader.exec_module(_hint_rev)


async def test_hint_and_dividend_order_migration(test_engine, maker, user_auth, key):
    user = uid(user_auth)
    async with maker() as s:
        s.add_all(
            [
                UserSecret(user_id=user, kind="pan", label="a", ciphertext=b"x", hint="\u2022\u2022\u2022\u2022234F"),
                UserSecret(user_id=user, kind="pdf_password", label="b", ciphertext=b"x", hint="\u2022\u2022\u2022\u2022wxyz"),
            ]
        )
        await s.execute(text("UPDATE categories SET sort_order = 0 WHERE user_id = :u AND path = 'income/dividends'"), {"u": user})
        await s.commit()
    for _ in range(2):  # idempotent
        async with test_engine.begin() as conn:
            await conn.run_sync(_hint_rev.fix_data)
    async with maker() as s:
        hints = {r.kind: r.hint for r in (await s.execute(select(UserSecret))).scalars()}
        cats = {c.path: c.sort_order for c in (await s.execute(select(Category).where(Category.user_id == user, Category.path.like("income/%")))).scalars()}
    assert hints == {"pan": "\u2022\u2022\u2022\u2022F", "pdf_password": "\u2022\u2022\u2022\u2022"}
    assert cats["income/dividends"] == max(v for p, v in cats.items() if p != "income/dividends") + 1


async def test_seeded_dividends_sort_after_siblings(client, user_auth):
    cats = (await client.get("/categories", headers=user_auth["headers"])).json()
    income = {c["path"]: c["sort_order"] for c in cats if c["path"].startswith("income/")}
    assert income["income/dividends"] > max(v for p, v in income.items() if p != "income/dividends")


def test_income_fallback_prefers_neutral_leaf():
    from app.ai.categorizer import income_fallback_path

    allp = {p: 1 for p in ["income/salary", "income/interest", "income/dividends", "income/other-income"]}
    assert income_fallback_path(allp) == "income/other-income"
    del allp["income/other-income"]
    assert income_fallback_path(allp) == "income/salary"
    del allp["income/salary"]
    assert income_fallback_path({**allp, "income/side-gig": 1}) == "income/side-gig"
    assert income_fallback_path(allp) == "income/dividends"  # only dividends/interest remain
    assert income_fallback_path({}) is None


async def test_corrupt_attachment_does_not_stop_the_others(client, maker, user_auth, data_dir):
    task = await email(
        maker, user_auth, data_dir, "Your holdings statement", pdf=b"%PDF-1.4 garbage", extra=[("good.pdf", build_pdf(ZERODHA_STATEMENT))]
    )
    assert task.status == "completed" and task.parsed_result["unlinked_reason"] == "holdings_statement"
    imports = (await client.get("/investments/imports", headers=user_auth["headers"])).json()
    by_file = {i["filename"]: i for i in imports}
    assert by_file["s.pdf"]["row_count"] == 0 and "unreadable_pdf" in by_file["s.pdf"]["warnings"]
    assert by_file["good.pdf"]["row_count"] == 2


async def test_unlock_on_corrupt_file_is_422(client, maker, user_auth, data_dir, session):
    path = write(data_dir / "receipts" / str(uuid.uuid4()) / "bad.pdf", b"%PDF-1.4 garbage")
    imp = HoldingImport(
        user_id=uid(user_auth), source="email_statement", filename="bad.pdf", file_path=path, as_of=date(2026, 12, 1),
        status="needs_password", rows=[], warnings=[],
    )
    session.add(imp)
    await session.commit()
    r = await client.post(f"/investments/imports/{imp.id}/unlock", json={"password": "x", "remember": False}, headers=user_auth["headers"])
    assert r.status_code == 422 and r.json()["detail"] == "The statement could not be read"


async def test_contract_note_check_comes_first(client, maker, user_auth, data_dir):
    task = await email(maker, user_auth, data_dir, "Contract note and holdings statement", pdf=build_pdf(ZERODHA_STATEMENT))
    assert task.parsed_result["unlinked_reason"] == "investment_document"
    assert (await client.get("/investments/imports", headers=user_auth["headers"])).json() == []


def test_invalid_key_warning_logs_once(caplog):
    crypto._build.cache_clear()
    caplog.set_level(logging.WARNING)
    for _ in range(5):
        assert crypto.secrets_enabled("definitely-not-a-key") is False
    assert caplog.text.count("not a valid Fernet key") == 1
    assert "definitely-not-a-key" not in caplog.text


def test_encrypted_pdf_rasterizes_without_a_command_line_password(tmp_path):
    from app.ai.receipt_processor import rasterize_pdf

    path = write(tmp_path / "e.pdf", encrypt(build_pdf([("text", "Total 250.00")]), "pw one"))
    pages = rasterize_pdf(path, "pw one", str(tmp_path))
    assert len(pages) == 1 and Path(pages[0]).read_bytes().startswith(b"\x89PNG")


# ------------------------------------------------------------------ round 2: real CAS layout


def real_cas_pdf(password: str = PAN) -> bytes:
    """A CDSL-style CAS as seen on the real stack: pdfplumber finds no tables, so the text fallback
    runs. Several column headers precede the numbers, and each section has its own header."""
    from pypdf import PdfReader, PdfWriter
    from reportlab.platypus import Table as RTable

    cols = ["ISIN", "Security", "Curr. Bal", "Free Bal", "Market Price", "Value"]
    blocks = [
        ("text", "CDSL Consolidated Account Statement (CAS)"),
        ("text", "Statement for the period from 01-11-2026 to 30-11-2026"),
        ("text", "DP Name: ZERODHA BROKING LIMITED"),
        ("text", "BO ID: 1208160012344321"),
        ("plain", [cols,
            ["INE002A01018", "RELIANCE INDUSTRIES LTD", "12.000", "12.000", "1339.00", "16068.00"],
            ["INE467B01029", "TATA CONSULTANCY SERV LT", "4.000", "4.000", "2664.60", "10658.40"],
            ["INE009A01021", "INFOSYS LIMITED", "15.000", "15.000", "1221.90", "18328.50"],
            ["INF204KB14I2", "NIPPON INDIA ETF NIFTY BEES", "60.000", "60.000", "295.10", "17706.00"]]),
        ("text", "DP Name: NEXTBILLION TECHNOLOGY PRIVATE LIMITED (GROWW)"),
        ("text", "BO ID: 1208870098765555"),
        ("plain", [cols,
            ["INE040A01034", "HDFC BANK LTD", "20.000", "20.000", "1700.00", "34000.00"],
            ["INE154A01025", "ITC LIMITED", "100.000", "100.000", "400.00", "40000.00"]]),
        ("text", "Mutual Fund Units held with MF/RTA"),
        ("text", "Folio No: 12345678/90"),
        ("plain", [["ISIN", "Scheme Name", "Units", "NAV", "Value"],
            ["INF879O01027", "Parag Parikh Flexi Cap Fund - Direct Plan - Growth", "330.120", "96.36", "31810.36"]]),
    ]
    styles = getSampleStyleSheet()
    els = []
    for kind, content in blocks:
        if kind == "text":
            els.append(Paragraph(content, styles["Normal"]))
        else:  # no grid lines: not detected as a table
            els += [RTable(content), Spacer(1, 12)]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4).build(els)
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(buf.getvalue())))
    writer.encrypt(password, algorithm="AES-256")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_real_cas_quantities_come_from_the_balance_column(tmp_path):
    path = write(tmp_path / "cas.pdf", real_cas_pdf())
    res = statement_parser.parse_statement_pdf(path, [("x", PAN)], date(2026, 12, 7))
    z, g, f = res.sections
    assert {r.isin: r.quantity for r in z.rows} == {
        "INE002A01018": D("12"), "INE467B01029": D("4"), "INE009A01021": D("15"), "INF204KB14I2": D("60"),
    }
    assert {r.isin: r.quantity for r in g.rows} == {"INE040A01034": D("20"), "INE154A01025": D("100")}
    assert {r.isin: r.quantity for r in f.rows} == {"INF879O01027": D("330.12")}
    assert all("quantity_guessed" not in s.warnings for s in res.sections)
    assert (z.broker, g.broker) == ("zerodha", "groww") and res.as_of == date(2026, 11, 30)


def test_header_count_mismatch_falls_back_to_first_number_with_warning(tmp_path):
    res = parse(
        tmp_path,
        [
            ("text", "ISIN Security Curr. Bal Free Bal Market Price Value"),
            ("text", "INE002A01018 RELIANCE INDUSTRIES LTD 12.000 1339.00"),
        ],
    )
    (sec,) = res.sections
    assert sec.rows[0].quantity == D("12") and "quantity_guessed" in sec.warnings


# ------------------------------------------------------------------ round 2: cost is kept


async def holding(maker, isin):
    async with maker() as s:
        return (await s.execute(select(Holding).where(Holding.isin == isin))).scalar_one()


async def test_row_without_cost_keeps_the_stored_cost(client, maker, user_auth, data_dir):
    from tests.test_investments import import_and_apply, make_account, xlsx_bytes

    h = user_auth["headers"]
    broker = await make_account(client, h, name="Zerodha", last_four_digits="1234")
    await import_and_apply(
        client, h, broker["id"], "h.xlsx",
        xlsx_bytes({"Equity": [["Symbol", "ISIN", "Quantity Available", "Average Price"], ["INFY", "INE009A01021", 10, 1210.5]]}),
    )
    await email(maker, user_auth, data_dir, "Your holdings statement", pdf=build_pdf([
        ("text", "Holdings Statement as on 05-12-2026"),
        ("text", "Client ID: AB1234"),
        ("table", [["ISIN", "Security", "Curr. Bal"], ["INE009A01021", "Infosys", "12"], ["INE467B01029", "TCS", "3"]]),
    ]))
    (imp,) = (await client.get("/investments/imports?status=pending_review", headers=h)).json()
    view = (await client.get(f"/investments/imports/{imp['id']}", headers=h)).json()
    (changed,) = view["diff"]["changed"]
    assert changed["avg_cost_kept"] is True and D(changed["new_avg_cost"]) == D("1210.5") and D(changed["new_quantity"]) == 12
    done = await client.post(f"/investments/imports/{imp['id']}/apply?force=true", json={"account_id": broker["id"]}, headers=h)
    assert done.status_code == 200, done.text
    assert (await holding(maker, "INE009A01021")).avg_cost == D("1210.5")  # kept
    assert (await holding(maker, "INE467B01029")).avg_cost is None  # new ISIN, no cost
    # the same rule holds for the 9.1 file import
    await import_and_apply(
        client, h, broker["id"], "h2.csv", b"Symbol,ISIN,Quantity Available\nINFY,INE009A01021,20\n"
    )
    infy = await holding(maker, "INE009A01021")
    assert infy.quantity == D("20") and infy.avg_cost == D("1210.5")


def test_holding_row_named_like_a_broker_does_not_tag_the_next_section(tmp_path):
    res = parse(
        tmp_path,
        [
            ("text", "DP Name: ZERODHA BROKING LIMITED"),
            ("text", "BO ID: 1208160012344321"),
            ("text", "ISIN Security Qty Price"),
            ("text", "INE040A01034 HDFC BANK LTD 5 1700.00"),
            ("text", "BO ID: 1208160099995678"),
            ("text", "INE154A01025 ITC LIMITED 3 400.00"),
        ],
    )
    z, other = res.sections
    assert z.broker == "zerodha" and other.broker is None


def test_rasterize_clamps_huge_pages(tmp_path):
    from pypdf import PdfWriter
    from PIL import Image

    from app.ai.receipt_processor import MAX_RENDER_PIXELS, rasterize_pdf

    writer = PdfWriter()
    writer.add_blank_page(14000, 14000)  # 196 MP at 200 dpi
    buf = io.BytesIO()
    writer.write(buf)
    path = write(tmp_path / "big.pdf", encrypt(buf.getvalue(), "pw"))
    (page,) = rasterize_pdf(path, "pw", str(tmp_path))
    with Image.open(page) as img:
        assert img.width * img.height <= MAX_RENDER_PIXELS * 1.01 and img.width > 1000


async def test_discard_deletes_a_locked_statement_file_and_parsed_email_files_are_gone(client, maker, user_auth, data_dir, session):
    h = user_auth["headers"]
    imp = await locked_import(client, maker, user_auth, data_dir)
    row = (await session.execute(select(HoldingImport).where(HoldingImport.id == uuid.UUID(imp["id"])))).scalar_one()
    stored = Path(row.file_path)
    assert stored.exists()
    assert (await client.post(f"/investments/imports/{imp['id']}/discard", headers=h)).status_code == 200
    assert not stored.exists()
    # a statement parsed at email time is not kept
    await email(maker, user_auth, data_dir, "Your holdings statement", pdf=build_pdf(ZERODHA_STATEMENT))
    assert list(data_dir.rglob("s.pdf")) == [] or all(not p.exists() or p == stored for p in data_dir.rglob("s.pdf"))
    parsed = (await client.get("/investments/imports?status=pending_review", headers=h)).json()
    assert len(parsed) == 1
    row2 = (await session.execute(select(HoldingImport).where(HoldingImport.id == uuid.UUID(parsed[0]["id"])))).scalar_one()
    assert row2.file_path is None


# ------------------------------------------------------------------ round 3


async def test_file_is_deleted_only_after_the_task_commits(maker, user_auth, data_dir, monkeypatch):
    from app.ai import queue

    real = queue.complete

    async def boom(*a, **k):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(queue, "complete", boom)
    task = await email(maker, user_auth, data_dir, "Your holdings statement", pdf=build_pdf(ZERODHA_STATEMENT))
    assert task.status == "failed"
    (stored,) = list(data_dir.rglob("s.pdf"))
    assert stored.exists()  # kept for a requeued run
    monkeypatch.setattr(queue, "complete", real)
    task = await email(maker, user_auth, data_dir, "Your holdings statement", pdf=build_pdf(ZERODHA_STATEMENT))
    assert task.status == "completed"
    assert sorted(p.parent.name for p in data_dir.rglob("s.pdf")) == [stored.parent.name]  # the new one is gone


async def test_remove_file_only_touches_files_inside_receipts(data_dir, tmp_path_factory):
    from app.investments.service import remove_file

    outside = tmp_path_factory.mktemp("outside") / "keep.pdf"
    outside.write_bytes(b"x")
    inside = data_dir / "receipts" / "t" / "gone.pdf"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(b"x")
    await remove_file(outside)
    await remove_file(data_dir / "receipts" / "t")  # a directory
    await remove_file(inside)
    assert outside.exists() and inside.parent.exists() and not inside.exists()


def test_section_without_header_does_not_reuse_the_previous_ordinal(tmp_path):
    res = parse(
        tmp_path,
        [
            ("text", "BO ID: 1208160012344321"),
            ("text", "ISIN Security Curr. Bal Free Bal Market Price Value"),
            ("text", "INE002A01018 RELIANCE LTD 12.000 12.000 1339.00 16068.00"),
            ("text", "BO ID: 1208160099995678"),
            ("text", "INE040A01034 HDFC BANK LTD 20.000 20.000 1700.00 34000.00"),
        ],
    )
    first, second = res.sections
    assert first.rows[0].quantity == D("12") and "quantity_guessed" not in first.warnings
    assert second.rows[0].quantity == D("20") and "quantity_guessed" in second.warnings  # first number, flagged


def test_unencrypted_pdf_render_is_capped_too(tmp_path):
    from PIL import Image
    from pypdf import PdfWriter

    from app.ai.receipt_processor import MAX_RENDER_PIXELS, rasterize_pdf

    writer = PdfWriter()
    writer.add_blank_page(14000, 14000)
    buf = io.BytesIO()
    writer.write(buf)
    (page,) = rasterize_pdf(write(tmp_path / "big.pdf", buf.getvalue()), None, str(tmp_path))
    with Image.open(page) as img:
        assert img.width * img.height <= MAX_RENDER_PIXELS * 1.01


# ------------------------------------------------------------------ round 3: names


def test_isin_first_lines_take_the_name_after_the_isin(tmp_path):
    res = statement_parser.parse_statement_pdf(write(tmp_path / "c.pdf", real_cas_pdf()), [("x", PAN)], date(2026, 12, 7))
    z, g, f = res.sections
    assert [r.name for r in z.rows] == [
        "RELIANCE INDUSTRIES LTD", "TATA CONSULTANCY SERV LT", "INFOSYS LIMITED", "NIPPON INDIA ETF NIFTY BEES",
    ]
    assert g.rows[0].name == "HDFC BANK LTD" and f.rows[0].name.startswith("Parag Parikh")
    # name before the ISIN still works
    (sec,) = parse(tmp_path, [("text", "INFOSYS LTD INE009A01021 10 1600.00")], name="b.pdf").sections
    assert sec.rows[0].name == "INFOSYS LTD"


async def test_apply_keeps_stored_name_and_symbol_when_the_row_has_none(client, maker, user_auth, data_dir):
    from tests.test_investments import import_and_apply, make_account, xlsx_bytes

    h = user_auth["headers"]
    broker = await make_account(client, h, name="Zerodha", last_four_digits="1234")
    await import_and_apply(
        client, h, broker["id"], "h.xlsx",
        xlsx_bytes({"Equity": [["Symbol", "ISIN", "Quantity Available", "Average Price"], ["INFY", "INE009A01021", 10, 1210.5]]}),
    )
    await email(maker, user_auth, data_dir, "Your holdings statement", pdf=build_pdf([
        ("text", "Holdings Statement as on 05-12-2026"),
        ("text", "Client ID: AB1234"),
        ("table", [["ISIN", "Curr. Bal"], ["INE009A01021", "12"]]),  # no name column: the row carries the bare ISIN
    ]))
    (imp,) = (await client.get("/investments/imports?status=pending_review", headers=h)).json()
    assert (await client.post(f"/investments/imports/{imp['id']}/apply?force=true", headers=h)).status_code == 200
    held = await holding(maker, "INE009A01021")
    assert held.name == "INFY" and held.symbol == "INFY" and held.quantity == D("12")


async def test_statement_task_records_its_reason(client, maker, user_auth, data_dir):
    task = await email(maker, user_auth, data_dir, "Consolidated Account Statement", pdf=build_pdf(CAS))
    assert task.status == "completed"
    assert task.parsed_result["unlinked_reason"] == "holdings_statement"  # the key Review reads
    assert task.parsed_result["investment_document"] is True and len(task.parsed_result["holding_import_ids"]) == 3
