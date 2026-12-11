"""Phase 22 - bulk statement upload: remembered columns, one combined preview, one atomic Add all."""

import io
import uuid

import pytest
from cryptography.fernet import Fernet
from openpyxl import Workbook
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.models import JobRun, StatementImport, StatementLayout, Transaction, TransactionEvidence
from app.statements import parser
from tests.pdf_fixtures import encrypt
from tests.test_phase_16_2 import csv_with, make_account, other_user, upload_ok
from tests.test_phase_16_3 import NO_TABLE_TEXT, PAGE_ONE, PAGE_TWO, prose_pdf, table_pdf

HEADER = "Date,Narration,Debit,Credit"
ODD_HEADER = "When,What,Out,In"  # nothing the detector knows


@pytest.fixture(autouse=True)
def storage(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())
    return tmp_path


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


def month(day_rows: list[tuple[str, str, str, str]], header=HEADER) -> bytes:
    """(date, narration, debit, credit) rows as a CSV."""
    return csv_with([",".join(r) for r in day_rows], header=header)


def jan() -> bytes:
    return month(
        [
            ("2026-01-10", "UPI-SWIGGY-swiggy@icici-430211111111-Order", "450.00", ""),
            ("2026-01-11", "UPI-BIGBASKET-bigbasket@axis-430622222222-Veg", "1200.50", ""),
            ("2026-01-12", "UPI-ZOMATO-zomato@hdfc-430633333333-Dinner", "300.00", ""),
            ("2026-01-13", "UPI-UBER-uber@axis-430644444444-Ride", "210.00", ""),
            ("2026-01-14", "UPI-AMAZON-amazon@apl-430655555555-Books", "799.00", ""),
        ]
    )


def feb() -> bytes:
    """Its first three rows are the last three rows of jan(): statement periods that overlap."""
    return month(
        [
            ("2026-01-12", "UPI-ZOMATO-zomato@hdfc-430633333333-Dinner", "300.00", ""),
            ("2026-01-13", "UPI-UBER-uber@axis-430644444444-Ride", "210.00", ""),
            ("2026-01-14", "UPI-AMAZON-amazon@apl-430655555555-Books", "799.00", ""),
            ("2026-02-03", "UPI-NETFLIX-netflix@icici-430677777777-Plan", "649.00", ""),
            ("2026-02-05", "UPI-IRCTC-irctc@sbi-430688888888-Ticket", "1520.00", ""),
        ]
    )


