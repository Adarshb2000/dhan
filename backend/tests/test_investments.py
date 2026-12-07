"""Phase 9.1 — investments: brokerage accounts, holdings imports, prices, portfolio."""

import asyncio
import io
import struct
import uuid
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.investments import parsing, prices, scheduler, service
from app.models import Holding, JobRun, SecurityPrice

TODAY = service.today_ist()

# --- helpers ---------------------------------------------------------------------


def xlsx_bytes(sheets: dict[str, list[list]]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


ZERODHA_EQUITY = [
    ["Equity Holdings Statement as on 2026-12-05"],
    ["Client ID", "AB1234"],
    [],
    ["Symbol", "ISIN", "Sector", "Quantity Available", "Quantity Long Term", "Average Price", "Previous Closing Price"],
    ["INFY", "INE009A01021", "IT", 10, 10, 1500.5, 1600],
    ["NIFTYBEES", "INF204KB14I2", "ETF", 100, 100, 250.25, 260],
    ["TCS", "INE467B01029", "IT", 0, 0, 3000, 3100],
    [],
    ["Total", None],
]
ZERODHA_MF = [
    ["Mutual Funds Holdings Statement"],
    ["Symbol", "ISIN", "Quantity Available", "Average Price"],
    ["Parag Parikh Flexi Cap Fund - Direct Growth", "INF879O01027", 123.456, 60.1234],
]


def zerodha_file() -> bytes:
    return xlsx_bytes({"Equity": ZERODHA_EQUITY, "Mutual Funds": ZERODHA_MF})


async def make_account(client, headers, type="brokerage", name="Zerodha", **kw):
    resp = await client.post("/accounts", json={"name": name, "type": type, "currency": "INR", **kw}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def upload(client, headers, account_id, filename, content, as_of=None):
    data = {"account_id": str(account_id)}
    if as_of:
        data["as_of"] = as_of
    return await client.post("/investments/imports", data=data, files={"file": (filename, content)}, headers=headers)


async def import_and_apply(client, headers, account_id, filename, content, as_of=None):
    resp = await upload(client, headers, account_id, filename, content, as_of)
    assert resp.status_code == 201, resp.text
    done = await client.post(f"/investments/imports/{resp.json()['id']}/apply", headers=headers)
    assert done.status_code == 200, done.text
    return done.json()


def csv_bytes(text: str) -> bytes:
    return text.encode()


# --- I1 / I3: account type + guards --------------------------------------------------


async def test_brokerage_type_allowed_and_cash_balance_unchanged(client, user_auth):
    h = user_auth["headers"]
    acc = await make_account(client, h, opening_balance="500.00")
    assert acc["type"] == "brokerage"
    assert acc["balance"] == "500.00"
    assert acc["holdings_value"] == "0.00"
    bank = await make_account(client, h, type="bank", name="HDFC")
    assert bank["holdings_value"] is None
    resp = await client.post("/accounts", json={"name": "x", "type": "splits"}, headers=h)
    assert resp.status_code == 422


async def test_brokerage_account_is_a_transaction_leg(client, user_auth):
    h = user_auth["headers"]
    acc = await make_account(client, h)
    cats = (await client.get("/categories", headers=h)).json()
    leaf = next(c for c in cats if c["path"] == "income/other-income")
    resp = await client.post(
        "/transactions",
        json={
            "description": "Added funds",
            "total_amount": "1000.00",
            "currency": "INR",
            "type": "income",
            "destination_account_id": acc["id"],
            "date": datetime.now(timezone.utc).isoformat(),
            "components": [{"category_id": leaf["id"], "amount": "1000.00"}],
        },
        headers=h,
    )
    assert resp.status_code == 201, resp.text
    got = (await client.get(f"/accounts/{acc['id']}", headers=h)).json()
    assert got["balance"] == "1000.00"


async def test_import_guards(client, user_auth):
    h = user_auth["headers"]
    bank = await make_account(client, h, type="bank", name="HDFC")
    resp = await upload(client, h, bank["id"], "h.csv", csv_bytes("ISIN,Qty\nINE009A01021,1\n"))
    assert resp.status_code == 422
    resp = await upload(client, h, uuid.uuid4(), "h.csv", csv_bytes("ISIN,Qty\nINE009A01021,1\n"))
    assert resp.status_code == 404


async def test_type_change_blocked_while_holdings_exist(client, user_auth):
    h = user_auth["headers"]
    acc = await make_account(client, h)
    other = await make_account(client, h, name="Groww")
    await import_and_apply(client, h, acc["id"], "h.csv", csv_bytes("ISIN,Qty,Avg Cost\nINE009A01021,5,100\n"))
    resp = await client.put(f"/accounts/{acc['id']}", json={"type": "bank"}, headers=h)
    assert resp.status_code == 422
    resp = await client.put(f"/accounts/{other['id']}", json={"type": "bank"}, headers=h)
    assert resp.status_code == 200
    resp = await client.put(f"/accounts/{acc['id']}", json={"name": "Zerodha 2"}, headers=h)
    assert resp.status_code == 200


# --- I4: parsing ----------------------------------------------------------------------


async def test_zerodha_xlsx_two_sheets(client, user_auth):
    h = user_auth["headers"]
    acc = await make_account(client, h)
    resp = await upload(client, h, acc["id"], "holdings.xlsx", zerodha_file())
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["source"] == "zerodha_xlsx"
    assert body["status"] == "pending_review"
    by_isin = {r["isin"]: r for r in body["diff"]["added"]}
    assert set(by_isin) == {"INE009A01021", "INF204KB14I2", "INF879O01027"}  # TCS qty 0 skipped
    assert by_isin["INE009A01021"]["asset_class"] == "equity"
    assert by_isin["INF204KB14I2"]["asset_class"] == "etf"  # INF isin but BEES name
    assert by_isin["INF879O01027"]["asset_class"] == "mutual_fund"
    assert by_isin["INE009A01021"]["avg_cost"] == "1500.5000"
    assert by_isin["INF879O01027"]["quantity"] == "123.456000"
    assert by_isin["INF879O01027"]["avg_cost"] == "60.1234"


def test_csv_synonyms_and_semicolon():
    text = "Instrument;ISIN;Qty.;Avg. Cost\nHDFC Bank;INE040A01034;3;1,650.50\n"
    # "Qty." normalises to qty
    res = parsing.parse_holdings_file("x.csv", text.encode())
    assert res.source == "generic_csv"
    assert res.rows[0].quantity == Decimal("3.000000")
    assert res.rows[0].avg_cost == Decimal("1650.5000")
    assert res.rows[0].name == "HDFC Bank"


def test_groww_style_headers():
    data = xlsx_bytes({"Holdings": [["Stock Name", "ISIN", "Quantity", "Average buy price"], ["Zomato", "INE758T01015", 7, 120.5]]})
    res = parsing.parse_holdings_file("g.xlsx", data)
    assert res.source == "groww_xlsx"
    assert res.rows[0].avg_cost == Decimal("120.5000")


def test_bad_isin_warns_and_is_skipped_nonin_warns_and_kept():
    text = "ISIN,Qty\nINE009A01021,1\nNOTANISIN,2\nUS0378331005,3\n"
    res = parsing.parse_holdings_file("x.csv", text.encode())
    assert [r.isin for r in res.rows] == ["INE009A01021", "US0378331005"]
    assert any("invalid ISIN" in w for w in res.warnings)
    assert any("non-Indian" in w for w in res.warnings)


def test_duplicates_merged_with_weighted_average_cost():
    text = "ISIN,Qty,Avg Cost\nINE009A01021,10,100\nINE009A01021,30,200\n"
    res = parsing.parse_holdings_file("x.csv", text.encode())
    assert len(res.rows) == 1
    assert res.rows[0].quantity == Decimal("40.000000")
    assert res.rows[0].avg_cost == Decimal("175.0000")
    assert any("merged" in w for w in res.warnings)


def test_duplicate_with_missing_cost_gives_null_cost():
    text = "ISIN,Qty,Avg Cost\nINE009A01021,10,100\nINE009A01021,30,\n"
    res = parsing.parse_holdings_file("x.csv", text.encode())
    assert res.rows[0].avg_cost is None


def test_rows_stop_at_blank_isin():
    text = "ISIN,Qty\nINE009A01021,1\n,\nINE040A01034,5\n"
    res = parsing.parse_holdings_file("x.csv", text.encode())
    assert [r.isin for r in res.rows] == ["INE009A01021"]


def test_formula_xlsx_rejected():
    data = xlsx_bytes({"S": [["ISIN", "Quantity"], ["INE009A01021", "=1+2"]]})
    with pytest.raises(parsing.ParseError, match="formula"):
        parsing.parse_holdings_file("f.xlsx", data)


def test_formula_text_in_csv_rejected():
    with pytest.raises(parsing.ParseError, match="formula"):
        parsing.parse_holdings_file("f.csv", b"ISIN,Qty\nINE009A01021,=1+2\n")


def test_encrypted_garbage_and_macro_rejected():
    with pytest.raises(parsing.ParseError, match="Encrypted"):
        parsing.parse_holdings_file("e.xlsx", bytes.fromhex("D0CF11E0A1B11AE1") + b"\x00" * 100)
    with pytest.raises(parsing.ParseError):
        parsing.parse_holdings_file("g.xlsx", b"this is not a workbook")
    with pytest.raises(parsing.ParseError):
        parsing.parse_holdings_file("g.csv", b"\x00\x01\x02binary")
    with pytest.raises(parsing.ParseError):
        parsing.parse_holdings_file("g.txt", b"ISIN")
    with pytest.raises(parsing.ParseError, match="Macro"):
        parsing.parse_holdings_file("m.xlsm", b"x")
    # xlsx container carrying a vbaProject
    plain = zerodha_file()
    src = zipfile.ZipFile(io.BytesIO(plain))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for info in src.infolist():
            out.writestr(info, src.read(info))
        out.writestr("xl/vbaProject.bin", b"vba")
    with pytest.raises(parsing.ParseError, match="Macro"):
        parsing.parse_holdings_file("m.xlsx", buf.getvalue())


def _corrupt_sheet_member(compression: int) -> bytes:
    """A real workbook whose worksheet member's data is damaged after the CRC was written."""
    src = zipfile.ZipFile(io.BytesIO(zerodha_file()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as out:
        for info in src.infolist():
            out.writestr(info.filename, src.read(info), compress_type=compression)
    raw = bytearray(buf.getvalue())
    with zipfile.ZipFile(io.BytesIO(bytes(raw))) as zf:
        info = next(i for i in zf.infolist() if i.filename.startswith("xl/worksheets/"))
    name_len, extra_len = struct.unpack("<HH", raw[info.header_offset + 26 : info.header_offset + 30])
    start = info.header_offset + 30 + name_len + extra_len
    for k in range(start, start + min(info.compress_size, 40)):
        raw[k] ^= 0xFF
    return bytes(raw)


def test_bad_crc_member_is_parse_error():
    with pytest.raises(parsing.ParseError, match="not a valid .xlsx"):
        parsing.parse_holdings_file("c.xlsx", _corrupt_sheet_member(zipfile.ZIP_STORED))


def test_corrupt_deflate_member_is_parse_error():
    with pytest.raises(parsing.ParseError, match="not a valid .xlsx"):
        parsing.parse_holdings_file("d.xlsx", _corrupt_sheet_member(zipfile.ZIP_DEFLATED))


async def test_corrupt_members_are_422_over_http(client, user_auth):
    h = user_auth["headers"]
    acc = await make_account(client, h)
    for comp in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        resp = await upload(client, h, acc["id"], "c.xlsx", _corrupt_sheet_member(comp))
        assert resp.status_code == 422, resp.text


def test_prefixed_formula_element_rejected():
    plain = xlsx_bytes({"S": [["ISIN", "Quantity"], ["INE009A01021", 1]]})
    src = zipfile.ZipFile(io.BytesIO(plain))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for info in src.infolist():
            data = src.read(info)
            if info.filename.startswith("xl/worksheets/"):
                data = data.replace(b"</sheetData>", b"<x:c><x:f>1+1</x:f></x:c></sheetData>")
            out.writestr(info, data)
    with pytest.raises(parsing.ParseError, match="formula"):
        parsing.parse_holdings_file("p.xlsx", buf.getvalue())


def test_no_header_or_no_rows_is_error():
    with pytest.raises(parsing.ParseError):
        parsing.parse_holdings_file("x.csv", b"Name,Qty\nfoo,1\n")
    with pytest.raises(parsing.ParseError):
        parsing.parse_holdings_file("x.csv", b"ISIN,Qty\nINE009A01021,0\n")


async def test_upload_errors_are_422_and_size_cap(client, user_auth):
    h = user_auth["headers"]
    acc = await make_account(client, h)
    assert (await upload(client, h, acc["id"], "g.xlsx", b"garbage")).status_code == 422
    big = b"ISIN,Qty\n" + b"a" * (5 * 1024 * 1024 + 10)
    resp = await upload(client, h, acc["id"], "big.csv", big)
    assert resp.status_code == 422
    assert "5 MB" in resp.json()["detail"]
    for days in (1, 30):
        future = (TODAY + timedelta(days=days)).isoformat()
        resp = await upload(client, h, acc["id"], "h.csv", csv_bytes("ISIN,Qty\nINE009A01021,1\n"), as_of=future)
        assert resp.status_code == 422


# --- I5: diff / apply / discard --------------------------------------------------------


async def test_diff_apply_replaces_holdings_and_discard(client, user_auth, session):
    h = user_auth["headers"]
    acc = await make_account(client, h)
    first = "ISIN,Name,Qty,Avg Cost\nINE009A01021,Infosys,10,100\nINE040A01034,HDFC Bank,5,200\nINE467B01029,TCS,2,300\n"
    await import_and_apply(client, h, acc["id"], "a.csv", csv_bytes(first))

    second = "ISIN,Name,Qty,Avg Cost\nINE009A01021,Infosys,10,100\nINE040A01034,HDFC Bank,8,200\nINE002A01018,Reliance,4,50\n"
    resp = await upload(client, h, acc["id"], "b.csv", csv_bytes(second))
    body = resp.json()
    assert [r["isin"] for r in body["diff"]["added"]] == ["INE002A01018"]
    assert [(c["isin"], c["old_quantity"], c["new_quantity"]) for c in body["diff"]["changed"]] == [
        ("INE040A01034", "5.000000", "8.000000")
    ]
    assert [r["isin"] for r in body["diff"]["removed"]] == ["INE467B01029"]

    applied = await client.post(f"/investments/imports/{body['id']}/apply", headers=h)
    assert applied.status_code == 200 and applied.json()["status"] == "applied"
    held = {r.isin: r for r in (await session.execute(select(Holding))).scalars().all()}
    assert set(held) == {"INE009A01021", "INE040A01034", "INE002A01018"}
    assert held["INE040A01034"].quantity == Decimal("8")
    assert str(held["INE040A01034"].import_id) == body["id"]
    # applying twice is a conflict
    assert (await client.post(f"/investments/imports/{body['id']}/apply", headers=h)).status_code == 409

    third = await upload(client, h, acc["id"], "c.csv", csv_bytes(first))
    disc = await client.post(f"/investments/imports/{third.json()['id']}/discard", headers=h)
    assert disc.status_code == 200 and disc.json()["status"] == "discarded"
    assert (await client.post(f"/investments/imports/{third.json()['id']}/apply", headers=h)).status_code == 409
    assert len((await session.execute(select(Holding))).scalars().all()) == 3


async def test_stale_import_409_unless_force(client, user_auth):
    h = user_auth["headers"]
    acc = await make_account(client, h)
    csv = csv_bytes("ISIN,Qty\nINE009A01021,1\n")
    await import_and_apply(client, h, acc["id"], "a.csv", csv, as_of=TODAY.isoformat())
    old = await upload(client, h, acc["id"], "b.csv", csv_bytes("ISIN,Qty\nINE009A01021,2\n"), as_of=(TODAY - timedelta(days=10)).isoformat())
    iid = old.json()["id"]
    assert (await client.post(f"/investments/imports/{iid}/apply", headers=h)).status_code == 409
    forced = await client.post(f"/investments/imports/{iid}/apply?force=true", headers=h)
    assert forced.status_code == 200


async def test_import_user_scoping(client, user_auth):
    h = user_auth["headers"]
    acc = await make_account(client, h)
    resp = await upload(client, h, acc["id"], "a.csv", csv_bytes("ISIN,Qty\nINE009A01021,1\n"))
    iid = resp.json()["id"]
    reg = await client.post(
        "/auth/register",
        json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "Other", "default_currency": "INR"},
    )
    other = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    assert (await client.get(f"/investments/imports/{iid}", headers=other)).status_code == 404
    assert (await client.post(f"/investments/imports/{iid}/apply", headers=other)).status_code == 404
    assert (await client.post(f"/investments/imports/{iid}/discard", headers=other)).status_code == 404
    assert (await upload(client, other, acc["id"], "a.csv", csv_bytes("ISIN,Qty\nINE009A01021,1\n"))).status_code == 404
    pf = (await client.get("/investments/portfolio", headers=other)).json()
    assert pf["accounts"] == []
    assert (await client.get(f"/investments/portfolio?account_id={acc['id']}", headers=other)).status_code == 404


# --- I6: prices -------------------------------------------------------------------------

AMFI_TEXT = """Open Ended Schemes(Equity Scheme - Flexi Cap Fund)

Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date

Parag Parikh Mutual Fund

122639;INF879O01027;-;Parag Parikh Flexi Cap Fund - Direct Plan - Growth;Direct;Growth;75.1234;05-Dec-2026
100001;INF000A01011;INF000A01029;Some Fund - Payout;Regular;IDCW;12.5;05-Dec-2026
100002;INF000A01037;-;Closed Fund;Regular;Growth;N.A.;05-Dec-2026
"""


def nse_zip(rows: list[str], member="BhavCopy_NSE_CM_0_0_0_20261204_F_0000.csv") -> bytes:
    header = "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,FinInstrmNm,OpnPric,ClsPric"
    body = "\n".join([header] + rows)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, body)
    return buf.getvalue()


NSE_ROWS = [
    "2026-12-04,2026-12-04,CM,NSE,STK,1,INE009A01021,INFY,EQ,INFOSYS LTD,1500,1610.55",
    "2026-12-04,2026-12-04,CM,NSE,STK,2,IN0020200104,GOLDSGB,GB,SGB 2026,5000,6100.00",
    "2026-12-04,2026-12-04,CM,NSE,STK,3,INE999Z01010,JUNK,EQ,NO PRICE,1,",
]


def test_parse_amfi():
    out = prices.parse_amfi(AMFI_TEXT)
    assert out["INF879O01027"] == (Decimal("75.1234"), date(2026, 12, 5))
    assert out["INF000A01011"][0] == Decimal("12.5") and out["INF000A01029"][0] == Decimal("12.5")
    assert "INF000A01037" not in out  # N.A.
    assert "-" not in out


def test_parse_nse_zip():
    out = prices.parse_nse_zip(nse_zip(NSE_ROWS), date(2026, 12, 4))
    assert out["INE009A01021"] == (Decimal("1610.55"), date(2026, 12, 4))
    assert out["IN0020200104"][0] == Decimal("6100.00")  # GB series kept
    assert "INE999Z01010" not in out


def test_nse_prefers_eq_series_over_others():
    rows = [
        "2026-12-04,2026-12-04,CM,NSE,STK,1,INE009A01021,INFY,EQ,INFOSYS LTD,1,100",
        "2026-12-04,2026-12-04,CM,NSE,STK,2,INE009A01021,INFY,BE,INFOSYS LTD,1,90",
        "2026-12-04,2026-12-04,CM,NSE,STK,3,INE009A01021,INFY,N1,INFOSYS LTD,1,80",
        "2026-12-04,2026-12-04,CM,NSE,STK,4,INE040A01034,HDFCBANK,BE,HDFC,1,10",
        "2026-12-04,2026-12-04,CM,NSE,STK,5,INE040A01034,HDFCBANK,X1,HDFC,1,11",
    ]
    out = prices.parse_nse_zip(nse_zip(rows), date(2026, 12, 4))
    assert out["INE009A01021"][0] == Decimal("100")
    assert out["INE040A01034"][0] == Decimal("10")  # BE beats an unknown series


def test_nse_zip_cap_and_layout(monkeypatch):
    monkeypatch.setattr(prices, "MAX_ZIP_BYTES", 100)
    with pytest.raises(prices.PriceFetchError, match="too large"):
        prices.parse_nse_zip(nse_zip(NSE_ROWS), date(2026, 12, 4))
    monkeypatch.undo()
    with pytest.raises(prices.PriceFetchError):
        prices.parse_nse_zip(b"not a zip", date(2026, 12, 4))
    two = io.BytesIO()
    with zipfile.ZipFile(two, "w") as zf:
        zf.writestr("a.csv", "x")
        zf.writestr("b.csv", "x")
    with pytest.raises(prices.PriceFetchError):
        prices.parse_nse_zip(two.getvalue(), date(2026, 12, 4))


async def test_nse_falls_back_over_holidays(monkeypatch):
    asked = []

    async def fake_get(url):
        asked.append(url)
        if "20261204" in url:
            return nse_zip(NSE_ROWS)
        raise prices.PriceFetchError("404")

    monkeypatch.setattr(prices, "_get", fake_get)
    out = await prices.fetch_nse(date(2026, 12, 6))  # Sunday -> Sat -> Fri
    assert "INE009A01021" in out
    assert len(asked) == 3 and "20261206" in asked[0]


async def test_nse_gives_up_after_seven_days(monkeypatch):
    calls = []

    async def fake_get(url):
        calls.append(url)
        raise prices.PriceFetchError("404")

    monkeypatch.setattr(prices, "_get", fake_get)
    with pytest.raises(prices.PriceFetchError):
        await prices.fetch_nse(date(2026, 12, 6))
    assert len(calls) == 8


async def hold(client, headers, csv_text="ISIN,Name,Qty,Avg Cost\nINE009A01021,Infosys,10,1500\nINF879O01027,PPFAS,100,60\n"):
    acc = await make_account(client, headers)
    await import_and_apply(client, headers, acc["id"], "a.csv", csv_bytes(csv_text))
    return acc


async def test_refresh_stores_only_held_isins(client, user_auth, session, monkeypatch):
    await hold(client, user_auth["headers"])

    async def fake_get(url):
        if "amfi" in url:
            return AMFI_TEXT.encode()
        return nse_zip(NSE_ROWS)

    monkeypatch.setattr(prices, "_get", fake_get)
    summary = await prices.refresh_prices(session, TODAY)
    assert summary["updated"] == 2 and summary["amfi"] == "ok" and summary["nse"] == "ok"
    rows = {p.isin: p for p in (await session.execute(select(SecurityPrice))).scalars().all()}
    assert set(rows) == {"INE009A01021", "INF879O01027"}  # not the SGB, not the other MF
    assert rows["INE009A01021"].source == "nse" and rows["INF879O01027"].source == "amfi"
    assert rows["INE009A01021"].close == Decimal("1610.5500")


async def test_source_failure_keeps_old_prices(client, user_auth, session, monkeypatch):
    await hold(client, user_auth["headers"])
    session.add(SecurityPrice(isin="INE009A01021", price_date=TODAY - timedelta(days=1), close=Decimal("1500"), source="nse"))
    await session.commit()

    async def fake_get(url):
        if "amfi" in url:
            return AMFI_TEXT.encode()
        raise prices.PriceFetchError("down")

    monkeypatch.setattr(prices, "_get", fake_get)
    summary = await prices.refresh_prices(session, TODAY)
    assert summary["nse"] == "failed" and summary["amfi"] == "ok"
    rows = {p.isin: p for p in (await session.execute(select(SecurityPrice))).scalars().all()}
    assert rows["INE009A01021"].close == Decimal("1500.0000")  # untouched
    assert "INF879O01027" in rows


async def test_refresh_without_holdings_does_not_fetch(session, monkeypatch):
    async def boom(url):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(prices, "_get", boom)
    assert (await prices.refresh_prices(session, TODAY))["held"] == 0


# --- I7: schedule / manual refresh --------------------------------------------------------


def ist(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=service.IST).astimezone(timezone.utc)


async def test_scheduler_once_per_day_after_evening(client, user_auth, test_engine, monkeypatch):
    await hold(client, user_auth["headers"])
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    runs = []

    async def fake_refresh(session, today):
        runs.append(today)
        return {}

    monkeypatch.setattr(prices, "refresh_prices", fake_refresh)
    assert await scheduler.run_if_due(maker, now=ist(2026, 12, 7, 15)) is False  # before 20:00, not startup
    assert await scheduler.run_if_due(maker, now=ist(2026, 12, 7, 20, 5)) is True
    assert await scheduler.run_if_due(maker, now=ist(2026, 12, 7, 21)) is False  # same day
    assert await scheduler.run_if_due(maker, now=ist(2026, 12, 8, 20, 1)) is True  # next day
    assert len(runs) == 2


async def test_scheduler_startup_runs_when_missing_once(client, user_auth, test_engine, session, monkeypatch):
    await hold(client, user_auth["headers"])
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    runs = []

    async def fake_refresh(s, today):
        runs.append(today)
        return {}

    monkeypatch.setattr(prices, "refresh_prices", fake_refresh)
    now = ist(2026, 12, 7, 9)
    assert await scheduler.run_if_due(maker, startup=True, now=now) is True
    assert await scheduler.run_if_due(maker, startup=True, now=now + timedelta(minutes=5)) is False  # restart: no refetch
    # recent price present: startup does nothing on a new day
    session.add(SecurityPrice(isin="INE009A01021", price_date=date(2026, 12, 7), close=Decimal("1"), source="nse"))
    await session.commit()
    assert await scheduler.run_if_due(maker, startup=True, now=ist(2026, 12, 8, 9)) is False
    # the evening run is still owed on the same day as an earlier startup run
    assert await scheduler.run_if_due(maker, now=ist(2026, 12, 7, 20, 30)) is True


async def test_scheduler_never_raises(test_engine, monkeypatch):
    def broken():
        raise RuntimeError("db down")

    assert await scheduler.run_if_due(broken, now=ist(2026, 12, 7, 21)) is False


async def test_manual_refresh_rate_limited(client, user_auth, monkeypatch):
    h = user_auth["headers"]
    await hold(client, h)

    async def fake_get(url):
        return AMFI_TEXT.encode() if "amfi" in url else nse_zip(NSE_ROWS)

    monkeypatch.setattr(prices, "_get", fake_get)
    first = await client.post("/investments/prices/refresh", headers=h)
    assert first.status_code == 200 and first.json()["updated"] == 2
    assert (await client.post("/investments/prices/refresh", headers=h)).status_code == 429
    assert (await client.post("/investments/prices/refresh")).status_code == 401


async def test_manual_refresh_gate_expires(session):
    uid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    await service.manual_refresh_gate(session, uid, now)
    with pytest.raises(service.RateLimited):
        await service.manual_refresh_gate(session, uid, now + timedelta(minutes=9))
    await service.manual_refresh_gate(session, uid, now + timedelta(minutes=11))
    assert (await session.execute(select(JobRun))).scalars().first() is not None


# --- I8 / I9: valuation -------------------------------------------------------------------


async def test_portfolio_math_null_cost_stale_and_totals(client, user_auth, session):
    h = user_auth["headers"]
    csv_text = (
        "ISIN,Name,Qty,Avg Cost\n"
        "INE009A01021,Infosys,10.5,1500.3333\n"  # priced, fresh
        "INF879O01027,PPFAS,100,\n"  # no avg cost
        "INE040A01034,HDFC Bank,2,1000\n"  # no price at all
        "INE467B01029,TCS,1,3000\n"  # stale price
    )
    acc = await hold(client, h, csv_text)
    session.add_all(
        [
            SecurityPrice(isin="INE009A01021", price_date=TODAY, close=Decimal("1610.5500"), source="nse"),
            SecurityPrice(isin="INF879O01027", price_date=TODAY - timedelta(days=1), close=Decimal("75.1234"), source="amfi"),
            SecurityPrice(isin="INE467B01029", price_date=TODAY - timedelta(days=9), close=Decimal("3300"), source="nse"),
            SecurityPrice(isin="INE467B01029", price_date=TODAY - timedelta(days=20), close=Decimal("1"), source="nse"),
        ]
    )
    await session.commit()
    pf = (await client.get("/investments/portfolio", headers=h)).json()
    assert pf["currency"] == "INR" and pf["converted"] is False
    rows = {r["isin"]: r for r in pf["accounts"][0]["holdings"]}

    infy = rows["INE009A01021"]
    assert infy["invested"] == "15753.50"  # 10.5 * 1500.3333 = 15753.49965
    assert infy["value"] == "16910.78"  # 10.5 * 1610.55 = 16910.775 -> half up
    assert infy["gain"] == "1157.28"  # 16910.775 - 15753.49965 = 1157.27535
    assert infy["gain_pct"] == "7.35"
    assert infy["stale"] is False and infy["price_date"] == TODAY.isoformat()

    ppfas = rows["INF879O01027"]
    assert ppfas["invested"] is None and ppfas["gain"] is None and ppfas["gain_pct"] is None
    assert ppfas["value"] == "7512.34"

    assert rows["INE040A01034"]["price"] is None and rows["INE040A01034"]["stale"] is True
    assert rows["INE040A01034"]["value"] is None
    tcs = rows["INE467B01029"]
    assert tcs["price"] == "3300.0000" and tcs["stale"] is True  # latest price used, 9 days old

    totals = pf["totals"]
    assert totals["value"] == "27723.12"  # 16910.775 + 7512.34 + 3300
    assert totals["invested"] == "20753.50"  # 15753.49965 + 2000 + 3000
    assert totals["unpriced"] == 1
    # gain over holdings with both price and cost: infy + tcs
    assert totals["gain"] == "1457.28"
    assert totals["gain_pct"] == "7.77"  # 1457.27535 / 18753.49965 * 100
    assert pf["accounts"][0]["snapshot_as_of"] == TODAY.isoformat()
    assert pf["accounts"][0]["totals"]["value"] == totals["value"]

    one = (await client.get(f"/investments/portfolio?account_id={acc['id']}", headers=h)).json()
    assert len(one["accounts"]) == 1


async def test_portfolio_converts_to_default_currency(client, user_auth, session, monkeypatch):
    h = user_auth["headers"]
    await hold(client, h)
    session.add(SecurityPrice(isin="INE009A01021", price_date=TODAY, close=Decimal("1000"), source="nse"))
    await session.commit()
    from app.models import User

    user = (await session.execute(select(User))).scalars().one()
    user.default_currency = "USD"
    await session.commit()

    async def fake_fetch(base):
        return {"USD": Decimal("0.012")}

    monkeypatch.setattr("app.currency.service.fetch_latest_rates", fake_fetch)
    pf = (await client.get("/investments/portfolio", headers=h)).json()
    assert pf["currency"] == "USD" and pf["converted"] is True
    assert pf["totals"]["value"] == "120.00"  # 10 * 1000 * 0.012
    assert pf["accounts"][0]["totals"]["value"] == "10000.00"  # per account stays INR
    assert pf["accounts"][0]["holdings"][0]["value"] == "10000.00"


async def test_portfolio_falls_back_to_inr_without_rate(client, user_auth, session):
    h = user_auth["headers"]
    await hold(client, h)
    session.add(SecurityPrice(isin="INE009A01021", price_date=TODAY, close=Decimal("1000"), source="nse"))
    from app.models import User

    user = (await session.execute(select(User))).scalars().one()
    user.default_currency = "EUR"
    await session.commit()
    resp = await client.get("/investments/portfolio", headers=h)  # FX API disabled by conftest
    assert resp.status_code == 200
    assert resp.json()["currency"] == "INR" and resp.json()["converted"] is False


async def test_accounts_show_holdings_value_cash_unchanged(client, user_auth, session):
    h = user_auth["headers"]
    acc = await make_account(client, h, opening_balance="250.00")
    await import_and_apply(client, h, acc["id"], "a.csv", csv_bytes("ISIN,Qty\nINE009A01021,10\n"))
    session.add(SecurityPrice(isin="INE009A01021", price_date=TODAY, close=Decimal("123.456"), source="nse"))
    await session.commit()
    listing = {a["id"]: a for a in (await client.get("/accounts", headers=h)).json()}
    assert listing[acc["id"]]["balance"] == "250.00"
    assert listing[acc["id"]]["holdings_value"] == "1234.56"
    assert all(a["holdings_value"] is None for a in listing.values() if a["id"] != acc["id"])
    detail = (await client.get(f"/accounts/{acc['id']}", headers=h)).json()
    assert detail["balance"] == "250.00" and detail["holdings_value"] == "1234.56"


async def test_manual_refresh_slow_returns_202_and_finishes(client, user_auth, session, monkeypatch):
    from app.investments import router as inv_router

    h = user_auth["headers"]
    await hold(client, h)
    gate = asyncio.Event()

    async def slow_get(url):
        await gate.wait()
        return AMFI_TEXT.encode() if "amfi" in url else nse_zip(NSE_ROWS)

    monkeypatch.setattr(prices, "_get", slow_get)
    monkeypatch.setattr(inv_router, "MANUAL_REFRESH_WAIT", 0.05)
    resp = await client.post("/investments/prices/refresh", headers=h)
    assert resp.status_code == 202
    assert "still running" in resp.json()["detail"]
    gate.set()
    for _ in range(100):
        if not inv_router._refresh_tasks:
            break
        await asyncio.sleep(0.05)
    assert len((await session.execute(select(SecurityPrice))).scalars().all()) == 2


async def test_bounded_scheduler_times_out_without_raising(client, user_auth, test_engine, monkeypatch):
    await hold(client, user_auth["headers"])
    maker = async_sessionmaker(test_engine, expire_on_commit=False)

    async def hang(*a, **k):
        await asyncio.sleep(30)

    monkeypatch.setattr(scheduler, "run_if_due", hang)
    assert await scheduler.run_if_due_bounded(maker, timeout=0.05) is False


async def test_amfi_prices_survive_nse_timeout(client, user_auth, session, monkeypatch):
    await hold(client, user_auth["headers"])

    async def fake_get(url):
        if "amfi" in url:
            return AMFI_TEXT.encode()
        await asyncio.sleep(30)

    monkeypatch.setattr(prices, "_get", fake_get)
    monkeypatch.setattr(prices, "NSE_TIMEOUT", 0.05)
    summary = await prices.refresh_prices(session, TODAY)
    assert summary["amfi"] == "ok" and summary["nse"] == "failed" and summary["updated"] == 1
    rows = (await session.execute(select(SecurityPrice))).scalars().all()
    assert [r.isin for r in rows] == ["INF879O01027"]


async def test_amfi_prices_committed_before_outer_cancel(client, user_auth, session, test_engine, monkeypatch):
    await hold(client, user_auth["headers"])

    async def fake_get(url):
        if "amfi" in url:
            return AMFI_TEXT.encode()
        await asyncio.sleep(30)

    monkeypatch.setattr(prices, "_get", fake_get)
    maker = async_sessionmaker(test_engine, expire_on_commit=False)

    async def run():
        async with maker() as s:
            await prices.refresh_prices(s, TODAY)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):  # the worker's overall cap firing during the NSE fallback
            await run()
    rows = (await session.execute(select(SecurityPrice))).scalars().all()
    assert [r.isin for r in rows] == ["INF879O01027"]


async def test_running_refresh_202_does_not_use_up_rate_limit_slot(client, user_auth, session, monkeypatch):
    from app.investments import router as inv_router

    h = user_auth["headers"]
    await hold(client, h)
    gate = asyncio.Event()

    async def slow_get(url):
        await gate.wait()
        return AMFI_TEXT.encode() if "amfi" in url else nse_zip(NSE_ROWS)

    monkeypatch.setattr(prices, "_get", slow_get)
    monkeypatch.setattr(inv_router, "MANUAL_REFRESH_WAIT", 0.05)
    assert (await client.post("/investments/prices/refresh", headers=h)).status_code == 202
    marked = (await session.execute(select(JobRun))).scalars().all()
    # a second call while the first still runs: 202, and the slot timestamp is unchanged
    before = {j.name: j.last_run_at for j in marked}
    assert (await client.post("/investments/prices/refresh", headers=h)).status_code == 202
    await session.rollback()
    after = {j.name: j.last_run_at for j in (await session.execute(select(JobRun))).scalars().all()}
    assert before == after and len(after) == 1
    gate.set()
    for _ in range(100):
        if not inv_router._refresh_tasks:
            break
        await asyncio.sleep(0.05)
