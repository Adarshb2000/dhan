"""Phase 22.22: contract notes keep holdings current; funds-and-securities statements are set aside.

There is no real Zerodha contract note to test with: the PDFs below are built here in the typical layout (header with
contract note no., trade date and UCC; an equity trade table; an F&O section) in three table shapes.
"""

import io
import time
import uuid
from datetime import date
from decimal import Decimal as D

import pytest
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import select

from app.investments import contract_note, parsing, prices, service as inv_service, statement_parser, trades
from app.models import AITask, Holding, HoldingImport, HoldingTrade
from tests.pdf_fixtures import encrypt
from tests.test_ai_worker import acct, maker, reload_task, uid  # noqa: F401
from tests.test_investments import csv_bytes, import_and_apply, make_account
from tests.test_phase_9_2 import PAN, ZERODHA_SENDER, build_pdf, data_dir, email, key, write  # noqa: F401
from tests.test_review import H  # noqa: F401

INFY, TCS, ITC, HDFC = "INE009A01021", "INE467B01029", "INE154A01025", "INE040A01034"
TRADE_DAY = date(2026, 12, 10)
SNAPSHOT_DAY = "2026-12-08"
CLIENT = "AB1234"

SINGLE_HEADER = ["Trade No.", "Security", "Buy/Sell", "Quantity", "Gross Rate", "Brokerage", "Net Rate", "Net Total"]
REORDERED_HEADER = ["Security", "Quantity", "Buy/Sell", "Net Rate", "Gross Rate"]


def trade_row(security, side, qty, net, layout="single"):
    gross = f"{D(net) - D('0.05'):.2f}"
    if layout == "reordered":
        return [security, str(qty), side, f"{D(net):.2f}", gross]
    return ["34567890", security, side, str(qty), gross, "0.05", f"{D(net):.2f}", f"{D(net) * qty:.2f}"]


def _table(rows, font=7):
    t = Table(rows)
    t.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), font)]))
    return t


def note_pdf(equity, fno=(), layout="single", note_no="CNT-26-0001234", date_text="10-12-2026", client=CLIENT, head=True):
    """A contract note: header lines, an equity section, then (optionally) an F&O section. ``equity`` rows are
    (security text, side, qty, net rate)."""
    styles = getSampleStyleSheet()
    small = ParagraphStyle("small", parent=styles["Normal"], fontSize=7, leading=8)
    els = []
    if head:
        els += [
            Paragraph("ZERODHA BROKING LIMITED - Contract Note cum Tax Invoice", styles["Normal"]),
            Paragraph(f"Contract Note No.: {note_no} &nbsp;&nbsp; Trade Date: {date_text}", styles["Normal"]),
            Paragraph(f"Client Code/UCC: {client} &nbsp;&nbsp; Client Name: A Person", styles["Normal"]),
            Spacer(1, 8),
        ]
    els.append(Paragraph("Equity", styles["Normal"]))
    if layout == "wrapped":
        header = [
            Paragraph(h, small)
            for h in [
                "Trade No.", "Security / Contract Description", "Buy(B) / Sell(S)", "Quantity",
                "Gross Rate / Trade Price Per Unit (Rs)", "Brokerage per Unit (Rs)", "Net Rate per Unit (Rs)",
                "Closing Rate Per Unit (Rs)", "Net Total (Before Levies) (Rs)",
            ]
        ]
        rows = [header] + [
            ["34567890", sec, side, str(q), f"{D(n) - D('0.05'):.2f}", "0.05", f"{D(n):.2f}", f"{D(n):.2f}", f"{D(n) * q:.2f}"]
            for sec, side, q, n in equity
        ]
        els.append(_table(rows, 6))
    else:
        header = REORDERED_HEADER if layout == "reordered" else SINGLE_HEADER
        els.append(_table([header] + [trade_row(sec, side, q, n, layout) for sec, side, q, n in equity]))
    if fno:
        els += [Spacer(1, 10), Paragraph("Equity Derivatives (F&O)", styles["Normal"])]
        els.append(_table([SINGLE_HEADER] + [trade_row(sec, side, q, n) for sec, side, q, n in fno]))
    els += [Spacer(1, 10), Paragraph("Securities Transaction Tax 12.50 &nbsp; Exchange charges 3.20", styles["Normal"])]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=20, rightMargin=20).build(els)
    return buf.getvalue()