def xlsx(rows: list[list[str]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def post_batch(client, headers, account_id, files: list[tuple[str, bytes]]):
    return await client.post(
        "/statements/batches",
        data={"account_id": str(account_id)},
        files=[("files", (name, content)) for name, content in files],
        headers=headers,
    )


async def batch_ok(client, headers, account_id, files):
    resp = await post_batch(client, headers, account_id, files)
    assert resp.status_code == 201, resp.text
    return resp.json()


def by_name(view) -> dict:
    return {f["filename"]: f for f in view["files"]}


async def tx_count(maker) -> int:
    async with maker() as s:
        return (await s.execute(select(func.count()).select_from(Transaction))).scalar_one()


@pytest.fixture
async def acct(client, user_auth):
    return await make_account(client, user_auth["headers"])


# ------------------------------------------------------------------ the signature


def test_same_header_gives_the_same_signature_whatever_the_case_or_spacing():
    a = [["Date", "Narration", "Debit", "Credit"], ["1", "x", "2", ""]]
    b = [["  DATE ", "narration", "Debit  ", "CREDIT"], ["9", "y", "", "7"]]
    assert parser.layout_signature(a, 1) == parser.layout_signature(b, 1)
    assert len(parser.layout_signature(a, 1)) == 64


def test_a_different_column_order_or_width_gives_a_different_signature():
    a = [["Date", "Narration", "Debit", "Credit"]]
    assert parser.layout_signature(a, 1) != parser.layout_signature([["Date", "Debit", "Narration", "Credit"]], 1)
    assert parser.layout_signature(a, 1) != parser.layout_signature([["Date", "Narration", "Debit", "Credit", ""], ["a"] * 5], 1)
    assert parser.layout_signature(a, None) is None and parser.layout_signature(a, 5) is None


# ------------------------------------------------------------------ remembered columns


async def test_saved_columns_pre_fill_only_after_an_apply_and_never_add_anything(client, user_auth, maker, acct):
    h = user_auth["headers"]
    odd = month([("2026-01-10", "UPI-SWIGGY-swiggy@icici-430211111111-Order", "450.00", "")], header=ODD_HEADER)
    first = await upload_ok(client, h, acct["id"], "a.csv", odd)
    assert first["mapping_source"] == "detected" and first["mapping"]["header_row"] is None
    columns = {"header_row": 1, "date": 0, "description": 1, "debit": 2, "credit": 3}
    resp = await client.put(f"/statements/imports/{first['id']}/mapping", json=columns, headers=h)
    assert resp.status_code == 200 and resp.json()["mapping_source"] == "user" and resp.json()["counts"]["new"] == 1
    # Chosen but not added: a second file with this header is not pre-filled yet.
    odd2 = month([("2026-02-10", "UPI-ZOMATO-zomato@hdfc-430633333333-Dinner", "300.00", "")], header=ODD_HEADER)
    early = await upload_ok(client, h, acct["id"], "b.csv", odd2)
    assert early["mapping_source"] == "detected" and early["counts"]["new"] == 0
    assert (await client.post(f"/statements/imports/{first['id']}/apply", headers=h)).status_code == 200
    # Added: the layout is remembered, and the next file only starts from it.
    odd3 = month([("2026-03-10", "UPI-UBER-uber@axis-430644444444-Ride", "210.00", "")], header=ODD_HEADER)
    before = await tx_count(maker)
    third = await upload_ok(client, h, acct["id"], "c.csv", odd3)
    assert third["mapping_source"] == "saved" and third["status"] == "pending_review" and third["counts"]["new"] == 1
    assert third["mapping"]["debit"] == 2 and third["mapping"]["date"] == 0
    assert await tx_count(maker) == before  # nothing exists until Add is pressed
    async with maker() as s:
        saved = (await s.execute(select(StatementLayout))).scalars().all()
    assert len(saved) == 1 and "450" not in str(saved[0].mapping) and "SWIGGY" not in str(saved[0].mapping)


async def test_a_saved_mapping_that_does_not_fit_the_file_falls_back_to_detection(client, user_auth, maker, acct):
    h = user_auth["headers"]
    content = jan()
    cells = parser.read_cells("a.csv", content)[1]
    signature = parser.layout_signature(cells, 1)
    wide = {"header_row": 1, "date": 0, "description": 1, "debit": 9, "credit": 3, "reference": None, "amount": None, "type": None, "balance": None, "unsigned_as": None}
    async with maker() as s:
        s.add(StatementLayout(user_id=uuid.UUID(user_auth["user"]["id"]), account_id=uuid.UUID(acct["id"]), signature=signature, mapping=wide))
        await s.commit()
    data = await upload_ok(client, h, acct["id"], "a.csv", content)
    assert data["mapping_source"] == "detected" and data["mapping"]["debit"] == 2 and data["counts"]["new"] == 5


async def test_saved_columns_belong_to_one_account(client, user_auth, maker, acct):
    h = user_auth["headers"]
    other = await make_account(client, h, name="Other Bank")
    first = await upload_ok(client, h, acct["id"], "a.csv", month([("2026-01-10", "UPI-A-a@b-430211111111-x", "5.00", "")], header=ODD_HEADER))
    await client.put(f"/statements/imports/{first['id']}/mapping", json={"header_row": 1, "date": 0, "description": 1, "debit": 2, "credit": 3}, headers=h)
    await client.post(f"/statements/imports/{first['id']}/apply", headers=h)
    elsewhere = await upload_ok(client, h, other["id"], "b.csv", month([("2026-02-10", "UPI-B-b@c-430211111112-y", "6.00", "")], header=ODD_HEADER))
    assert elsewhere["mapping_source"] == "detected" and elsewhere["counts"]["new"] == 0


# ------------------------------------------------------------------ creating a batch


async def test_batch_create_takes_every_format_and_lists_what_it_cannot(client, user_auth, acct):
    h = user_auth["headers"]
    sheet = xlsx([["Date", "Narration", "Debit", "Credit"], ["2026-02-03", "UPI-NETFLIX-netflix@icici-430677777777-Plan", "649.00", ""]])
    files = [
        ("jan.csv", jan()),
        ("feb.xlsx", sheet),
        ("mar.pdf", table_pdf([PAGE_ONE, PAGE_TWO])),
        ("notes.txt", b"hello"),
        ("huge.csv", b"x" * (parser.MAX_FILE_BYTES + 1)),
        ("jan-copy.csv", jan()),
    ]
    view = await batch_ok(client, h, acct["id"], files)
    named = by_name(view)
    assert [n for n, f in named.items() if f["id"]] == ["jan.csv", "feb.xlsx", "mar.pdf"]
    assert {n: f["file_type"] for n, f in named.items() if f["id"]} == {"jan.csv": "csv", "feb.xlsx": "xlsx", "mar.pdf": "pdf"}
    assert named["notes.txt"]["error"] and named["notes.txt"]["id"] is None
    assert named["notes.txt"]["id"] is None and "10 MB" in named["huge.csv"]["error"]
    assert named["jan-copy.csv"]["id"] is None and "twice" in named["jan-copy.csv"]["error"]
    assert view["totals"]["files"] == 3 and view["account_name"] == "HDFC Savings"
    ids = {f["id"] for f in view["files"] if f["id"]}
    fetched = (await client.get(f"/statements/batches/{view['batch_id']}", headers=h)).json()
    assert {f["id"] for f in fetched["files"]} == ids  # the problems are only in the upload's own answer
    for f in view["files"]:
        if f["id"]:
            single = (await client.get(f"/statements/imports/{f['id']}", headers=h)).json()
            assert single["batch_id"] == view["batch_id"]


async def test_batch_create_validates_the_request(client, user_auth, acct):
    h = user_auth["headers"]
    assert (await post_batch(client, h, acct["id"], [("a.csv", jan())] * 25)).status_code == 422
    nothing = await post_batch(client, h, acct["id"], [("a.txt", b"x")])
    assert nothing.status_code == 422
    missing = await post_batch(client, h, uuid.uuid4(), [("a.csv", jan())])
    assert missing.status_code == 404


async def test_a_file_already_added_is_listed_and_a_waiting_one_joins_the_batch(client, user_auth, acct):
    h = user_auth["headers"]
    done = await upload_ok(client, h, acct["id"], "jan.csv", jan())
    await client.post(f"/statements/imports/{done['id']}/apply", headers=h)
    waiting = await upload_ok(client, h, acct["id"], "feb.csv", feb())
    view = await batch_ok(client, h, acct["id"], [("jan-again.csv", jan()), ("feb-again.csv", feb())])
    named = by_name(view)
    assert named["jan-again.csv"]["already_added"] is True and named["jan-again.csv"]["id"] == done["id"]
    assert named["feb.csv"]["id"] == waiting["id"] and view["totals"]["files"] == 1  # joined, under its own name
    assert (await client.get(f"/statements/imports/{waiting['id']}", headers=h)).json()["batch_id"] == view["batch_id"]
    only_added = await post_batch(client, h, acct["id"], [("again.csv", jan())])
    assert only_added.status_code == 422 and "already added" in only_added.json()["detail"]


# ------------------------------------------------------------------ the columns of a group


async def test_a_group_mapping_changes_every_file_of_the_group_and_no_other(client, user_auth, acct):
    h = user_auth["headers"]
    one = month([("2026-01-10", "UPI-A-a@b-430211111111-x", "10.00", "")])
    two = month([("2026-02-10", "UPI-B-b@c-430211111112-y", "20.00", "")])
    other = month([("2026-03-10", "UPI-C-c@d-430211111113-z", "30.00", "")], header="Txn Date,Details,Withdrawals,Deposits")
    view = await batch_ok(client, h, acct["id"], [("one.csv", one), ("two.csv", two), ("other.csv", other)])
    assert sorted(len(g["import_ids"]) for g in view["layouts"]) == [1, 2]
    pair = next(g for g in view["layouts"] if len(g["import_ids"]) == 2)
    assert pair["signature"] and pair["columns"] == ["Date", "Narration", "Debit", "Credit"] and pair["mapping_source"] == "detected"
    columns = {"header_row": 1, "date": 0, "description": 1, "amount": 2, "unsigned_as": "debit"}
    resp = await client.put(f"/statements/batches/{view['batch_id']}/mapping", json={"signature": pair["signature"], "mapping": columns}, headers=h)
    assert resp.status_code == 200, resp.text
    named = by_name(resp.json())
    assert [named[n]["counts"]["new"] for n in ("one.csv", "two.csv", "other.csv")] == [1, 1, 1]
    assert named["one.csv"]["mapping_source"] == "user" and named["two.csv"]["mapping_source"] == "user"
    assert named["other.csv"]["mapping_source"] == "detected"
    for name in ("one.csv", "two.csv", "other.csv"):
        single = (await client.get(f"/statements/imports/{named[name]['id']}", headers=h)).json()
        assert (single["mapping"]["amount"] == 2) == (name != "other.csv")
    # one import failing validation fails the whole call and changes nothing
    first = next(g for g in resp.json()["layouts"] if len(g["import_ids"]) == 2)["import_ids"][0]
    bad = await client.put(f"/statements/batches/{view['batch_id']}/mapping", json={"import_id": first, "mapping": {**columns, "amount": 9}}, headers=h)
    assert bad.status_code == 422
    again = by_name((await client.get(f"/statements/batches/{view['batch_id']}", headers=h)).json())
    assert again["one.csv"]["counts"]["new"] == 1 and again["two.csv"]["counts"]["new"] == 1
    nameless = await client.put(f"/statements/batches/{view['batch_id']}/mapping", json={"mapping": columns}, headers=h)
    assert nameless.status_code == 422


async def test_files_with_the_header_on_different_rows_do_not_share_a_group_and_lose_no_rows(client, user_auth, acct):
    h = user_auth["headers"]
    a = csv_with(["2026-01-10,UPI-SWIGGY-swiggy@icici-430211111111-Order,450.00,", "2026-01-11,UPI-ZOMATO-zomato@hdfc-430633333333-Dinner,300.00,"], header="Statement of account,,,\n" + HEADER)
    b = csv_with(["2026-02-10,UPI-UBER-uber@axis-430644444444-Ride,210.00,", "2026-02-11,UPI-AMAZON-amazon@apl-430655555555-Books,799.00,"])
    view = await batch_ok(client, h, acct["id"], [("a.csv", a), ("b.csv", b)])
    assert sorted((g["mapping"]["header_row"], len(g["import_ids"])) for g in view["layouts"]) == [(1, 1), (2, 1)]
    assert view["layouts"][0]["signature"] == view["layouts"][1]["signature"]  # same header text, different row
    first = view["layouts"][0]
    url = f"/statements/batches/{view['batch_id']}/mapping"
    resp = await client.put(url, json={"signature": first["signature"], "mapping": {**first["mapping"], "reference": None}}, headers=h)
    assert resp.status_code == 422, resp.text  # the signature alone fits both groups: nothing changes
    resp = await client.put(url, json={"import_id": first["import_ids"][0], "mapping": {**first["mapping"], "reference": None}}, headers=h)
    assert resp.status_code == 200, resp.text
    named = by_name(resp.json())
    assert named["a.csv"]["counts"]["new"] == 2 and named["b.csv"]["counts"]["new"] == 2
    assert named["a.csv"]["counts"]["skipped"] == 0 and named["b.csv"]["counts"]["skipped"] == 0
    by_id = {f["id"]: f for f in resp.json()["files"]}
    singles = {n: (await client.get(f"/statements/imports/{named[n]['id']}", headers=h)).json()["mapping"]["header_row"] for n in named}
    assert singles == {"a.csv": 2, "b.csv": 1} and len(by_id) == 2


async def test_group_members_keep_their_own_dr_cr_reading_unless_it_is_changed(client, user_auth, acct):
    h = user_auth["headers"]
    hdr = "Date,Narration,Amount"
    # all unsigned amounts, but one file marks a credit with Cr: its unmarked amounts are debits (a card), the other has none
    one = csv_with(["2026-01-10,UPI-A-a@b-430211111111-x,10.00 Cr", "2026-01-11,UPI-B-b@c-430211111112-y,20.00"], header=hdr)
    two = csv_with(["2026-02-10,UPI-C-c@d-430211111113-z,30.00", "2026-02-11,UPI-D-d@e-430211111114-w,40.00"], header=hdr)
    view = await batch_ok(client, h, acct["id"], [("one.csv", one), ("two.csv", two)])
    ids = {f["filename"]: f["id"] for f in view["files"]}
    before = {n: (await client.get(f"/statements/imports/{i}", headers=h)).json()["mapping"]["unsigned_as"] for n, i in ids.items()}
    assert before["one.csv"] == "debit" and before["two.csv"] != before["one.csv"]
    assert len(view["layouts"]) == 1
    group = view["layouts"][0]
    resp = await client.put(f"/statements/batches/{view['batch_id']}/mapping", json={"signature": group["signature"], "mapping": {**group["mapping"], "reference": None}}, headers=h)
    assert resp.status_code == 200, resp.text
    kept = {n: (await client.get(f"/statements/imports/{i}", headers=h)).json()["mapping"]["unsigned_as"] for n, i in ids.items()}
    assert kept == before
    # changing it is explicit: every member takes the new reading
    other = "credit" if group["mapping"]["unsigned_as"] == "debit" else "debit"
    resp = await client.put(f"/statements/batches/{view['batch_id']}/mapping", json={"signature": group["signature"], "mapping": {**group["mapping"], "unsigned_as": other}}, headers=h)
    assert resp.status_code == 200, resp.text
    changed = {n: (await client.get(f"/statements/imports/{i}", headers=h)).json()["mapping"]["unsigned_as"] for n, i in ids.items()}
    assert set(changed.values()) == {other}


# ------------------------------------------------------------------ one combined preview, one Add all


async def test_overlapping_months_add_each_row_once_and_the_repeats_are_evidence(client, user_auth, maker, acct):
    h = user_auth["headers"]
    view = await batch_ok(client, h, acct["id"], [("feb.csv", feb()), ("jan.csv", jan())])
    named = by_name(view)
    assert [f["filename"] for f in view["files"]] == ["jan.csv", "feb.csv"]  # oldest statement first
    assert named["jan.csv"]["counts"] == {"new": 5, "duplicate": 0, "skipped": 0}
    assert named["feb.csv"]["counts"] == {"new": 2, "duplicate": 0, "skipped": 0}
    assert named["feb.csv"]["repeated"] == 3
    repeats = named["feb.csv"]["duplicates"]
    assert len(repeats) == 3 and all(r["duplicate_in"]["import_id"] == named["jan.csv"]["id"] for r in repeats)
    assert all(r["duplicate_of"] is None for r in repeats)
    assert view["totals"]["new"] == 7 and view["totals"]["duplicate"] == 0 and view["totals"]["repeated"] == 3
    assert await tx_count(maker) == 0

    applied = await client.post(f"/statements/batches/{view['batch_id']}/apply", headers=h)
    assert applied.status_code == 200, applied.text
    done = by_name(applied.json())
    assert done["jan.csv"]["status"] == done["feb.csv"]["status"] == "applied"
    assert (done["jan.csv"]["added"], done["feb.csv"]["added"]) == (5, 2)
    assert applied.json()["totals"]["added"] == 7
    assert await tx_count(maker) == 7
    async with maker() as s:
        evidence = (await s.execute(select(TransactionEvidence).where(TransactionEvidence.link == "duplicate"))).scalars().all()
        jan_txs = set(
            (await s.execute(select(Transaction.id).where(Transaction.statement_import_id == uuid.UUID(named["jan.csv"]["id"])))).scalars()
        )
    assert len(evidence) == 3 and {e.transaction_id for e in evidence} <= jan_txs
    assert all(r["state"] == "duplicate" and r["duplicate_of"] for r in done["feb.csv"]["duplicates"])
    # asking again changes nothing
    again = await client.post(f"/statements/batches/{view['batch_id']}/apply", headers=h)
    assert again.status_code == 200 and await tx_count(maker) == 7

    approved = await client.post(f"/statements/batches/{view['batch_id']}/approve-all", headers=h)
    assert approved.status_code == 200 and approved.json() == {"approved": 7}
    async with maker() as s:
        statuses = set((await s.execute(select(Transaction.status))).scalars())
    assert statuses == {"confirmed"}
    assert (await client.post(f"/statements/batches/{view['batch_id']}/approve-all", headers=h)).json() == {"approved": 0}


async def test_a_batch_add_remembers_the_columns_once(client, user_auth, maker, acct):
    h = user_auth["headers"]
    one = month([("2026-01-10", "UPI-A-a@b-430211111111-x", "10.00", "")], header=ODD_HEADER)
    two = month([("2026-02-10", "UPI-B-b@c-430211111112-y", "20.00", "")], header=ODD_HEADER)
    view = await batch_ok(client, h, acct["id"], [("one.csv", one), ("two.csv", two)])
    columns = {"header_row": 1, "date": 0, "description": 1, "debit": 2, "credit": 3}
    await client.put(f"/statements/batches/{view['batch_id']}/mapping", json={"import_id": view["files"][0]["id"], "mapping": columns}, headers=h)
    assert (await client.post(f"/statements/batches/{view['batch_id']}/apply", headers=h)).status_code == 200
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(StatementLayout))).scalar_one() == 1


