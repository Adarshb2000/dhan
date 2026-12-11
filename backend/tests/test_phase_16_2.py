"""Phase 16.2 - bank statement import (CSV and Excel): parsing, mapping, duplicates, apply, Review."""

import io
import pathlib
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from openpyxl import Workbook
from sqlalchemy import func, select, text

from app.models import AITask, StatementImport, Transaction
from app.statements import parser
from tests import test_release_prep as release_prep

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "statements"

# --- helpers ------------------------------------------------------------------------------------


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


async def make_account(client, headers, type="bank", name="HDFC Savings", **extra):
    resp = await client.post(
        "/accounts", json={"name": name, "type": type, "currency": "INR", "bank_name": "HDFC", **extra}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def upload(client, headers, account_id, filename, content):
    return await client.post(
        "/statements/imports", data={"account_id": str(account_id)}, files={"file": (filename, content)}, headers=headers
    )


async def upload_ok(client, headers, account_id, filename, content):
    resp = await upload(client, headers, account_id, filename, content)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def other_user(client):
    resp = await client.post(
        "/auth/register",
        json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"},
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def add_tx(session, user_auth, account_id, *, amount, day, description, direction="debit", status="confirmed", source="sms", task=None):
    user_id = uuid.UUID(user_auth["user"]["id"])
    debit = direction == "debit"
    tx = Transaction(
        user_id=user_id,
        date=datetime(day.year, day.month, day.day, tzinfo=timezone.utc),
        description=description,
        total_amount=Decimal(amount),
        currency="INR",
        type="expense" if debit else "income",
        source_account_id=uuid.UUID(account_id) if debit else None,
        destination_account_id=None if debit else uuid.UUID(account_id),
        status=status,
        ai_source=source,
        ai_task_id=task.id if task else None,
    )
    session.add(tx)
    await session.commit()
    return tx


def csv_with(rows: list[str], header="Date,Narration,Debit,Credit") -> bytes:
    return ("\n".join([header, *rows]) + "\n").encode()


async def statement_txs(session, import_id):
    return (
        await session.execute(
            select(Transaction).where(Transaction.statement_import_id == uuid.UUID(import_id)).order_by(Transaction.date, Transaction.description)
        )
    ).scalars().all()


# --- parsing: values -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, value, sign",
    [
        ("1,23,456.78", "123456.78", None),
        ("₹ 1,200.00", "1200.00", None),
        ("Rs. 99", "99.00", None),
        ("Rs.1,000.50", "1000.50", None),
        ("INR 5,000", "5000.00", None),
        ("(250.00)", "250.00", "debit"),
        ("-250.5", "250.50", "debit"),
        ("1,200.00-", "1200.00", "debit"),
        ("500.00 Dr", "500.00", "debit"),
        ("500.00 DR.", "500.00", "debit"),
        ("2,000 Cr", "2000.00", "credit"),
        ("Cr 75", "75.00", "credit"),
        ("0.00", "0.00", None),
        (".5", "0.50", None),
    ],
)
def test_parse_amount_accepts(text, value, sign):
    parsed = parser.parse_amount(text)
    assert parsed is not None and str(parsed.value) == value and parsed.sign == sign


@pytest.mark.parametrize(
    "text", ["", "   ", "abc", "NaN", "Infinity", "1e5", "12.3.4", "--5", "99999999999999999", "1.250,00", "1250,50", "1,00", "12,34,56", ",5", "1,2345"]
)
def test_parse_amount_rejects(text):
    assert parser.parse_amount(text) is None


@pytest.mark.parametrize(
    "text, expected",
    [
        ("05/11/2026", date(2026, 11, 5)),
        ("5/11/26", date(2026, 11, 5)),  # day first, two-digit year is 20xx
        ("05-11-26", date(2026, 11, 5)),
        ("05.11.2026", date(2026, 11, 5)),
        ("05 Nov 2026", date(2026, 11, 5)),
        ("5-Nov-26", date(2026, 11, 5)),
        ("05/NOV/2026", date(2026, 11, 5)),
        ("2026-11-05", date(2026, 11, 5)),
        ("2026-11-05 14:30:00", date(2026, 11, 5)),
        ("05/11/2026 14:30", date(2026, 11, 5)),
        ("31/12/99", date(2099, 12, 31)),
        ("12/01/2026", date(2026, 1, 12)),  # never month first
    ],
)
def test_parse_date_accepts(text, expected):
    assert parser.parse_date(text) == expected


@pytest.mark.parametrize("text", ["", "31/02/2026", "13/13/2026", "Foo 2026", "5 Foo 2026", "hello", "1/2", "2026-13-01"])
def test_parse_date_rejects(text):
    assert parser.parse_date(text) is None


def test_decoding_falls_back_from_utf8_to_cp1252_and_latin1():
    assert parser.decode_text("Date,Narration\n₹".encode("utf-8-sig")).endswith("₹")
    assert parser.decode_text(b"Caf\xe9 \x80") == "Caf\xe9 €"  # cp1252: euro sign
    assert parser.decode_text(b"x \x81 \xe9") == "x \x81 \xe9"  # 0x81 is undefined in cp1252: latin-1


def test_delimiter_is_sniffed_through_a_preamble():
    text = "Bank of Sample; Statement\nAccount: 1,2,3, ok\n\nDate;Narration;Debit;Credit\n1/1/26;A;5;\n2/1/26;B;;7\n3/1/26;C;1,5;\n"
    assert parser.sniff_delimiter(text) == ";"
    assert parser.sniff_delimiter("a\tb\tc\n1\t2\t3\n4\t5\t6\n7\t8\t9\n") == "\t"
    assert parser.sniff_delimiter("just one column\nanother\n") == ","


# --- header detection across the fixtures ----------------------------------------------------------


@pytest.mark.parametrize(
    "name, header_row, expected",
    [
        ("hdfc_like.csv", 8, {"date": 0, "description": 1, "reference": 2, "debit": 4, "credit": 5, "balance": 6, "amount": None}),
        ("sbi_like.csv", 9, {"date": 0, "description": 2, "reference": 3, "debit": 4, "credit": 5, "balance": 6, "amount": None}),
        ("card_dr_cr.csv", 5, {"date": 0, "description": 1, "amount": 2, "debit": None, "credit": None, "reference": None}),
        # ICICI: both a value date (col 1) and a transaction date (col 2): the transaction date wins
        ("icici_like.xlsx", 6, {"date": 2, "description": 4, "reference": 3, "debit": 5, "credit": 6, "balance": 7, "amount": None}),
    ],
)
def test_header_detection(name, header_row, expected):
    _, cells = parser.read_cells(name, fixture_bytes(name))
    mapping = parser.detect_mapping(cells)
    assert mapping["header_row"] == header_row
    for field, column in expected.items():
        assert mapping[field] == column, field


def test_header_must_be_in_the_first_30_rows():
    cells = [["junk", "x", "y"]] * 31 + [["Date", "Narration", "Debit", "Credit"], ["1/1/26", "A", "5", ""]]
    assert parser.detect_mapping(cells)["header_row"] is None
    cells = [["junk", "x", "y"]] * 29 + [["Date", "Narration", "Debit", "Credit"], ["1/1/26", "A", "5", ""]]
    assert parser.detect_mapping(cells)["header_row"] == 30


def test_a_type_column_sets_the_direction_of_a_single_amount_column():
    cells = [["Date", "Details", "Amount", "Dr/Cr"], ["1/1/26", "A", "100", "Dr"], ["2/1/26", "B", "200", "CR"], ["3/1/26", "C", "-5", ""]]
    rows = parser.parse_rows(cells, parser.detect_mapping(cells))
    assert [(r["direction"], r["amount"]) for r in rows] == [("debit", "100.00"), ("credit", "200.00"), ("debit", "5.00")]


# --- upload, preview, skipped rows --------------------------------------------------------------------


async def test_hdfc_csv_preview_counts_and_skipped_reasons(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "hdfc.csv", fixture_bytes("hdfc_like.csv"))
    assert body["status"] == "pending_review" and body["file_type"] == "csv"
    assert body["counts"] == {"new": 8, "duplicate": 0, "skipped": 5}
    assert body["mapping"]["header_row"] == 8
    assert body["columns"][:3] == ["Date", "Narration", "Chq./Ref.No."]
    assert body["date_from"] == "2026-11-02" and body["date_to"] == "2026-11-12"
    first = body["preview"][0]
    assert first["date"] == "2026-11-02" and Decimal(first["amount"]) == Decimal("1250.50") and first["direction"] == "debit"
    assert first["state"] == "new" and first["duplicate_of"] is None
    reasons = {s["reason"] for s in body["skipped"]}
    assert "Opening or closing balance line" in reasons
    assert "No date" in reasons
    assert any(s["text"].upper().startswith("OPENING BALANCE") for s in body["skipped"])


async def test_preview_is_capped_at_50_rows_but_counts_everything(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    rows = [f"{1 + i % 28:02d}/03/2026,Shop {i},{10 + i},"for i in range(120)]
    body = await upload_ok(client, h, acct["id"], "many.csv", csv_with(rows))
    assert len(body["preview"]) == 50 and body["counts"]["new"] == 120


async def test_sbi_icici_and_card_layouts_parse(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    sbi = await upload_ok(client, h, acct["id"], "sbi.csv", fixture_bytes("sbi_like.csv"))
    assert sbi["counts"] == {"new": 4, "duplicate": 0, "skipped": 1}
    assert [(r["direction"], Decimal(r["amount"])) for r in sbi["preview"]] == [
        ("debit", Decimal("2345.00")), ("credit", Decimal("1500.00")), ("credit", Decimal("499.00")), ("debit", Decimal("218.40"))
    ]
    assert sbi["skipped"][0]["reason"] == "Totals line"
    icici = await upload_ok(client, h, acct["id"], "icici.xlsx", fixture_bytes("icici_like.xlsx"))
    assert icici["file_type"] == "xlsx" and icici["counts"] == {"new": 4, "duplicate": 0, "skipped": 2}
    assert icici["preview"][2]["date"] == "2026-11-05"  # the transaction date, not the 6 Nov value date
    assert Decimal(icici["preview"][1]["amount"]) == Decimal("12500.50")
    card = await upload_ok(client, h, acct["id"], "card.csv", fixture_bytes("card_dr_cr.csv"))
    assert [(r["direction"], Decimal(r["amount"])) for r in card["preview"]] == [
        ("debit", Decimal("1299.00")), ("debit", Decimal("119.00")), ("credit", Decimal("20000.00")), ("debit", Decimal("2499.00"))
    ]


async def test_a_dated_row_called_total_is_a_purchase_but_a_bare_total_is_skipped():
    cells = [["Date", "Narration", "Debit", "Credit"], ["1/1/26", "TOTAL PETROL PUMP", "500", ""], ["1/1/26", "Total", "500", ""], ["", "Total", "500", "7"]]
    rows = parser.parse_rows(cells, parser.detect_mapping(cells))
    assert [r["skip"] for r in rows] == [None, "Totals line", "Totals line"]


async def test_row_skip_reasons(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(
        client, h, acct["id"], "odd.csv",
        csv_with([
            "01/03/2026,Fine,100,",
            "02/03/2026,Both,100,50",
            "03/03/2026,Neither,,",
            "04/03/2026,Zero,0.00,",
            "05/03/2026,Garbage amount,abc,",
            "not a date,Bad date,100,",
            ",Missing date,100,",
            "Date,Narration,Debit,Credit",
            "06/03/2026,Closing Balance,,",
        ]),
    )
    assert body["counts"] == {"new": 1, "duplicate": 0, "skipped": 8}
    assert {s["reason"] for s in body["skipped"]} == {
        "Both a debit and a credit amount", "No amount", "Zero amount", "Amount could not be read",
        "Date could not be read", "No date", "Repeated header row", "Opening or closing balance line",
    }


# --- mapping override -----------------------------------------------------------------------------


async def test_mapping_override_reparses(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    content = b"Posted,Memo,Out,In\n01/03/2026,Coffee,120,\n02/03/2026,Pay,,5000\n"
    body = await upload_ok(client, h, acct["id"], "odd.csv", content)
    assert body["mapping"]["header_row"] is None and body["counts"] == {"new": 0, "duplicate": 0, "skipped": 0}
    assert body["message"] and "header row" in body["message"]
    assert body["columns"] == ["Column A", "Column B", "Column C", "Column D"]

    resp = await client.put(
        f"/statements/imports/{body['id']}/mapping",
        json={"header_row": 1, "date": 0, "description": 1, "debit": 2, "credit": 3},
        headers=h,
    )
    assert resp.status_code == 200, resp.text
    fixed = resp.json()
    assert fixed["counts"]["new"] == 2 and fixed["columns"] == ["Posted", "Memo", "Out", "In"]
    assert [r["direction"] for r in fixed["preview"]] == ["debit", "credit"]
    # the stored mapping survives a fresh read
    again = (await client.get(f"/statements/imports/{body['id']}", headers=h)).json()
    assert again["mapping"] == fixed["mapping"] and again["counts"] == fixed["counts"]


async def test_mapping_validation(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,Coffee,120,"]))
    url = f"/statements/imports/{body['id']}/mapping"
    good = {"header_row": 1, "date": 0, "description": 1, "debit": 2, "credit": 3}
    assert (await client.put(url, json={**good, "date": 9}, headers=h)).status_code == 422  # no such column
    assert (await client.put(url, json={**good, "date": None}, headers=h)).status_code == 422  # date required
    assert (await client.put(url, json={**good, "debit": None, "credit": None}, headers=h)).status_code == 422  # no amount
    assert (await client.put(url, json={**good, "amount": 2}, headers=h)).status_code == 422  # amount and debit
    assert (await client.put(url, json={**good, "header_row": 99}, headers=h)).status_code == 422
    assert (await client.put(url, json={**good, "header_row": None}, headers=h)).status_code == 422
    assert (await client.put(url, json={**good, "bogus": 1}, headers=h)).status_code == 422
    assert (await client.put(url, json=good, headers=h)).status_code == 200


async def test_mapping_cannot_change_after_apply(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,Coffee,120,"]))
    assert (await client.post(f"/statements/imports/{body['id']}/apply", headers=h)).status_code == 200
    resp = await client.put(
        f"/statements/imports/{body['id']}/mapping", json={"header_row": 1, "date": 0, "debit": 2}, headers=h
    )
    assert resp.status_code == 409


# --- limits, types, ownership ---------------------------------------------------------------------


async def test_limits_and_types(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    xls = await upload(client, h, acct["id"], "old.xls", b"\xd0\xcf\x11\xe0 not really")
    assert xls.status_code == 415 and xls.json()["detail"] == "Save it as .xlsx or CSV."
    assert (await upload(client, h, acct["id"], "s.docx", b"x")).status_code == 415
    assert (await upload(client, h, acct["id"], "s.txt", b"x")).status_code == 415
    big = await upload(client, h, acct["id"], "big.csv", b"Date,Narration,Debit\n" + b"x" * parser.MAX_FILE_BYTES)
    assert big.status_code == 413
    ok_rows = [f"{1 + i % 28:02d}/03/2026,S{i},1," for i in range(parser.MAX_ROWS)]
    ok = await upload(client, h, acct["id"], "max.csv", csv_with(ok_rows))
    assert ok.status_code == 201 and ok.json()["counts"]["new"] == parser.MAX_ROWS
    over = await upload(client, h, acct["id"], "over.csv", csv_with([*ok_rows, "01/03/2026,one more,1,"]))
    assert over.status_code == 422 and "more than 5000 rows" in over.json()["detail"]
    assert (await upload(client, h, acct["id"], "empty.csv", b"")).status_code == 422
    broken = await upload(client, h, acct["id"], "broken.xlsx", b"PK this is not a workbook")
    assert broken.status_code == 422


async def test_account_rules(client, user_auth, session):
    h = user_auth["headers"]
    content = csv_with(["01/03/2026,Coffee,120,"])
    for kind in ("bank", "credit_card", "wallet"):
        acct = await make_account(client, h, type=kind, name=f"A {kind}")
        assert (await upload(client, h, acct["id"], f"{kind}.csv", content + kind.encode())).status_code == 201
    for kind in ("cash", "brokerage"):
        acct = await make_account(client, h, type=kind, name=f"A {kind}")
        assert (await upload(client, h, acct["id"], "x.csv", content)).status_code == 422, kind
    assert (await upload(client, h, uuid.uuid4(), "x.csv", content)).status_code == 404
    # another user's account: indistinguishable from a missing one
    theirs = await other_user(client)
    their_account = await make_account(client, theirs)
    assert (await upload(client, h, their_account["id"], "x.csv", content)).status_code == 404
    # an inactive account is refused
    inactive = await make_account(client, h, name="Closed")
    await session.execute(text("UPDATE accounts SET is_active = false WHERE id = :i"), {"i": inactive["id"]})
    await session.commit()
    assert (await upload(client, h, inactive["id"], "x.csv", content)).status_code == 422


# --- same file twice ---------------------------------------------------------------------------------


async def test_reupload_returns_the_existing_import(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    first = await upload(client, h, acct["id"], "a.csv", fixture_bytes("hdfc_like.csv"))
    again = await upload(client, h, acct["id"], "renamed.csv", fixture_bytes("hdfc_like.csv"))
    assert first.status_code == 201 and again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert (await session.execute(select(func.count()).select_from(StatementImport))).scalar_one() == 1
    # after apply it still returns the applied import, not a second one
    assert (await client.post(f"/statements/imports/{first.json()['id']}/apply", headers=h)).status_code == 200
    third = await upload(client, h, acct["id"], "a.csv", fixture_bytes("hdfc_like.csv"))
    assert third.status_code == 200 and third.json()["status"] == "applied" and third.json()["id"] == first.json()["id"]
    # the same bytes for another account are a different import
    other_acct = await make_account(client, h, name="Second")
    assert (await upload(client, h, other_acct["id"], "a.csv", fixture_bytes("hdfc_like.csv"))).json()["id"] != first.json()["id"]


async def test_discarded_import_reopens_on_reupload(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,Coffee,120,"]))
    gone = await client.post(f"/statements/imports/{body['id']}/discard", headers=h)
    assert gone.status_code == 200 and gone.json()["status"] == "discarded"
    assert (await client.post(f"/statements/imports/{body['id']}/apply", headers=h)).status_code == 409
    again = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,Coffee,120,"]))
    assert again["id"] == body["id"] and again["status"] == "pending_review"


async def test_applied_import_cannot_be_discarded(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,Coffee,120,"]))
    await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    assert (await client.post(f"/statements/imports/{body['id']}/discard", headers=h)).status_code == 409


# --- duplicates ------------------------------------------------------------------------------------------


async def test_duplicates_against_sms_created_transactions(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    # The SMS pipeline stored only the merchant. The statement says "UPI-SWIGGY-...": same payee, one day later.
    swiggy = await add_tx(session, user_auth, acct["id"], amount="1250.50", day=date(2026, 11, 3), description="Swiggy")
    # Same amount, same day, but a different payee and no reference: NOT a duplicate.
    await add_tx(session, user_auth, acct["id"], amount="25000.00", day=date(2026, 11, 3), description="Zomato")
    # A salary credit one day early, the credit direction matters.
    salary = await add_tx(session, user_auth, acct["id"], amount="85000.00", day=date(2026, 11, 4), description="ACME CORP", direction="credit")
    # Two days off: outside the window even with the same payee.
    await add_tx(session, user_auth, acct["id"], amount="649.00", day=date(2026, 11, 9), description="Netflix")
    # Discarded transactions do not count.
    await add_tx(session, user_auth, acct["id"], amount="10000.00", day=date(2026, 11, 5), description="ATM WDL", status="discarded")
    # Right amount and date, a credit in the same account where the statement has a debit.
    await add_tx(session, user_auth, acct["id"], amount="10000.00", day=date(2026, 11, 5), description="ATM WDL", direction="credit")
    body = await upload_ok(client, h, acct["id"], "hdfc.csv", fixture_bytes("hdfc_like.csv"))
    states = {r["description"][:12]: r for r in [*body["preview"], *body["duplicates"]]}
    assert states["UPI-SWIGGY-s"]["state"] == "duplicate" and states["UPI-SWIGGY-s"]["duplicate_of"] == str(swiggy.id)
    assert states["NEFT CR-ACME"]["state"] == "duplicate" and states["NEFT CR-ACME"]["duplicate_of"] == str(salary.id)
    assert states["UPI-RAHUL SH"]["state"] == "new"
    assert states["UPI-NETFLIX-"]["state"] == "new"
    assert states["ATM WDL 1234"]["state"] == "new"
    assert body["counts"] == {"new": 6, "duplicate": 2, "skipped": 5}


async def test_duplicate_by_reference_in_the_original_sms(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    task = AITask(
        user_id=uuid.UUID(user_auth["user"]["id"]), type="sms", status="completed",
        raw_input="HDFC Bank: Rs 649.00 debited from a/c XX1234 on 06-11-26. UPI Ref 430544444444. Not you? Call 1800",
    )
    session.add(task)
    await session.commit()
    # The merchant text says nothing like the narration; only the reference ties them, a day away.
    tx = await add_tx(session, user_auth, acct["id"], amount="649.00", day=date(2026, 11, 6), description="Unknown merchant", task=task)
    body = await upload_ok(client, h, acct["id"], "hdfc.csv", fixture_bytes("hdfc_like.csv"))
    netflix = next(r for r in [*body["preview"], *body["duplicates"]] if r["description"].startswith("UPI-NETFLIX"))
    assert netflix["state"] == "duplicate" and netflix["duplicate_of"] == str(tx.id)
    # Without the reference the same transaction would not match.
    other = await make_account(client, h, name="Other")
    await add_tx(session, user_auth, other["id"], amount="649.00", day=date(2026, 11, 6), description="Unknown merchant")
    body2 = await upload_ok(client, h, other["id"], "hdfc.csv", fixture_bytes("hdfc_like.csv"))
    assert next(r for r in [*body2["preview"], *body2["duplicates"]] if r["description"].startswith("UPI-NETFLIX"))["state"] == "new"


async def test_one_existing_transaction_matches_only_one_statement_row(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    existing = await add_tx(session, user_auth, acct["id"], amount="50.00", day=date(2026, 11, 7), description="Chai Point")
    body = await upload_ok(client, h, acct["id"], "hdfc.csv", fixture_bytes("hdfc_like.csv"))
    chai = sorted((r for r in [*body["preview"], *body["duplicates"]] if "CHAI POINT" in r["description"]), key=lambda r: r["line"])
    assert [r["state"] for r in chai] == ["duplicate", "new"]
    assert chai[0]["duplicate_of"] == str(existing.id)


async def test_other_accounts_and_users_never_match(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    other = await make_account(client, h, name="Other")
    await add_tx(session, user_auth, other["id"], amount="1250.50", day=date(2026, 11, 2), description="Swiggy")
    body = await upload_ok(client, h, acct["id"], "hdfc.csv", fixture_bytes("hdfc_like.csv"))
    assert body["counts"]["duplicate"] == 0


# --- apply --------------------------------------------------------------------------------------------------


async def test_apply_creates_pending_review_transactions(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    await add_tx(session, user_auth, acct["id"], amount="1250.50", day=date(2026, 11, 2), description="Swiggy")
    body = await upload_ok(client, h, acct["id"], "hdfc.csv", fixture_bytes("hdfc_like.csv"))
    before = (await session.execute(select(func.count()).select_from(Transaction))).scalar_one()
    resp = await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    assert resp.status_code == 200, resp.text
    done = resp.json()
    assert done["status"] == "applied" and done["added"] == 7
    assert done["counts"] == {"new": 7, "duplicate": 1, "skipped": 5}
    assert {r["state"] for r in done["preview"]} == {"added"} and {r["state"] for r in done["duplicates"]} == {"duplicate"}

    txs = await statement_txs(session, body["id"])
    assert len(txs) == 7
    assert (await session.execute(select(func.count()).select_from(Transaction))).scalar_one() == before + 7
    assert {t.status for t in txs} == {"pending_review"} and {t.ai_source for t in txs} == {"statement"}
    by_desc = {t.notes.split("\n")[0][:10]: t for t in txs}  # keyed by the bank's narration, kept whole in notes
    salary = by_desc["NEFT CR-AC"]
    assert salary.type == "income" and salary.destination_account_id == uuid.UUID(acct["id"]) and salary.source_account_id is None
    assert salary.date == datetime(2026, 11, 5, 6, 30, tzinfo=timezone.utc)  # a statement date is noon IST and salary.currency == "INR"
    assert salary.notes == "NEFT CR-ACME CORP-SALARY NOV\nRef N305260000333333"
    assert salary.description == "ACME CORP"  # the payee, not the narration
    rahul = by_desc["UPI-RAHUL "]
    assert rahul.type == "expense" and rahul.source_account_id == uuid.UUID(acct["id"]) and rahul.total_amount == Decimal("25000.00")
    # Categories come from the keyword rules; no model call, anything unknown is Miscellaneous / Other.
    cats = {c["id"]: c["path"] for c in (await client.get("/categories", headers=h)).json()}
    detail = {k: (await client.get(f"/transactions/{t.id}", headers=h)).json() for k, t in by_desc.items()}
    path = {k: cats[d["components"][0]["category_id"]] for k, d in detail.items() if d["components"]}
    assert path["UPI-NETFLI"] == "expenses/lifestyle/subscriptions"
    assert path["NEFT CR-AC"] == "income/salary"
    assert path["UPI-RAHUL "] == "expenses/miscellaneous/other"
    # Phase 22.9: the ATM row is moved to a new Cash account (a transfer: no category), pending like its statement.
    atm = by_desc["ATM WDL 12"]
    assert atm.type == "transfer" and atm.status == "pending_review" and atm.pair_snapshot["rule"] == "atm_cash"
    assert detail["ATM WDL 12"]["destination_account_name"] == "Cash" and "ATM WDL 12" not in path
    # Pending rows do not move the balance: only the confirmed SMS transaction (1250.50) counts.
    assert (await client.get(f"/accounts/{acct['id']}", headers=h)).json()["balance"] == "-1250.50"
    # No AI task, so nothing for the worker, nothing for notifications.
    assert (await session.execute(select(func.count()).select_from(AITask))).scalar_one() == 0


async def test_apply_is_idempotent(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "hdfc.csv", fixture_bytes("hdfc_like.csv"))
    first = await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    second = await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() and first.json()["added"] == 8
    assert len(await statement_txs(session, body["id"])) == 8
    # The result survives the existing transactions: reading it again does not turn its rows into duplicates.
    again = (await client.get(f"/statements/imports/{body['id']}", headers=h)).json()
    assert again["counts"] == {"new": 8, "duplicate": 0, "skipped": 5} and again["added"] == 8


async def test_apply_concurrent_calls_create_each_row_once(client, user_auth, session):
    import asyncio

    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "hdfc.csv", fixture_bytes("hdfc_like.csv"))
    results = await asyncio.gather(*[client.post(f"/statements/imports/{body['id']}/apply", headers=h) for _ in range(3)])
    assert [r.status_code for r in results] == [200, 200, 200]
    assert len(await statement_txs(session, body["id"])) == 8


async def test_second_overlapping_statement_only_adds_the_new_rows(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    a = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,UPI-SWIGGY-x,100,", "02/03/2026,UPI-ZOMATO-y,200,"]))
    await client.post(f"/statements/imports/{a['id']}/apply", headers=h)
    b = await upload_ok(
        client, h, acct["id"], "b.csv",
        csv_with(["02/03/2026,UPI-ZOMATO-y,200,", "03/03/2026,UPI-UBER-z,300,"]),
    )
    assert b["counts"] == {"new": 1, "duplicate": 1, "skipped": 0}
    done = (await client.post(f"/statements/imports/{b['id']}/apply", headers=h)).json()
    assert done["added"] == 1
    assert (await session.execute(select(func.count()).select_from(Transaction))).scalar_one() == 3


async def test_credit_rows_need_an_income_category(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,Salary,,5000"]))
    await session.execute(text("DELETE FROM categories WHERE path LIKE 'income%' AND NOT EXISTS (SELECT 1 FROM transaction_components tc WHERE tc.category_id = categories.id)"))
    await session.commit()
    resp = await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    assert resp.status_code == 422 and "income category" in resp.json()["detail"]
    assert (await client.get(f"/statements/imports/{body['id']}", headers=h)).json()["status"] == "pending_review"
    assert await statement_txs(session, body["id"]) == []


# --- Review grouping and approve-all -----------------------------------------------------------------------------


async def test_review_groups_rows_by_import(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "hdfc.csv", fixture_bytes("hdfc_like.csv"))
    await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    await add_tx(session, user_auth, acct["id"], amount="77.00", day=date(2026, 1, 1), description="Loose", status="pending_review", source="manual")
    items = (await client.get("/review/pending", headers=h)).json()
    grouped = [i for i in items if i["statement_import_id"]]
    assert len(grouped) == 8 and {i["statement_import_id"] for i in grouped} == {body["id"]}
    assert {i["statement_label"] for i in grouped} == {"HDFC statement"} and {i["source"] for i in grouped} == {"statement"}
    loose = [i for i in items if not i["statement_import_id"]]
    assert len(loose) == 1 and loose[0]["statement_label"] is None
    # Single-row actions still work on a grouped row.
    one = grouped[0]
    assert (await client.post(f"/review/transactions/{one['id']}/approve", headers=h)).status_code == 200


async def test_approve_all_touches_only_this_imports_pending_rows(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    a = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,One,100,", "02/03/2026,Two,200,", "03/03/2026,Three,300,", "04/03/2026,Four,400,"]))
    b = await upload_ok(client, h, acct["id"], "b.csv", csv_with(["05/03/2026,Five,500,", "06/03/2026,Six,600,"]))
    for imp in (a, b):
        await client.post(f"/statements/imports/{imp['id']}/apply", headers=h)
    loose = await add_tx(session, user_auth, acct["id"], amount="77.00", day=date(2026, 1, 1), description="Loose", status="pending_review", source="sms")
    rows_a = await statement_txs(session, a["id"])
    # one row of A was already approved, one discarded in Review
    pending_ids = [t.id for t in rows_a if t.status == "pending_review"]
    assert (await client.post(f"/review/transactions/{pending_ids[0]}/approve", headers=h)).status_code == 200
    assert (await client.post(f"/review/transactions/{pending_ids[1]}/discard", headers=h)).status_code == 200

    resp = await client.post(f"/statements/imports/{a['id']}/approve-all", headers=h)
    assert resp.status_code == 200 and resp.json() == {"approved": 2}
    await session.rollback()
    statuses_a = sorted(t.status for t in await statement_txs(session, a["id"]))
    assert statuses_a == ["confirmed", "confirmed", "confirmed", "discarded"]
    assert {t.status for t in await statement_txs(session, b["id"])} == {"pending_review"}
    await session.refresh(loose)
    assert loose.status == "pending_review"
    # Second call: nothing left to do, still a success.
    assert (await client.post(f"/statements/imports/{a['id']}/approve-all", headers=h)).json() == {"approved": 0}
    # Confirmed rows now count towards the balance: 100+200+300+400 minus the discarded one.
    discarded = next(t for t in await statement_txs(session, a["id"]) if t.status == "discarded")
    expected = Decimal("1000.00") - discarded.total_amount
    assert (await client.get(f"/accounts/{acct['id']}", headers=h)).json()["balance"] == f"{-expected:.2f}"


async def test_approve_all_before_apply_does_nothing(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,One,100,"]))
    assert (await client.post(f"/statements/imports/{body['id']}/approve-all", headers=h)).json() == {"approved": 0}


# --- isolation ------------------------------------------------------------------------------------------------------


async def test_user_isolation(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    body = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,One,100,"]))
    await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    theirs = await other_user(client)
    base = f"/statements/imports/{body['id']}"
    assert (await client.get(base, headers=theirs)).status_code == 404
    assert (await client.put(f"{base}/mapping", json={"header_row": 1, "date": 0, "debit": 2}, headers=theirs)).status_code == 404
    assert (await client.post(f"{base}/apply", headers=theirs)).status_code == 404
    assert (await client.post(f"{base}/discard", headers=theirs)).status_code == 404
    assert (await client.post(f"{base}/approve-all", headers=theirs)).status_code == 404
    assert (await client.get("/statements/imports", headers=theirs)).json() == []
    # their own copy of the same file is a separate import and does not see the first user's transactions
    their_acct = await make_account(client, theirs)
    mine = await upload_ok(client, theirs, their_acct["id"], "a.csv", csv_with(["01/03/2026,One,100,"]))
    assert mine["id"] != body["id"] and mine["counts"]["duplicate"] == 0
    assert (await client.post(f"{base}/approve-all", headers=h)).json() == {"approved": 1}
    # no token: 401
    assert (await client.get("/statements/imports")).status_code == 401


async def test_list_imports(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    a = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,One,100,", "02/03/2026,Two,5,"]))
    await client.post(f"/statements/imports/{a['id']}/apply", headers=h)
    b = await upload_ok(client, h, acct["id"], "b.csv", csv_with(["01/03/2026,Three,100,"]))
    listed = (await client.get("/statements/imports", headers=h)).json()
    assert [i["id"] for i in listed] == [b["id"], a["id"]]
    assert listed[1]["status"] == "applied" and listed[1]["added"] == 2 and listed[1]["account_name"] == "HDFC Savings"
    assert listed[0]["status"] == "pending_review" and listed[0]["added"] is None


# --- other file details ---------------------------------------------------------------------------------------------------


async def test_cp1252_semicolon_csv_and_xlsx_roundtrip(client, user_auth):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    text = (
        "Konto;Beispiel\nDate;Narration;Withdrawal;Deposit\n"
        "01-03-2026;Caf\xe9 shop;1.250,00;\n02-03-2026;Cr\xe8me;120;\n03-03-2026;Plain;1250,50;\n04-03-2026;Pay;;3,000\n"
    )
    # an odd file: a preamble line, semicolons and cp1252 bytes. A decimal comma is refused, never guessed.
    body = await upload_ok(client, h, acct["id"], "de.csv", text.encode("cp1252"))
    assert body["counts"] == {"new": 2, "duplicate": 0, "skipped": 2}
    assert {s["reason"] for s in body["skipped"]} == {"Amount could not be read"}
    assert [p["description"] for p in body["preview"]] == ["Cr\xe8me", "Pay"]

    wb = Workbook()
    ws = wb.active
    ws.append(["Date", "Narration", "Withdrawal Amt.", "Deposit Amt."])
    ws.append([datetime(2026, 3, 1), "Text date next", 1234.5, None])
    ws.append(["02/03/2026", "String date", "1,00,000.25", None])
    buf = io.BytesIO()
    wb.save(buf)
    xlsx = await upload_ok(client, h, acct["id"], "x.xlsx", buf.getvalue())
    assert [(r["date"], Decimal(r["amount"])) for r in xlsx["preview"]] == [
        ("2026-03-01", Decimal("1234.50")), ("2026-03-02", Decimal("100000.25"))
    ]


async def test_merchant_extraction():
    from app.statements.service import merchant_of

    assert merchant_of("UPI-SWIGGY-swiggy@icici-ICIC0000001-430211111111-Order") == "SWIGGY"
    assert merchant_of("UPI/DR/430611111111/BIGBASKET/UTIB/bigbasket@axis/Groc") == "BIGBASKET"
    assert merchant_of("NEFT CR-ACME CORP-SALARY NOV") == "ACME CORP"  # "NEFT CR" is channel words
    assert merchant_of("IMPS-430000000000-HDFC-UTIB0000001") == "IMPS-430000000000-HDFC-UTIB0000001"
    assert merchant_of("12345678") == "12345678"


# --- migration ---------------------------------------------------------------------------------------------------------------


async def test_migration_head_down_one_head_and_base():
    db_url = await release_prep._scratch_db(create=True)
    try:
        for args in (("upgrade", "head"), ("check",), ("downgrade", "0004"), ("upgrade", "head"), ("check",), ("downgrade", "base"), ("upgrade", "head")):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            values = await conn.fetch("SELECT unnest(enum_range(NULL::ai_source))::text AS v")
            columns = await conn.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'transactions' AND column_name = 'statement_import_id'"
            )
            tables = await conn.fetch("SELECT tablename FROM pg_tables WHERE tablename = 'statement_imports'")
        finally:
            await conn.close()
        assert "statement" in {r["v"] for r in values} and len(columns) == 1 and len(tables) == 1
    finally:
        await release_prep._scratch_db(create=False)


# --- review round 1 ------------------------------------------------------------------------------------------------------


def _xlsx(rows, far=None):
    wb = Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    if far:
        ws.cell(row=far[0], column=far[1], value="x")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_xlsx_with_a_far_right_cell_stays_bounded():
    import tracemalloc

    content = _xlsx([["Date", "Narration", "Debit", "Credit"], ["01/03/2026", "Coffee", 120, None], ["02/03/2026", "Pay", None, 500]], far=(2, 16000))
    assert len(content) < 100_000
    tracemalloc.start()
    kind, cells = parser.read_cells("wide.xlsx", content)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert kind == "xlsx" and peak < 30 * 1024 * 1024
    assert max(len(r) for r in cells) <= parser.MAX_COLUMNS
    rows = parser.parse_rows(cells, parser.detect_mapping(cells))
    assert [r["amount"] for r in rows] == ["120.00", "500.00"]


def test_unsigned_amounts_follow_the_file_then_the_account():
    _, cells = parser.read_cells("c.csv", fixture_bytes("card_unsigned.csv"))
    # an explicit Cr and no Dr: the unmarked amounts are charges, whatever the account type
    for default in ("credit", "debit"):
        mapping = parser.detect_mapping(cells, default)
        assert mapping["unsigned_as"] == "debit"
        assert [(r["direction"], r["amount"]) for r in parser.parse_rows(cells, mapping)] == [
            ("debit", "1299.00"), ("debit", "119.00"), ("credit", "20000.00"), ("debit", "2499.00"), ("credit", "499.00")
        ]
    # any Dr, minus or parentheses: the unmarked amounts are credits
    plain = [["Date", "Details", "Amount"], ["1/1/26", "A", "100 Dr"], ["2/1/26", "B", "250"], ["3/1/26", "C", "(40)"]]
    assert parser.detect_mapping(plain, "debit")["unsigned_as"] == "credit"
    # no evidence: by account type
    bare = [["Date", "Details", "Amount"], ["1/1/26", "A", "100"], ["2/1/26", "B", "250"]]
    assert parser.detect_mapping(bare, "debit")["unsigned_as"] == "debit"
    assert parser.detect_mapping(bare, "credit")["unsigned_as"] == "credit"


async def test_unsigned_as_is_stored_editable_and_reparses(client, user_auth):
    h = user_auth["headers"]
    bank = await make_account(client, h)
    card = await make_account(client, h, type="credit_card", name="Card")
    plain = b"Date,Details,Amount\n01/03/2026,Shop,100\n02/03/2026,Cafe,250\n"
    on_card = await upload_ok(client, h, card["id"], "p.csv", plain)
    on_bank = await upload_ok(client, h, bank["id"], "p.csv", plain)
    assert on_card["mapping"]["unsigned_as"] == "debit" and {r["direction"] for r in on_card["preview"]} == {"debit"}
    assert on_bank["mapping"]["unsigned_as"] == "credit" and {r["direction"] for r in on_bank["preview"]} == {"credit"}
    flipped = await client.put(
        f"/statements/imports/{on_bank['id']}/mapping", json={**on_bank["mapping"], "unsigned_as": "debit"}, headers=h
    )
    assert flipped.status_code == 200 and {r["direction"] for r in flipped.json()["preview"]} == {"debit"}
    assert (await client.put(f"/statements/imports/{on_bank['id']}/mapping", json={**on_bank["mapping"], "unsigned_as": "x"}, headers=h)).status_code == 422
    # a credit card statement with unsigned charges and Cr payments, end to end
    body = await upload_ok(client, h, card["id"], "u.csv", fixture_bytes("card_unsigned.csv"))
    assert [(r["direction"], Decimal(r["amount"])) for r in body["preview"]][:3] == [
        ("debit", Decimal("1299.00")), ("debit", Decimal("119.00")), ("credit", Decimal("20000.00"))
    ]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("2026/11/05", date(2026, 11, 5)),
        ("Nov 5, 2026", date(2026, 11, 5)),
        ("November 05, 2026", date(2026, 11, 5)),
        ("46331", date(2026, 11, 5)),
        ("46331.0", date(2026, 11, 5)),
        ("1999", None),  # not a serial number
        ("99999", None),
    ],
)
def test_more_date_forms(text, expected):
    assert parser.parse_date(text) == expected


def test_formula_without_saved_value_is_skipped_with_a_reason():
    from openpyxl import Workbook as W

    wb = W()
    ws = wb.active
    ws.append(["Date", "Narration", "Debit", "Credit"])
    ws.append(["01/03/2026", "Fine", 100, None])
    ws["A3"] = "=DATE(2026,3,2)"  # never calculated: no cached value
    ws["B3"] = "Formula date"
    ws["C3"] = 50
    buf = io.BytesIO()
    wb.save(buf)
    _, cells = parser.read_cells("f.xlsx", buf.getvalue())
    rows = parser.parse_rows(cells, parser.detect_mapping(cells))
    assert rows[0]["skip"] is None
    assert rows[1]["skip"] == parser.FORMULA_REASON and "\x00" not in rows[1]["description"]


async def test_duplicate_false_positives(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    # shared surname only: a different person
    await add_tx(session, user_auth, acct["id"], amount="500.00", day=date(2026, 3, 1), description="Priya Kumar")
    # the handle's domain is the app, not the payee
    await add_tx(session, user_auth, acct["id"], amount="300.00", day=date(2026, 3, 1), description="Paytm")
    # genuinely the same payee, first name leading
    await add_tx(session, user_auth, acct["id"], amount="700.00", day=date(2026, 3, 1), description="Rahul")
    body = await upload_ok(
        client, h, acct["id"], "fp.csv",
        csv_with([
            "01/03/2026,UPI-RAHUL KUMAR-rahul@okhdfc-HDFC0000001-430000000001-gift,500,",
            "01/03/2026,UPI-paytmqr@paytm-PYTM0123456-430000000002-Payment,300,",
            "01/03/2026,UPI-RAHUL SHARMA-rahul@okhdfc-HDFC0000001-430000000003-gift,700,",
        ]),
    )
    states = {r["description"][:16]: r["state"] for r in [*body["preview"], *body["duplicates"]]}
    assert states == {"UPI-RAHUL KUMAR-": "new", "UPI-paytmqr@payt": "new", "UPI-RAHUL SHARMA": "duplicate"}


async def test_reference_matches_win_over_description_matches(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    # Two Swiggy transactions of the same amount and day. Row 1 resembles both by name; row 2 carries the reference of "A".
    # A one-pass matcher in file order would let row 1 take A and leave row 2 unmatched.
    task = AITask(user_id=uuid.UUID(user_auth["user"]["id"]), type="sms", status="completed", raw_input="Rs 200 debited. UPI Ref 430999999999")
    session.add(task)
    await session.commit()
    a = await add_tx(session, user_auth, acct["id"], amount="200.00", day=date(2026, 3, 1), description="Swiggy", task=task)
    b = await add_tx(session, user_auth, acct["id"], amount="200.00", day=date(2026, 3, 1), description="Swiggy")
    body = await upload_ok(
        client, h, acct["id"], "steal.csv",
        csv_with([
            "01/03/2026,UPI-SWIGGY-swiggy@icici-ICIC0000001-430111111111-order,200,",
            "01/03/2026,UPI-SOMEONE-x@ybl-YESB0000001-430999999999-misc,200,",
        ]),
    )
    by_line = {r["description"][:12]: r["duplicate_of"] for r in body["duplicates"]}
    assert by_line == {"UPI-SWIGGY-s": str(b.id), "UPI-SOMEONE-": str(a.id)}


async def test_email_text_counts_for_reference_matches(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    task = AITask(user_id=uuid.UUID(user_auth["user"]["id"]), type="email", status="completed", raw_input="Your payment of Rs 640.00 ... transaction id 430888888888 ...")
    session.add(task)
    await session.commit()
    tx = await add_tx(session, user_auth, acct["id"], amount="640.00", day=date(2026, 3, 1), description="No resemblance", source="email", task=task)
    body = await upload_ok(client, h, acct["id"], "e.csv", csv_with(["02/03/2026,UPI-X-y@ybl-YESB0000001-430888888888-z,640,"]))
    assert body["duplicates"][0]["duplicate_of"] == str(tx.id)


async def test_timestamps_compare_by_the_indian_day(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    user_id = uuid.UUID(user_auth["user"]["id"])
    # 2 Mar 2026 23:30 UTC is 3 Mar 05:00 IST. A statement dated 4 Mar is one IST day away, but 2 days from the UTC day.
    session.add(Transaction(
        user_id=user_id, date=datetime(2026, 3, 2, 23, 30, tzinfo=timezone.utc), description="Zomato", total_amount=Decimal("90.00"),
        currency="INR", type="expense", source_account_id=uuid.UUID(acct["id"]), status="confirmed", ai_source="manual",
    ))
    await session.commit()
    body = await upload_ok(client, h, acct["id"], "ist.csv", csv_with(["04/03/2026,UPI-ZOMATO-z@ybl-YESB0000001-430777777777-food,90,"]))
    assert body["counts"]["duplicate"] == 1


async def test_credit_card_payment_matches_an_existing_transfer(client, user_auth, session):
    h = user_auth["headers"]
    bank = await make_account(client, h)
    card = await make_account(client, h, type="credit_card", name="Card")
    user_id = uuid.UUID(user_auth["user"]["id"])
    transfer = Transaction(
        user_id=user_id, date=datetime(2026, 3, 1, tzinfo=timezone.utc), description="Card bill", total_amount=Decimal("20000.00"),
        currency="INR", type="transfer", source_account_id=uuid.UUID(bank["id"]), destination_account_id=uuid.UUID(card["id"]),
        status="confirmed", ai_source="manual",
    )
    session.add(transfer)
    await session.commit()
    content = csv_with(["03/03/2026,PAYMENT RECEIVED THANK YOU,,20000", "03/03/2026,SOMETHING ELSE,,20001"], header="Date,Details,Debit,Credit")
    on_card = await upload_ok(client, h, card["id"], "pay.csv", content)
    assert [r["duplicate_of"] for r in on_card["duplicates"]] == [str(transfer.id)] and on_card["counts"]["new"] == 1
    # three days away is out of range, and a bank account gets no such rule
    far = await upload_ok(client, h, card["id"], "far.csv", csv_with(["04/03/2026,PAYMENT RECEIVED,,20000"], header="Date,Details,Debit,Credit"))
    assert far["counts"]["duplicate"] == 0
    dest = await make_account(client, h, name="Savings 2")
    session.add(Transaction(
        user_id=user_id, date=datetime(2026, 3, 1, tzinfo=timezone.utc), description="Move", total_amount=Decimal("9000.00"),
        currency="INR", type="transfer", source_account_id=uuid.UUID(bank["id"]), destination_account_id=uuid.UUID(dest["id"]),
        status="confirmed", ai_source="manual",
    ))
    await session.commit()
    plain = await upload_ok(client, h, dest["id"], "b.csv", csv_with(["02/03/2026,NEFT RECEIVED,,9000"], header="Date,Details,Debit,Credit"))
    assert plain["counts"]["duplicate"] == 0


async def test_cells_are_cleared_after_apply_and_discard_and_row_count_is_stored(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    a = await upload_ok(client, h, acct["id"], "a.csv", csv_with(["01/03/2026,One,100,", "02/03/2026,Two,200,"]))
    b = await upload_ok(client, h, acct["id"], "b.csv", csv_with(["01/03/2026,Three,100,"]))
    stored = {str(r.id): r for r in (await session.execute(select(StatementImport.id, StatementImport.row_count))).all()}
    assert stored[a["id"]].row_count == 2 and stored[b["id"]].row_count == 1
    await client.post(f"/statements/imports/{a['id']}/apply", headers=h)
    await client.post(f"/statements/imports/{b['id']}/discard", headers=h)
    await session.rollback()
    for import_id in (a["id"], b["id"]):
        cells = (await session.execute(select(func.jsonb_array_length(StatementImport.cells)).where(StatementImport.id == uuid.UUID(import_id)))).scalar_one()
        assert cells == 0
    again = (await client.get(f"/statements/imports/{a['id']}", headers=h)).json()
    assert again["status"] == "applied" and again["counts"]["new"] == 2 and again["columns"] == []
    # a discarded import is read again from the file uploaded again
    reopened = await upload_ok(client, h, acct["id"], "b.csv", csv_with(["01/03/2026,Three,100,"]))
    assert reopened["status"] == "pending_review" and reopened["counts"]["new"] == 1 and reopened["columns"]
    listed = (await client.get("/statements/imports", headers=h)).json()
    assert {i["rows"] for i in listed} == {2, 1}


async def test_duplicates_list_is_separate_and_capped(client, user_auth, session):
    h = user_auth["headers"]
    acct = await make_account(client, h)
    base = date(2026, 1, 1)
    from datetime import timedelta

    for i in range(210):
        session.add(Transaction(
            user_id=uuid.UUID(user_auth["user"]["id"]), date=datetime.combine(base + timedelta(days=i), datetime.min.time(), tzinfo=timezone.utc),
            description="Swiggy", total_amount=Decimal("10.00"), currency="INR", type="expense",
            source_account_id=uuid.UUID(acct["id"]), status="confirmed", ai_source="sms",
        ))
    await session.commit()
    rows = [f"{(base + timedelta(days=i)).strftime('%d/%m/%Y')},UPI-SWIGGY-s@ybl-YESB0000001-43{i:010d}-x,10," for i in range(210)]
    body = await upload_ok(client, h, acct["id"], "many.csv", csv_with(rows))
    assert body["counts"]["duplicate"] == 210 and len(body["duplicates"]) == 200 and body["preview"] == []