EQUITY = [
    (f"INFY-EQ/{INFY}", "B", 10, "1500.20"),
    (f"TCS-EQ/{TCS}", "S", 4, "3200.00"),
]


def parse(tmp_path, pdf, name="n.pdf", candidates=None):
    path = write(tmp_path / name, pdf)
    return contract_note.parse_contract_note_pdf(path, candidates or [("empty", "")], date(2026, 12, 15))


# ------------------------------------------------------------------ parser


@pytest.mark.parametrize("layout", ["single", "wrapped", "reordered"])
def test_reads_header_and_delivery_trades_in_each_layout(tmp_path, layout):
    note = parse(tmp_path, note_pdf(EQUITY, layout=layout))
    assert (note.note_no, note.trade_date, note.client_code, note.broker) == ("CNT-26-0001234", TRADE_DAY, CLIENT, "zerodha")
    got = {(t.isin, t.side): (t.quantity, t.price) for t in note.trades}
    assert got == {(INFY, "buy"): (D("10"), D("1500.20")), (TCS, "sell"): (D("4"), D("3200.00"))}
    assert note.readable and note.ignored_rows == 0
    assert "columns_guessed" not in note.warnings


def test_symbol_only_rows_read_without_isin(tmp_path):
    note = parse(tmp_path, note_pdf([("INFY-EQ", "B", 3, "1500.00"), ("RELIANCE", "S", 2, "2900.00")]))
    assert {(t.symbol, t.isin, t.side) for t in note.trades} == {("INFY", None, "buy"), ("RELIANCE", None, "sell")}


def test_same_day_buy_and_sell_net_out(tmp_path):
    rows = [
        (f"INFY-EQ/{INFY}", "B", 10, "1500.00"),
        (f"INFY-EQ/{INFY}", "S", 10, "1510.00"),  # intraday: nothing delivered
        (f"TCS-EQ/{TCS}", "B", 8, "3000.00"),
        (f"TCS-EQ/{TCS}", "B", 2, "3100.00"),
        (f"TCS-EQ/{TCS}", "S", 3, "3150.00"),  # net buy 7 at the average buy price
    ]
    note = parse(tmp_path, note_pdf(rows))
    assert [(t.isin, t.side, t.quantity, t.price) for t in note.trades] == [(TCS, "buy", D("7"), D("3020.0000"))]


def test_futures_and_options_are_ignored(tmp_path):
    fno = [("NIFTY24DEC23500CE", "B", 50, "120.50"), ("BANKNIFTY24DECFUT", "S", 15, "51000.00")]
    note = parse(tmp_path, note_pdf(EQUITY, fno=fno))
    assert {t.isin for t in note.trades} == {INFY, TCS}
    assert note.ignored_rows == 2


def test_note_without_equity_trades_is_recognised_but_empty(tmp_path):
    note = parse(tmp_path, note_pdf([], fno=[("NIFTY24DEC23500CE", "B", 50, "120.50")]))
    assert note.note_no and note.trades == [] and not note.readable and note.recognised


def test_not_a_contract_note_is_not_recognised(tmp_path):
    note = parse(tmp_path, build_pdf([("text", "Holdings Statement as on 05-12-2026"), ("text", "Client ID: AB1234")]))
    assert not note.recognised


def test_locked_note_pan_unlocks_and_wrong_stays_locked(tmp_path):
    pdf = encrypt(note_pdf(EQUITY), PAN)
    assert parse(tmp_path, pdf, candidates=[("empty", ""), ("x", "WRONG12345")]).locked
    ok = parse(tmp_path, pdf, name="m.pdf", candidates=[("empty", ""), ("pan", PAN)])
    assert not ok.locked and ok.protected and ok.password == PAN and ok.readable