async def test_a_failure_in_the_third_file_adds_nothing(client, user_auth, maker, acct):
    h = user_auth["headers"]
    credit = month([("2026-03-10", "NEFT CR-ACME CORP-SALARY", "", "5000.00")])
    view = await batch_ok(client, h, acct["id"], [("jan.csv", jan()), ("feb.csv", feb()), ("mar.csv", credit)])
    async with maker() as s:  # a user who deleted every income category
        from app.models import Category

        await s.execute(Category.__table__.delete().where(Category.path.like("income%")))
        await s.commit()
    resp = await client.post(f"/statements/batches/{view['batch_id']}/apply", headers=h)
    assert resp.status_code == 422 and "mar.csv" in resp.json()["detail"] and "income category" in resp.json()["detail"]
    assert await tx_count(maker) == 0
    async with maker() as s:
        states = set((await s.execute(select(StatementImport.status))).scalars())
        assert (await s.execute(select(func.count()).select_from(StatementLayout))).scalar_one() == 0
    assert states == {"pending_review"}
    named = by_name((await client.get(f"/statements/batches/{view['batch_id']}", headers=h)).json())
    assert named["jan.csv"]["counts"]["new"] == 5  # still there, still pending


# ------------------------------------------------------------------ processing and locked files


async def test_apply_is_refused_while_a_file_is_being_read(client, user_auth, maker, acct):
    h = user_auth["headers"]
    view = await batch_ok(client, h, acct["id"], [("jan.csv", jan()), ("scan.pdf", prose_pdf(NO_TABLE_TEXT))])
    named = by_name(view)
    assert named["scan.pdf"]["status"] == "processing" and named["scan.pdf"]["pages"]["total"] == 1
    assert [(b["filename"], b["reason"]) for b in view["blocked"]] == [("scan.pdf", "processing")]
    resp = await client.post(f"/statements/batches/{view['batch_id']}/apply", headers=h)
    assert resp.status_code == 409 and "scan.pdf" in resp.json()["detail"]
    assert await tx_count(maker) == 0
    gone = await client.post(f"/statements/batches/{view['batch_id']}/discard-file/{named['scan.pdf']['id']}", headers=h)
    assert gone.status_code == 200 and [f["filename"] for f in gone.json()["files"]] == ["jan.csv"]
    assert (await client.post(f"/statements/batches/{view['batch_id']}/apply", headers=h)).status_code == 200
    assert await tx_count(maker) == 5