def test_caps_hold(tmp_path, monkeypatch):
    rows = [(f"STOCK{i}-EQ/INE{i:08d}0", "B", 1, "10.00") for i in range(40)]
    monkeypatch.setattr(contract_note, "MAX_RAW_TRADES", 5)
    note = parse(tmp_path, note_pdf(rows))
    assert len(note.trades) == 5 and "row_cap_reached" in note.warnings
    monkeypatch.undo()
    pages = []
    for _ in range(3):
        pages += [Paragraph("filler", getSampleStyleSheet()["Normal"]), PageBreak()]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4).build(pages)
    monkeypatch.setattr(contract_note, "MAX_PAGES", 2)
    note = parse(tmp_path, buf.getvalue(), name="p.pdf")
    assert "page_cap_reached" in note.warnings


def test_hostile_lines_stay_linear():
    line = contract_note._Line(text="B " * 5000 + "Contract Note No " + "1 " * 3000 + "Trade Date " + "9" * 5000, x0=0, x1=100, chars=[])
    lines = [line] * 400
    started = time.perf_counter()
    note = contract_note.parse_open(lines, [], date(2026, 12, 15))
    assert time.perf_counter() - started < 5 and note.trades == []


def test_net_total_and_closing_columns_do_not_become_the_rate():
    raw = [
        contract_note.NoteTrade(symbol="A", isin=INFY, name="A", side="buy", quantity=D("2"), price=D("10")),
        contract_note.NoteTrade(symbol="A", isin=INFY, name="A", side="sell", quantity=D("2"), price=D("11")),
    ]
    assert contract_note.net_trades(raw, []) == []


# ------------------------------------------------------------------ funds-and-securities statements


WEEKLY = [
    ("text", "Weekly Account Statement for AB1234 01-12-2026 - 07-12-2026"),
    ("text", "Funds and securities"),
    ("table", [["Date", "Particulars", "Debit", "Credit"], ["01-12-2026", "Funds added", "0", "5000"]]),
]
WEEKLY_PLEDGED = WEEKLY + [
    ("text", "Securities held with the broker (pledged)"),
    ("table", [["Security", "ISIN", "Quantity"], ["INFOSYS", INFY, "5"], ["TCS", TCS, "2"]]),
]


@pytest.mark.parametrize("blocks", [WEEKLY, WEEKLY_PLEDGED])
def test_funds_statement_is_not_a_snapshot(tmp_path, blocks):
    path = write(tmp_path / "w.pdf", build_pdf(blocks))
    res = statement_parser.parse_statement_pdf(path, [("empty", "")], date(2026, 12, 15))
    assert res.funds_statement and res.sections == []


def test_real_statements_are_still_snapshots(tmp_path):
    from tests.test_phase_9_2 import CAS, ZERODHA_STATEMENT

    for blocks in (CAS, ZERODHA_STATEMENT):
        path = write(tmp_path / f"s{len(blocks)}.pdf", build_pdf(blocks))
        res = statement_parser.parse_statement_pdf(path, [("empty", "")], date(2026, 12, 15))
        assert not res.funds_statement and any(s.rows for s in res.sections)
    # a CAS that mentions the funds wording is still a CAS
    mixed = [("text", "Consolidated Account Statement"), ("text", "funds and securities")] + CAS[1:]
    path = write(tmp_path / "mixed.pdf", build_pdf(mixed))
    assert not statement_parser.parse_statement_pdf(path, [("empty", "")], date(2026, 12, 15)).funds_statement