async def test_one_password_opens_the_locked_files_it_fits_and_counts_one_attempt(client, user_auth, maker, acct, storage):
    h = user_auth["headers"]
    files = [
        ("a.pdf", encrypt(table_pdf([PAGE_ONE]), "s3cret-pw")),
        ("b.pdf", encrypt(table_pdf([PAGE_TWO]), "s3cret-pw")),
        ("c.pdf", encrypt(table_pdf([PAGE_ONE, PAGE_TWO]), "other-pw-1")),
        ("jan.csv", jan()),
    ]
    view = await batch_ok(client, h, acct["id"], files)
    named = by_name(view)
    assert {n for n, f in named.items() if f["status"] == "needs_password"} == {"a.pdf", "b.pdf", "c.pdf"}
    assert (await client.post(f"/statements/batches/{view['batch_id']}/apply", headers=h)).status_code == 409
    url = f"/statements/batches/{view['batch_id']}/unlock"

    wrong = await client.post(url, json={"password": "nope", "remember": False}, headers=h)
    assert wrong.status_code == 422 and wrong.json()["detail"] == "Wrong password" and "nope" not in wrong.text
    async with maker() as s:
        used = (await s.execute(select(func.count()).select_from(JobRun).where(JobRun.name.like("unlock:%")))).scalar_one()
    assert used == 1  # three locked files, one attempt

    ok = await client.post(url, json={"password": "s3cret-pw", "remember": True}, headers=h)
    assert ok.status_code == 200, ok.text
    assert sorted(ok.json()["opened"]) == sorted([named["a.pdf"]["id"], named["b.pdf"]["id"]])
    assert ok.json()["locked"] == [named["c.pdf"]["id"]] and ok.json()["remembered"] is True
    assert "s3cret-pw" not in ok.text
    async with maker() as s:
        used = (await s.execute(select(func.count()).select_from(JobRun).where(JobRun.name.like("unlock:%")))).scalar_one()
    assert used == 1  # a password that fits some files is not a failure
    after = by_name((await client.get(f"/statements/batches/{view['batch_id']}", headers=h)).json())
    assert after["a.pdf"]["status"] == after["b.pdf"]["status"] == "pending_review" and after["c.pdf"]["status"] == "needs_password"
    assert (await client.post(f"/statements/batches/{view['batch_id']}/apply", headers=h)).status_code == 409

    assert (await client.post(f"/statements/batches/{view['batch_id']}/discard-file/{named['c.pdf']['id']}", headers=h)).status_code == 200
    done = await client.post(f"/statements/batches/{view['batch_id']}/apply", headers=h)
    assert done.status_code == 200, done.text
    assert await tx_count(maker) == 5 + 4  # jan.csv, PAGE_ONE (3 rows) and PAGE_TWO (1 row)
    stored = [p for p in (storage / "receipts").rglob("*.pdf")] if (storage / "receipts").exists() else []
    assert stored == []  # applied files are gone from disk


# ------------------------------------------------------------------ other users, reset


async def test_another_users_batch_is_a_404_everywhere(client, user_auth, acct):
    h = user_auth["headers"]
    view = await batch_ok(client, h, acct["id"], [("jan.csv", jan())])
    bid, fid = view["batch_id"], view["files"][0]["id"]
    thief = await other_user(client)
    columns = {"header_row": 1, "date": 0, "description": 1, "debit": 2, "credit": 3}
    calls = [
        client.get(f"/statements/batches/{bid}", headers=thief),
        client.put(f"/statements/batches/{bid}/mapping", json={"import_id": fid, "mapping": columns}, headers=thief),
        client.post(f"/statements/batches/{bid}/unlock", json={"password": "x", "remember": False}, headers=thief),
        client.post(f"/statements/batches/{bid}/discard-file/{fid}", headers=thief),
        client.post(f"/statements/batches/{bid}/apply", headers=thief),
        client.post(f"/statements/batches/{bid}/approve-all", headers=thief),
    ]
    for call in calls:
        assert (await call).status_code == 404
    # and the owner's batch is untouched
    mine = await client.get(f"/statements/batches/{bid}", headers=h)
    assert mine.status_code == 200 and mine.json()["files"][0]["status"] == "pending_review"
    # a file of the owner's cannot be named through the thief's own batch either
    assert (await post_batch(client, thief, acct["id"], [("a.csv", jan())])).status_code == 404


async def test_reset_clears_the_remembered_columns_and_the_batches(client, user_auth, maker, acct):
    h = user_auth["headers"]
    first = await upload_ok(client, h, acct["id"], "a.csv", month([("2026-01-10", "UPI-A-a@b-430211111111-x", "5.00", "")], header=ODD_HEADER))
    await client.put(f"/statements/imports/{first['id']}/mapping", json={"header_row": 1, "date": 0, "description": 1, "debit": 2, "credit": 3}, headers=h)
    await client.post(f"/statements/imports/{first['id']}/apply", headers=h)
    view = await batch_ok(client, h, acct["id"], [("jan.csv", jan()), ("feb.csv", feb())])
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(StatementLayout))).scalar_one() == 1
    resp = await client.post("/auth/reset-data", json={"password": "password123"}, headers=h)
    assert resp.status_code == 200, resp.text
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(StatementLayout))).scalar_one() == 0
        assert (await s.execute(select(func.count()).select_from(StatementImport))).scalar_one() == 0
    assert (await client.get(f"/statements/batches/{view['batch_id']}", headers=h)).status_code == 404