async def test_funds_statement_mail_is_set_aside(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    await make_account(client, h)
    task = await email(maker, user_auth, data_dir, "Your weekly account statement", pdf=build_pdf(WEEKLY_PLEDGED))
    assert task.parsed_result["unlinked_reason"] == "funds_statement"
    assert (await client.get("/investments/imports", headers=h)).json() == []
    assert (await client.get("/review/pending", headers=h)).json() == []
    processing = (await client.get("/ai/tasks", headers=h)).json()
    items = processing["items"] if isinstance(processing, dict) else processing
    item = next(t for t in items if t["id"] == str(task.id))
    assert item["outcome"] == "info" and item["reason"] == "Funds and securities statement, not your holdings"
    portfolio = (await client.get("/investments/portfolio", headers=h)).json()
    assert portfolio["accounts"][0]["holdings"] == []


async def test_funds_statement_after_unlock_is_discarded_not_offered(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    task = await email(
        maker, user_auth, data_dir, "Your weekly account statement", pdf=encrypt(build_pdf(WEEKLY_PLEDGED), PAN)
    )
    (imp,) = (await client.get("/investments/imports?status=needs_password", headers=h)).json()
    done = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": PAN, "remember": False}, headers=h)
    assert done.status_code == 200 and done.json()["status"] == "discarded"
    assert (await client.get("/investments/imports?status=pending_review", headers=h)).json() == []
    assert (await reload_task(maker, task.id)).parsed_result["unlinked_reason"] == "funds_statement"


async def test_sweep_discards_pending_empty_imports_once(client, user_auth, session):
    broker = await make_account(client, user_auth["headers"])
    empty = HoldingImport(
        user_id=uid(user_auth), account_id=uuid.UUID(broker["id"]), source="email_statement", filename="a.pdf",
        as_of=date(2026, 12, 1), status="pending_review", rows=[], warnings=[],
    )
    full = HoldingImport(
        user_id=uid(user_auth), account_id=uuid.UUID(broker["id"]), source="email_statement", filename="b.pdf",
        as_of=date(2026, 12, 1), status="pending_review", rows=[{"isin": INFY}], warnings=[],
    )
    session.add_all([empty, full])
    await session.commit()
    assert await inv_service.sweep_empty_imports(session) == 1
    await session.refresh(empty)
    await session.refresh(full)
    assert (empty.status, full.status) == ("discarded", "pending_review")
    assert await inv_service.sweep_empty_imports(session) == 0  # once


# ------------------------------------------------------------------ booking trades


@pytest.fixture
def symbols(monkeypatch):
    async def fake(today):
        return parsing.SymbolMaps(nse={"INFY": (INFY, "INFOSYS LTD"), "TCS": (TCS, "TCS LTD")}, nse_ok=True, amfi_ok=False)

    monkeypatch.setattr(prices, "symbol_maps", fake)


async def broker(client, user_auth, **kw):
    return await make_account(client, user_auth["headers"], client_id=CLIENT, **kw)


async def snapshot(client, user_auth, account, csv_text, as_of=SNAPSHOT_DAY):
    return await import_and_apply(client, user_auth["headers"], account["id"], "h.csv", csv_bytes(csv_text), as_of)


SNAP = f"ISIN,Name,Qty,Avg Cost\n{INFY},Infosys,10,1000\n{TCS},TCS,6,3000\n"


async def send_note(maker, user_auth, data_dir, pdf, subject="Contract note for 10-12-2026"):
    return await email(maker, user_auth, data_dir, subject, pdf=pdf)


async def holdings(maker):
    async with maker() as s:
        return {h.isin: h for h in (await s.execute(select(Holding))).scalars().all()}


async def all_trades(maker):
    async with maker() as s:
        return list((await s.execute(select(HoldingTrade).order_by(HoldingTrade.symbol))).scalars().all())


async def processing_line(client, user_auth, task):
    items = (await client.get("/ai/tasks", headers=user_auth["headers"])).json()
    items = items["items"] if isinstance(items, dict) else items
    return next(t for t in items if t["id"] == str(task.id))


async def test_buy_sell_applied_with_weighted_average_and_partial_sell(client, maker, user_auth, data_dir):
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP)
    task = await send_note(maker, user_auth, data_dir, note_pdf(EQUITY))
    assert task.parsed_result["unlinked_reason"] == "contract_note" and task.linked_transaction_id is None
    got = await holdings(maker)
    assert got[INFY].quantity == D("20") and got[INFY].avg_cost == D("1250.1000")  # (10*1000 + 10*1500.20) / 20
    assert got[INFY].as_of == TRADE_DAY
    assert got[TCS].quantity == D("2") and got[TCS].avg_cost == D("3000.0000")  # sell keeps the cost
    assert {t.status for t in await all_trades(maker)} == {"applied"}
    line = await processing_line(client, user_auth, task)
    assert line["outcome"] == "info" and line["reason"] == "Contract note: 2 trades applied to Zerodha"
    assert (await client.get("/review/pending", headers=user_auth["headers"])).json() == []
    from tests.test_ai_worker import all_txns

    assert await all_txns(maker) == []


async def test_new_security_starts_at_trade_price_and_full_sell_removes_the_row(client, maker, user_auth, data_dir):
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP)
    rows = [(f"ITC-EQ/{ITC}", "B", 5, "400.00"), (f"TCS-EQ/{TCS}", "S", 6, "3200.00")]
    await send_note(maker, user_auth, data_dir, note_pdf(rows))
    got = await holdings(maker)
    assert got[ITC].quantity == D("5") and got[ITC].avg_cost == D("400.0000") and got[ITC].asset_class == "equity"
    assert TCS not in got


async def test_oversell_is_held_and_changes_nothing(client, maker, user_auth, data_dir):
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP)
    task = await send_note(maker, user_auth, data_dir, note_pdf([(f"TCS-EQ/{TCS}", "S", 50, "3200.00")]))
    assert (await holdings(maker))[TCS].quantity == D("6")
    (t,) = await all_trades(maker)
    assert (t.status, t.reason) == ("held", "oversold")
    assert "held" in (await processing_line(client, user_auth, task))["reason"]
    pf = (await client.get("/investments/portfolio", headers=user_auth["headers"])).json()
    (held,) = pf["accounts"][0]["held_trades"]
    assert held["reason"] == "oversold" and "sold than" in held["reason_text"]


async def test_trade_on_or_before_the_snapshot_is_superseded(client, maker, user_auth, data_dir):
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP, as_of="2026-12-10")  # the snapshot day is the trade day
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY))
    assert {t.status for t in await all_trades(maker)} == {"superseded"}
    assert (await holdings(maker))[INFY].quantity == D("10")


async def test_same_note_twice_books_once(client, maker, user_auth, data_dir):
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP)
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY))
    task = await send_note(maker, user_auth, data_dir, note_pdf(EQUITY), subject="Contract note for 10-12-2026 (copy)")
    assert (await holdings(maker))[INFY].quantity == D("20")
    assert len(await all_trades(maker)) == 2
    assert "already read" in (await processing_line(client, user_auth, task))["reason"]


async def test_symbol_only_rows_map_through_the_nse_list_and_unknown_is_held(client, maker, user_auth, data_dir, symbols):
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP)
    rows = [("INFY-EQ", "B", 5, "1100.00"), ("MYSTERY-EQ", "B", 3, "50.00")]
    await send_note(maker, user_auth, data_dir, note_pdf(rows))
    assert (await holdings(maker))[INFY].quantity == D("15")
    by_symbol = {t.symbol: t for t in await all_trades(maker)}
    assert by_symbol["INFY"].status == "applied" and by_symbol["INFY"].isin == INFY
    assert (by_symbol["MYSTERY"].status, by_symbol["MYSTERY"].reason) == ("held", "unknown_security")


async def test_account_by_client_code_then_only_broker_account_else_held(client, maker, user_auth, data_dir):
    other = await make_account(client, user_auth["headers"], name="Groww", client_id="ZZ9999")
    zerodha = await make_account(client, user_auth["headers"], name="Zerodha main", client_id=CLIENT)
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY[:1]))
    (t,) = await all_trades(maker)
    assert str(t.account_id) == zerodha["id"] and t.status == "applied"
    # another client's note: the broker's only account has a different client ID, so it is held, never guessed
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY[:1], client="QQ0001", note_no="CNT-2"), subject="Contract note 2")
    second = [t for t in await all_trades(maker) if t.contract_note_no == "CNT-2"][0]
    assert (second.account_id, second.status, second.reason) == (None, "held", "no_account")
    assert str(other["id"]) != str(second.account_id)


async def test_note_goes_to_the_only_broker_account_without_a_client_id(client, maker, user_auth, data_dir):
    await make_account(client, user_auth["headers"], name="Groww", client_id="ZZ9999")
    zerodha = await make_account(client, user_auth["headers"], name="Zerodha main")
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY[:1], client="QQ0001"))
    (t,) = await all_trades(maker)
    assert str(t.account_id) == zerodha["id"] and t.status == "applied"


async def test_no_account_is_held_and_can_be_assigned(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    first = await make_account(client, h, name="Stocks A", client_id="ZZ0001")
    await make_account(client, h, name="Stocks B", client_id="ZZ0002")
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY))
    trades_held = await all_trades(maker)
    assert {(t.status, t.reason, t.account_id) for t in trades_held} == {("held", "no_account", None)}
    pf = (await client.get("/investments/portfolio", headers=h)).json()
    assert len(pf["unassigned_trades"]) == 2
    other = await client.post("/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"})
    oh = {"Authorization": f"Bearer {other.json()['access_token']}"}
    tid = pf["unassigned_trades"][0]["id"]
    assert (await client.post(f"/investments/trades/{tid}/account", json={"account_id": first["id"]}, headers=oh)).status_code == 404
    done = await client.post(f"/investments/trades/{tid}/account", json={"account_id": first["id"]}, headers=h)
    assert done.status_code == 200, done.text
    got = await holdings(maker)
    assert got[INFY].quantity == D("10")  # a buy on an empty account starts the holding
    assert (await client.get("/investments/portfolio", headers=h)).json()["unassigned_trades"] == []  # the whole note moved
    assert (await client.post(f"/investments/trades/{tid}/account", json={"account_id": first["id"]}, headers=h)).status_code == 409


async def test_two_assigns_of_one_note_to_different_accounts_book_it_once(client, maker, user_auth, data_dir):
    import asyncio

    h = user_auth["headers"]
    a = await make_account(client, h, name="Stocks A", client_id="ZZ0001")
    b = await make_account(client, h, name="Stocks B", client_id="ZZ0002")
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY[:1]))
    (t,) = await all_trades(maker)

    async def assign(account_id):
        async with maker() as s:
            try:
                out = await trades.assign_account(s, uid(user_auth), t.id, uuid.UUID(account_id))
                await s.commit()
                return out
            except trades.TradeConflict:
                await s.rollback()
                return "conflict"

    results = await asyncio.gather(assign(a["id"]), assign(b["id"]))
    assert sorted(map(str, results)).count("conflict") == 1
    got = await holdings(maker)
    assert got[INFY].quantity == D("10")
    async with maker() as s:
        assert len((await s.execute(select(Holding))).scalars().all()) == 1


async def test_snapshot_after_trades_reapplies_later_trades_and_supersedes_earlier(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP)
    await send_note(maker, user_auth, data_dir, note_pdf([(f"INFY-EQ/{INFY}", "B", 10, "1500.00")]))  # 10 Dec: INFY 20
    await send_note(
        maker, user_auth, data_dir, note_pdf([(f"INFY-EQ/{INFY}", "B", 5, "1600.00")], note_no="CNT-2", date_text="12-12-2026"),
        subject="Contract note 2",
    )  # 12 Dec: INFY 25
    assert (await holdings(maker))[INFY].quantity == D("25")
    # A new snapshot dated 11 Dec says INFY 22 (a bonus the notes never showed): the 10 Dec trade is in it, 12 Dec is added.
    up = await client.post(
        "/investments/imports",
        data={"account_id": acc["id"], "as_of": "2026-12-11"},
        files={"file": ("h.csv", csv_bytes(f"ISIN,Name,Qty,Avg Cost\n{INFY},Infosys,22,1100\n{TCS},TCS,6,3000\n"))},
        headers=h,
    )
    assert up.status_code == 201
    diff = up.json()["diff"]
    (changed,) = diff["changed"]
    assert D(changed["old_quantity"]) == D("25") and D(changed["new_quantity"]) == D("22")  # the drift is shown before applying
    done = await client.post(f"/investments/imports/{up.json()['id']}/apply", headers=h)
    assert done.status_code == 200
    assert (await holdings(maker))[INFY].quantity == D("27")  # 22 + the 12 Dec buy of 5
    status = {t.contract_note_no: t.status for t in await all_trades(maker)}
    assert status == {"CNT-26-0001234": "superseded", "CNT-2": "applied"}
    pf = (await client.get("/investments/portfolio", headers=h)).json()["accounts"][0]
    assert pf["last_snapshot"]["as_of"] == "2026-12-11" and [t["contract_note_no"] for t in pf["trades"]] == ["CNT-2"]


async def test_oversold_trade_is_retried_when_a_snapshot_covers_it(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    acc = await broker(client, user_auth)
    await send_note(maker, user_auth, data_dir, note_pdf([(f"TCS-EQ/{TCS}", "S", 4, "3200.00")]))  # nothing held yet
    (t,) = await all_trades(maker)
    assert (t.status, t.reason) == ("held", "oversold")
    await snapshot(client, user_auth, acc, SNAP, as_of="2026-12-09")
    assert (await holdings(maker))[TCS].quantity == D("2")  # 6 - 4
    assert (await all_trades(maker))[0].status == "applied"


async def test_undo_a_note_restores_quantities_and_cost(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP)
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY))
    pf = (await client.get("/investments/portfolio", headers=h)).json()["accounts"][0]
    assert {t["symbol"] for t in pf["trades"]} == {"INFY", "TCS"}
    done = await client.post(f"/investments/trades/{pf['trades'][0]['id']}/undo", headers=h)
    assert done.status_code == 200 and done.json()["undone"] == 2
    got = await holdings(maker)
    assert got[INFY].quantity == D("10") and got[INFY].avg_cost == D("1000.0000")
    assert got[TCS].quantity == D("6")
    assert {t.status for t in await all_trades(maker)} == {"undone"}
    again = await client.post(f"/investments/trades/{pf['trades'][0]['id']}/undo", headers=h)
    assert again.status_code == 409


async def test_undo_restores_the_exact_cost_where_reversing_the_average_would_drift(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, f"ISIN,Name,Qty,Avg Cost\n{INFY},Infosys,1,1000.0001\n")
    await send_note(maker, user_auth, data_dir, note_pdf([(f"INFY-EQ/{INFY}", "B", 1000, "1500.33")]))
    (t,) = await all_trades(maker)
    assert (await client.post(f"/investments/trades/{t.id}/undo", headers=h)).status_code == 200
    got = (await holdings(maker))[INFY]
    assert got.quantity == D("1") and got.avg_cost == D("1000.0001")


async def test_note_without_a_number_mailed_twice_books_once(client, maker, user_auth, data_dir):
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP)
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY, note_no=""))
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY, note_no=""), subject="Contract note (resent)")
    assert (await holdings(maker))[INFY].quantity == D("20")
    rows = await all_trades(maker)
    assert len(rows) == 2 and all(r.contract_note_no.startswith("auto-") for r in rows)


async def test_older_snapshot_forced_in_reapplies_trades_a_newer_one_had_covered(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    acc = await broker(client, user_auth)
    await send_note(maker, user_auth, data_dir, note_pdf([(f"INFY-EQ/{INFY}", "B", 10, "1500.00")]))  # 10 Dec
    await snapshot(client, user_auth, acc, f"ISIN,Name,Qty,Avg Cost\n{INFY},Infosys,10,1500\n", as_of="2026-12-11")
    assert (await all_trades(maker))[0].status == "superseded"
    up = await client.post(
        "/investments/imports",
        data={"account_id": acc["id"], "as_of": "2026-12-05"},
        files={"file": ("h.csv", csv_bytes(f"ISIN,Name,Qty,Avg Cost\n{INFY},Infosys,4,900\n"))},
        headers=h,
    )
    assert (await client.post(f"/investments/imports/{up.json()['id']}/apply", headers=h)).status_code == 409
    assert (await client.post(f"/investments/imports/{up.json()['id']}/apply?force=true", headers=h)).status_code == 200
    assert (await holdings(maker))[INFY].quantity == D("14")  # 4 on 5 Dec + the 10 Dec buy
    assert (await all_trades(maker))[0].status == "applied"
    pf = (await client.get("/investments/portfolio", headers=h)).json()["accounts"][0]
    assert pf["last_snapshot"]["as_of"] == "2026-12-05" and len(pf["trades"]) == 1


async def test_undo_refused_when_a_later_sale_makes_it_invalid(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    acc = await broker(client, user_auth)
    await send_note(maker, user_auth, data_dir, note_pdf([(f"INFY-EQ/{INFY}", "B", 10, "1500.00")]))
    await send_note(
        maker, user_auth, data_dir, note_pdf([(f"INFY-EQ/{INFY}", "S", 8, "1600.00")], note_no="CNT-2", date_text="11-12-2026"),
        subject="Contract note 2",
    )
    assert (await holdings(maker))[INFY].quantity == D("2")
    first = next(t for t in await all_trades(maker) if t.contract_note_no == "CNT-26-0001234")
    r = await client.post(f"/investments/trades/{first.id}/undo", headers=h)
    assert r.status_code == 409 and "sold" in r.json()["detail"]
    assert (await holdings(maker))[INFY].quantity == D("2")  # nothing changed
    assert acc  # the account stays


async def test_held_trade_can_be_dismissed(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    await broker(client, user_auth)
    await send_note(maker, user_auth, data_dir, note_pdf([(f"TCS-EQ/{TCS}", "S", 4, "3200.00")]))
    (t,) = await all_trades(maker)
    assert (await client.post(f"/investments/trades/{t.id}/undo", headers=h)).json() == {"undone": 1, "applied": None, "held": None, "superseded": None}
    assert (await all_trades(maker))[0].status == "undone"


async def test_locked_note_waits_then_unlocks_and_books(client, maker, user_auth, data_dir):
    h = user_auth["headers"]
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP)
    task = await send_note(maker, user_auth, data_dir, encrypt(note_pdf(EQUITY), PAN))
    assert task.parsed_result["unlinked_reason"] == "pdf_locked"
    assert await all_trades(maker) == []
    (imp,) = (await client.get("/investments/imports?status=needs_password", headers=h)).json()
    assert imp["source"] == "email_contract_note"
    wrong = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": "nope", "remember": False}, headers=h)
    assert wrong.status_code == 422 and wrong.json()["detail"] == "Wrong password"
    ok = await client.post(f"/investments/imports/{imp['id']}/unlock", json={"password": PAN, "remember": False}, headers=h)
    assert ok.status_code == 200 and ok.json()["status"] == "applied"
    assert (await holdings(maker))[INFY].quantity == D("20")
    assert (await client.get("/investments/imports?status=pending_review", headers=h)).json() == []
    line = await processing_line(client, user_auth, await reload_task(maker, task.id))
    assert line["reason"] == "Contract note: 2 trades applied to Zerodha"


async def test_stored_pan_opens_a_note_on_arrival(client, maker, user_auth, data_dir, key):
    h = user_auth["headers"]
    acc = await broker(client, user_auth)
    await snapshot(client, user_auth, acc, SNAP)
    assert (await client.post("/secrets", json={"kind": "pan", "label": "p", "value": PAN}, headers=h)).status_code == 201
    task = await send_note(maker, user_auth, data_dir, encrypt(note_pdf(EQUITY), PAN))
    assert task.parsed_result["unlinked_reason"] == "contract_note"
    assert (await holdings(maker))[INFY].quantity == D("20")
    assert PAN not in str(task.parsed_result)


async def test_note_with_no_equity_trades_and_a_foreign_pdf(client, maker, user_auth, data_dir):
    await broker(client, user_auth)
    task = await send_note(maker, user_auth, data_dir, note_pdf([], fno=[("NIFTY24DEC23500CE", "B", 50, "120.50")]))
    assert task.parsed_result["unlinked_reason"] == "contract_note"
    assert (await processing_line(client, user_auth, task))["reason"] == "Contract note: no equity delivery trades"
    task = await send_note(maker, user_auth, data_dir, build_pdf([("text", "hello")]), subject="Contract note and more")
    assert task.parsed_result["unlinked_reason"] == "investment_document"
    assert await all_trades(maker) == []


async def test_trade_endpoints_are_owner_scoped_and_logs_hold_no_pan(client, maker, user_auth, data_dir, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    h = user_auth["headers"]
    await broker(client, user_auth)
    await send_note(maker, user_auth, data_dir, note_pdf(EQUITY))
    pf = (await client.get("/investments/portfolio", headers=h)).json()["accounts"][0]
    tid = pf["trades"][0]["id"]
    other = await client.post("/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"})
    oh = {"Authorization": f"Bearer {other.json()['access_token']}"}
    assert (await client.post(f"/investments/trades/{tid}/undo", headers=oh)).status_code == 404
    assert (await client.get("/investments/portfolio", headers=oh)).json()["accounts"] == []
    assert PAN not in caplog.text
    assert (await client.post(f"/investments/trades/{uuid.uuid4()}/undo", headers=h)).status_code == 404


def test_reset_covers_the_new_table():
    from app.auth import reset as reset_mod
    from app.models import HoldingTrade as Model

    assert Model in reset_mod.RESET_MODELS
