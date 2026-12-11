"""Phase 22.9 - cash (ATM -> Cash, the monthly "Cash spent, not itemised" line) and the Review re-check."""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.accounts import cash, cash_job
from app.ai import atm_history, duplicates as dup, processing
from app.ai import transfers
from app.models import Account, AITask, Category, Transaction, TransactionComponent, TrustedSender
from app.timeutil import IST
from app.trusted import service as trusted
from tests.test_phase_16_2 import make_account
from tests.test_phase_17_4 import add_card, make_unmatched, reload_task
from tests.test_phase_19_1 import H, _secrets_key, acct, acct_b, all_txs, book, by_type, card, ist, maker, suggestions, uid  # noqa: F401
from tests.test_phase_17_4 import all_txns  # noqa: F401

D = Decimal
ATM = "ATM withdrawal of Rs 5000"


def month_ago(back: int, day: int = 10, hour: int = 12) -> datetime:
    """A moment in the IST month ``back`` months before this one (0 = this month)."""
    now = datetime.now(IST)
    index = now.year * 12 + now.month - 1 - back
    return datetime(index // 12, index % 12 + 1, day, hour, tzinfo=IST).astimezone(timezone.utc)


@pytest_asyncio.fixture
async def wallet(client, user_auth):
    return await make_account(client, H(user_auth), type="cash", name="Wallet", bank_name=None)


async def atm(maker, user_auth, account, amount="5000.00", when=None, **kw):
    return await book(maker, user_auth, account, "debit", amount, when or month_ago(1, 5), "ATM Withdrawal", text=ATM, **kw)


async def lines(maker):
    return [t for t in await all_txs(maker) if cash.is_rollup(t)]


async def cat_id(client, user_auth, path="expenses/miscellaneous/other"):
    cats = (await client.get("/categories", headers=H(user_auth))).json()
    return next(c for c in cats if c["path"] == path)["id"]


async def spend(client, user_auth, account, amount, when, desc="Chai"):
    category = await cat_id(client, user_auth)
    resp = await client.post(
        "/transactions",
        json={
            "date": when.isoformat(), "description": desc, "total_amount": amount, "currency": "INR", "type": "expense",
            "source_account_id": account["id"], "components": [{"category_id": category, "amount": amount}],
        },
        headers=H(user_auth),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def balance(client, user_auth, account) -> Decimal:
    return D((await client.get(f"/accounts/{account['id']}", headers=H(user_auth))).json()["balance"])


# ------------------------------------------------------------------ ATM -> Cash


async def test_atm_debit_with_one_cash_account_becomes_a_transfer_to_it(client, maker, user_auth, acct, wallet):
    tx_id, settled = await atm(maker, user_auth, acct, when=month_ago(0, 1))
    assert settled.record["rule"] == "atm_cash"
    (tx,) = [t for t in await all_txs(maker) if t.id == tx_id]
    assert tx.type == "transfer" and str(tx.source_account_id) == acct["id"] and str(tx.destination_account_id) == wallet["id"]
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(TransactionComponent).where(TransactionComponent.transaction_id == tx_id))).scalar_one() == 0
    assert await balance(client, user_auth, wallet) == D("5000.00")
    assert await balance(client, user_auth, acct) == D("95000.00")
    assert (await client.get(f"/review/transfers/{tx_id}", headers=H(user_auth))).json()["rule"] == "atm_cash"


async def test_atm_debit_with_no_cash_account_creates_one_named_cash(client, maker, user_auth, acct):
    first, _ = await atm(maker, user_auth, acct, when=month_ago(0, 1))
    accounts = (await client.get("/accounts", headers=H(user_auth))).json()
    (made,) = [a for a in accounts if a["type"] == "cash"]
    assert made["name"] == "Cash" and made["currency"] == "INR"
    second, _ = await atm(maker, user_auth, acct, "2000.00", month_ago(0, 2))
    assert len([a for a in (await client.get("/accounts", headers=H(user_auth))).json() if a["type"] == "cash"]) == 1
    assert {t.type for t in await all_txs(maker) if t.id in (first, second)} == {"transfer"}


async def test_atm_debit_with_two_cash_accounts_asks_which(client, maker, user_auth, acct, wallet):
    jar = await make_account(client, H(user_auth), type="cash", name="Jar", bank_name=None)
    tx_id, settled = await atm(maker, user_auth, acct, when=month_ago(0, 1))
    assert settled.record is None and settled.suggested.rule == "atm_cash"
    (item,) = [i for i in (await client.get("/review/pending", headers=H(user_auth))).json() if i["kind"] == "possible_transfer"]
    assert item["transfer"]["rule"] == "atm_cash" and {c["name"] for c in item["transfer"]["cards"]} == {"Wallet", "Jar"}
    assert (await client.post(f"/review/transfers/{tx_id}/pair", headers=H(user_auth))).status_code == 409  # several: pick one
    not_cash = await client.post(f"/review/transfers/{tx_id}/to-card", json={"card_account_id": acct["id"]}, headers=H(user_auth))
    assert not_cash.status_code == 409
    resp = await client.post(f"/review/transfers/{tx_id}/to-card", json={"card_account_id": jar["id"]}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert await balance(client, user_auth, jar) == D("5000.00") and await balance(client, user_auth, wallet) == D("0.00")


async def test_a_pending_or_hand_entered_debit_is_suggested_not_converted(client, maker, user_auth, acct, wallet):
    pending, settled = await atm(maker, user_auth, acct, when=month_ago(0, 1), status="pending_review")
    assert settled.record is None and settled.suggested.rule == "atm_cash"
    manual, settled2 = await atm(maker, user_auth, acct, "700.00", month_ago(0, 2), allow_auto=False)
    assert settled2.record is None and settled2.suggested is not None
    assert {t.type for t in await all_txs(maker)} == {"expense"}
    # a single Cash account: the user's "yes" moves it, with no picking
    resp = await client.post(f"/review/transfers/{manual}/pair", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert await balance(client, user_auth, wallet) == D("700.00")


async def test_a_pending_debit_with_no_cash_account_creates_it_when_the_user_says_yes(client, maker, user_auth, acct):
    tx_id, settled = await atm(maker, user_auth, acct, when=month_ago(0, 1), allow_auto=False)
    assert settled.suggested is not None
    assert [a for a in (await client.get("/accounts", headers=H(user_auth))).json() if a["type"] == "cash"] == []
    assert (await client.post(f"/review/transfers/{tx_id}/pair", headers=H(user_auth))).status_code == 200
    assert [a["name"] for a in (await client.get("/accounts", headers=H(user_auth))).json() if a["type"] == "cash"] == ["Cash"]


async def test_not_a_transfer_is_remembered(client, maker, user_auth, acct, wallet):
    tx_id, _ = await atm(maker, user_auth, acct, when=month_ago(0, 1), allow_auto=False)
    assert (await client.post(f"/review/transfers/{tx_id}/not-a-transfer", headers=H(user_auth))).status_code == 200
    (tx,) = await all_txs(maker)
    assert tx.type == "expense" and tx.pair_snapshot == {"declined": True}
    async with maker() as s:
        await dup.lock_user(s, uid(user_auth))
        assert await transfers.settle(s, tx_id) is None  # never suggested again


async def test_a_statement_row_converts_and_stays_pending_until_approved(client, maker, user_auth, acct, wallet):
    tx_id, settled = await atm(maker, user_auth, acct, when=month_ago(0, 1), status="pending_review", source="statement")
    assert settled.record["rule"] == "atm_cash"
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and tx.status == "pending_review"
    assert await balance(client, user_auth, wallet) == D("0.00")  # pending money is not in the balance
    assert (await client.post(f"/review/transactions/{tx_id}/approve", headers=H(user_auth))).status_code == 200
    assert await balance(client, user_auth, wallet) == D("5000.00")


async def test_undo_puts_the_expense_back_and_the_cash_back(client, maker, user_auth, acct, wallet):
    tx_id, _ = await atm(maker, user_auth, acct)  # last month: its Cash line exists
    assert len(await lines(maker)) == 1
    resp = await client.post(f"/review/transfers/{tx_id}/undo", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    (tx,) = [t for t in await all_txs(maker) if not cash.is_rollup(t)]
    assert tx.type == "expense" and str(tx.source_account_id) == acct["id"] and tx.pair_snapshot == {"declined": True}
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(TransactionComponent).where(TransactionComponent.transaction_id == tx_id))).scalar_one() == 1
    assert await balance(client, user_auth, wallet) == D("0.00")
    assert await lines(maker) == []  # nothing was received any more


async def test_other_currency_and_other_account_types_are_left_alone(client, maker, user_auth, acct, wallet):
    usd = await make_account(client, H(user_auth), name="USD Account", currency="USD", last_four_digits="9911")
    _, settled = await book(maker, user_auth, usd, "debit", "50.00", month_ago(0, 1), "ATM Withdrawal", text=ATM, currency="USD")
    assert settled is None  # the only Cash account is rupees
    _, credit = await book(maker, user_auth, acct, "credit", "100.00", month_ago(0, 2), "ATM refund")
    assert credit is None or credit.record is None


async def test_a_credit_card_cash_advance_moves_to_cash_too(client, maker, user_auth, card, wallet):
    tx_id, settled = await atm(maker, user_auth, card, "3000.00", month_ago(0, 1))
    assert settled.record["rule"] == "atm_cash"


# ------------------------------------------------------------------ past withdrawals


async def test_a_fee_for_a_cash_withdrawal_stays_an_expense(client, maker, user_auth, acct, wallet):
    # Review fix: a charge, tax or interest on a withdrawal is spend; it never reaches the Cash account.
    fees = []
    for i, desc in enumerate(("ATM WDL CHGS INCL GST", "GST on ATM withdrawal fee", "Interest on cash withdrawal")):
        tx_id, settled = await book(maker, user_auth, acct, "debit", "23.60", month_ago(0, 1 + i), desc, text=desc)
        assert settled is None
        fees.append(tx_id)
    kinds = {t.id: t.type for t in await all_txs(maker)}
    assert all(kinds[f] == "expense" for f in fees)
    assert (await client.get(f"/accounts/{wallet['id']}/cash/atm-history", headers=H(user_auth))).json() == {"count": 0}
    assert await balance(client, user_auth, wallet) == D("0")


async def test_moving_past_withdrawals_is_previewed_and_idempotent(client, maker, user_auth, acct, wallet):
    # Booked before Cash existed for them: plain expenses with no settle.
    a, _ = await atm(maker, user_auth, acct, "1000.00", month_ago(2, 3), settle=False)
    b, _ = await atm(maker, user_auth, acct, "2000.00", month_ago(2, 4), settle=False)
    other, _ = await book(maker, user_auth, acct, "debit", "99.00", month_ago(2, 5), "Cashify", settle=False)
    declined, _ = await atm(maker, user_auth, acct, "300.00", month_ago(2, 6), settle=False)
    async with maker() as s:
        (await s.execute(select(Transaction).where(Transaction.id == declined))).scalar_one().pair_snapshot = {"declined": True}
        await s.commit()
    url = f"/accounts/{wallet['id']}/cash/atm-history"
    assert (await client.get(url, headers=H(user_auth))).json() == {"count": 2}
    done = await client.post(url, headers=H(user_auth))
    assert done.status_code == 200 and done.json() == {"moved": 2, "left": 0}
    again = await client.post(url, headers=H(user_auth))
    assert again.json() == {"moved": 0, "left": 0}
    assert (await client.get(url, headers=H(user_auth))).json() == {"count": 0}
    kinds = {t.id: t.type for t in await all_txs(maker)}
    assert kinds[a] == kinds[b] == "transfer" and kinds[other] == kinds[declined] == "expense"
    assert await balance(client, user_auth, wallet) == D("3000.00") - sum(t.total_amount for t in await lines(maker))


async def test_moving_past_withdrawals_is_for_your_own_cash_account_only(client, maker, user_auth, acct, wallet):
    other = await client.post("/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"})
    headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
    assert (await client.get(f"/accounts/{wallet['id']}/cash/atm-history", headers=headers)).status_code == 404
    assert (await client.post(f"/accounts/{wallet['id']}/cash/atm-history", headers=headers)).status_code == 404
    assert (await client.get(f"/accounts/{acct['id']}/cash/atm-history", headers=H(user_auth))).status_code == 404  # not a Cash account


# ------------------------------------------------------------------ the monthly line


async def test_the_monthly_line_is_the_cash_not_itemised(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct)  # 5000 in, last month
    await spend(client, user_auth, wallet, "1200.00", month_ago(1, 10))
    (line,) = await lines(maker)
    assert line.total_amount == D("3800.00") and str(line.source_account_id) == wallet["id"] and line.type == "expense"
    assert line.description == "Cash spent, not itemised" and line.status == "confirmed"
    assert line.date.astimezone(IST).date().month == month_ago(1).astimezone(IST).month
    assert (line.date.astimezone(IST) + timedelta(days=1)).day == 1  # the month's last day
    async with maker() as s:
        path = (await s.execute(select(Category.path).join(TransactionComponent, TransactionComponent.category_id == Category.id).where(TransactionComponent.transaction_id == line.id))).scalar_one()
    assert path == "expenses/miscellaneous/cash-not-itemised"
    assert await balance(client, user_auth, wallet) == D("0.00")


async def test_a_later_entry_edit_or_delete_recomputes_the_line_without_duplicating(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct)
    chai = await spend(client, user_auth, wallet, "1000.00", month_ago(1, 10))
    assert [l.total_amount for l in await lines(maker)] == [D("4000.00")]
    await spend(client, user_auth, wallet, "500.00", month_ago(1, 12), "Auto")
    assert [l.total_amount for l in await lines(maker)] == [D("3500.00")]
    resp = await client.put(f"/transactions/{chai['id']}", json={"total_amount": "1500.00", "components": [{"category_id": await cat_id(client, user_auth), "amount": "1500.00"}]}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert [l.total_amount for l in await lines(maker)] == [D("3000.00")]
    assert (await client.delete(f"/transactions/{chai['id']}", headers=H(user_auth))).status_code == 204
    assert [l.total_amount for l in await lines(maker)] == [D("4500.00")]
    async with maker() as s:  # running it again (the daily job, any trigger) changes nothing
        await cash.recompute_user(s, uid(user_auth))
        await cash.recompute_user(s, uid(user_auth))
        await s.commit()
    assert [l.total_amount for l in await lines(maker)] == [D("4500.00")]


async def test_the_line_is_removed_when_everything_was_itemised(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct)
    spent = await spend(client, user_auth, wallet, "5000.00", month_ago(1, 10))
    assert await lines(maker) == []
    assert (await client.delete(f"/transactions/{spent['id']}", headers=H(user_auth))).status_code == 204
    assert [l.total_amount for l in await lines(maker)] == [D("5000.00")]
    await spend(client, user_auth, wallet, "5000.00", month_ago(1, 11))
    assert await lines(maker) == []


async def test_overspending_cash_never_makes_a_negative_line(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct, "1000.00")
    await spend(client, user_auth, wallet, "1500.00", month_ago(1, 10))
    assert await lines(maker) == []
    assert await balance(client, user_auth, wallet) == D("-500.00")


async def test_cash_kept_on_hand_is_left_out_and_changing_it_recomputes(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct)
    resp = await client.put(f"/accounts/{wallet['id']}", json={"cash_kept": "1000.00"}, headers=H(user_auth))
    assert resp.status_code == 200 and resp.json()["cash_kept"] == "1000.00"
    assert [l.total_amount for l in await lines(maker)] == [D("4000.00")]
    await client.put(f"/accounts/{wallet['id']}", json={"cash_kept": "9999.00"}, headers=H(user_auth))
    assert await lines(maker) == []  # more kept than there is: nothing to book, never negative
    await client.put(f"/accounts/{wallet['id']}", json={"cash_kept": "0"}, headers=H(user_auth))
    assert [l.total_amount for l in await lines(maker)] == [D("5000.00")]
    assert (await client.put(f"/accounts/{wallet['id']}", json={"cash_kept": "-1"}, headers=H(user_auth))).status_code == 422


async def test_each_month_continues_from_the_one_before(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct, "1000.00", month_ago(2, 5))
    await atm(maker, user_auth, acct, "500.00", month_ago(1, 5))
    amounts = {cash._month_key(l.date): l.total_amount for l in await lines(maker)}
    assert amounts == {cash._month_key(month_ago(2)): D("1000.00"), cash._month_key(month_ago(1)): D("500.00")}


async def test_a_month_without_cash_received_has_no_line_and_the_open_month_none(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct, "800.00", month_ago(0, 1))  # this month: not closed yet
    assert await lines(maker) == []
    await atm(maker, user_auth, acct, "700.00", month_ago(3, 5))
    assert [cash._month_key(l.date) for l in await lines(maker)] == [cash._month_key(month_ago(3))]


async def test_the_line_cannot_be_changed_by_hand_and_explains_itself(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct)
    (line,) = await lines(maker)
    detail = (await client.get(f"/transactions/{line.id}", headers=H(user_auth))).json()
    assert detail["system_note"] == "paisa keeps this up to date from your cash entries"
    assert (await client.put(f"/transactions/{line.id}", json={"description": "x"}, headers=H(user_auth))).status_code == 409
    assert (await client.delete(f"/transactions/{line.id}", headers=H(user_auth))).status_code == 409
    assert (await client.get(f"/transactions/{line.id}", headers=H(user_auth))).json()["total_amount"] == "5000.00"


async def test_the_line_cannot_be_split(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct)
    (line,) = await lines(maker)
    resp = await client.post(
        f"/transactions/{line.id}/splits",
        json={"person_name": "Asha", "amount": "100.00", "type": "owed_to_me"},
        headers=H(user_auth),
    )
    assert resp.status_code == 422, resp.text


async def test_a_cash_account_changed_to_another_type_loses_its_lines(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct)
    assert len(await lines(maker)) == 1
    resp = await client.put(f"/accounts/{wallet['id']}", json={"type": "wallet"}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert await lines(maker) == []


async def test_reports_budgets_and_the_dashboard_count_the_line_as_spend(client, maker, user_auth, acct, wallet):
    await atm(maker, user_auth, acct)
    start = month_ago(1, 1).astimezone(IST).date()
    end = month_ago(0, 1).astimezone(IST).date() - timedelta(days=1)
    spending = (await client.get(f"/dashboard/spending-by-category?from={start}&to={end}&depth=3", headers=H(user_auth))).json()
    found = [c for c in str(spending).split("{") if "Cash (not itemised)" in c]
    assert found and "5000" in found[0]
    cats = (await client.get("/categories", headers=H(user_auth))).json()
    category = next(c for c in cats if c["path"] == "expenses/miscellaneous/cash-not-itemised")
    resp = await client.post(
        "/budgets",
        json={
            "name": "Cash", "amount": "9000.00", "period_type": "monthly", "category_ids": [category["id"]],
            "start_date": month_ago(1, 1).astimezone(IST).date().isoformat(),
        },
        headers=H(user_auth),
    )
    assert resp.status_code == 201, resp.text
    from app.budgets import service as budgets  # noqa: PLC0415

    async with maker() as s:  # the budget's window as it was while that month was current
        (progress,) = await budgets.list_budgets(s, uid(user_auth), today=month_ago(1, 15).astimezone(IST).date())
    assert D(str(progress["spent"])) == D("5000.00")


async def test_the_daily_job_closes_a_month_nobody_touched(maker, client, user_auth, acct, wallet):
    # Cash arrives directly in the database (no trigger fires), then the day's job runs.
    async with maker() as s:
        s.add(Transaction(
            user_id=uid(user_auth), date=month_ago(1, 8), description="Salary in cash", total_amount=D("2500.00"), currency="INR",
            type="income", destination_account_id=uuid.UUID(wallet["id"]), status="confirmed", ai_source="manual", time_precision="day",
        ))
        await s.commit()
    assert await lines(maker) == []
    assert await cash_job.run_if_due(maker) is True
    assert [l.total_amount for l in await lines(maker)] == [D("2500.00")]
    assert await cash_job.run_if_due(maker) is False  # once per IST day
    assert len(await lines(maker)) == 1


async def test_another_users_cash_is_never_touched(client, maker, user_auth, acct, wallet):
    other = await client.post("/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"})
    headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
    mine = await make_account(client, headers, type="cash", name="Theirs", bank_name=None)
    await atm(maker, user_auth, acct)
    async with maker() as s:
        assert await cash.recompute_all_users(maker) >= 0
        owners = {t.user_id for t in (await s.execute(select(Transaction))).scalars() if cash.is_rollup(t)}
    assert owners == {uid(user_auth)}
    assert D((await client.get(f"/accounts/{mine['id']}", headers=headers)).json()["balance"]) == D("0.00")


# ------------------------------------------------------------------ the Review re-check


async def test_a_mail_item_without_stored_text_matches_once_a_number_is_added(client, maker, user_auth):
    tid = await make_unmatched(maker, user_auth, type_="email", raw=None)
    assert (await client.post("/review/recheck", headers=H(user_auth))).json() == {"matched": 0}  # no account yet
    task = await reload_task(maker, tid)
    assert task.linked_transaction_id is None and task.parsed_result["unlinked_reason"] == "no_account_match"
    await add_card(client, user_auth)  # the account number triggers it, without the button
    task = await reload_task(maker, tid)
    assert task.linked_transaction_id is not None and "unlinked_reason" not in task.parsed_result
    (tx,) = await all_txns(maker)
    assert tx.total_amount == D("100.00") and tx.description == "Corner Shop" and tx.status == "confirmed" and tx.ai_source == "email"
    assert tx.ai_task_id == tid and tx.source_account_id is not None


async def test_the_button_counts_what_matched(client, maker, user_auth):
    ids = [await make_unmatched(maker, user_auth, raw=None) for _ in range(3)]
    async with maker() as s:  # an account that appeared without an account save
        s.add(Account(user_id=uid(user_auth), name="Card", type="credit_card", currency="INR", last_four_digits="3005"))
        await s.commit()
    resp = await client.post("/review/recheck", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json() == {"matched": 3}
    assert (await client.post("/review/recheck", headers=H(user_auth))).json() == {"matched": 0}  # idempotent
    assert len(await all_txns(maker)) == 3
    for tid in ids:
        assert (await reload_task(maker, tid)).linked_transaction_id is not None


async def test_the_recheck_follows_the_confidence_rules(client, maker, user_auth):
    sure = await make_unmatched(maker, user_auth, "3005")
    unsure = await make_unmatched(maker, user_auth, "3005")
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == unsure))).scalar_one()
        task.parsed_result = {**task.parsed_result, "confidence": 0.9, "merchant": "Other Shop", "amount": "120.00", "date": "2026-11-20"}
        await s.commit()
    await add_card(client, user_auth)
    by_desc = {t.description: t for t in await all_txns(maker)}
    assert by_desc["Corner Shop"].status == "confirmed" and by_desc["Other Shop"].status == "pending_review"


async def test_a_trusted_sender_confirms_a_complete_model_read(client, maker, user_auth):
    async with maker() as s:
        s.add(TrustedSender(user_id=uid(user_auth), kind="sms", sender_hash="a" * 64, label="HDFCBK", trusted=True, clean_approvals=5))
        await s.commit()
    tid = await make_unmatched(maker, user_auth, "3005")
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        task.parsed_result = {
            **task.parsed_result, "source": "llm", "confidence": 0.95, "sender": {"kind": "sms", "hash": "a" * 64, "label": "HDFCBK"},
        }
        await s.commit()
    await add_card(client, user_auth)
    (tx,) = await all_txns(maker)
    task = await reload_task(maker, tid)
    assert tx.status == "confirmed" and task.parsed_result["trusted_sender"] is True


async def test_an_ambiguous_item_stays_and_an_approved_or_other_users_item_is_untouched(client, maker, user_auth):
    ambiguous = await make_unmatched(maker, user_auth, "4004", reason="ambiguous_account_match")
    async with maker() as s:  # two accounts share the digits (kept apart by the account rules, so made directly)
        for name in ("One", "Two"):
            s.add(Account(user_id=uid(user_auth), name=name, type="credit_card", currency="INR", last_four_digits="4004"))
        await s.commit()
    async with maker() as s:
        assert await processing.recheck_review(s, uid(user_auth)) == 0
    assert (await reload_task(maker, ambiguous)).parsed_result["unlinked_reason"] == "ambiguous_account_match"
    async with maker() as s:  # one of them goes: the item resolves
        (await s.execute(select(Account).where(Account.name == "Two"))).scalar_one().is_active = False
        await s.commit()
    async with maker() as s:
        assert await processing.recheck_review(s, uid(user_auth)) == 1
    # an item already approved (linked) and another user's item are never looked at
    done = await make_unmatched(maker, user_auth, "4004")
    async with maker() as s:
        tx = (await s.execute(select(Transaction))).scalars().first()
        task = (await s.execute(select(AITask).where(AITask.id == done))).scalar_one()
        task.linked_transaction_id = tx.id
        await s.commit()
    other = await client.post("/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"})
    other_headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
    await make_account(client, other_headers, type="credit_card", name="Theirs", last_four_digits="5005")
    async with maker() as s:
        theirs = AITask(
            user_id=(await s.execute(select(Account.user_id).where(Account.name == "Theirs"))).scalar_one(), type="sms", status="completed",
            parsed_result={"unlinked_reason": "no_account_match", "last_four": "4004", "amount": "5.00", "type": "debit", "date": "2026-12-01", "confidence": 0.98, "source": "regex"},
        )
        s.add(theirs)
        await s.commit()
        theirs_id = theirs.id
    resp = await client.post("/review/recheck", headers=H(user_auth))
    assert resp.json() == {"matched": 0}
    assert (await reload_task(maker, theirs_id)).linked_transaction_id is None
    assert len(await all_txns(maker)) == 1


async def test_the_recheck_runs_the_duplicate_check(client, maker, user_auth, acct):
    existing, _ = await book(maker, user_auth, acct, "debit", "250.00", ist(5), "Swiggy", rrn="123456789012", settle=False)
    tid = await make_unmatched(maker, user_auth, "1234")
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        task.parsed_result = {**task.parsed_result, "amount": "250.00", "merchant": "Swiggy", "rrn": "123456789012", "date": "2025-12-05"}
        await s.commit()
    resp = await client.post("/review/recheck", headers=H(user_auth))
    assert resp.json() == {"matched": 1}
    task = await reload_task(maker, tid)
    assert task.linked_transaction_id == existing and task.parsed_result["duplicate_of"]["transaction_id"] == str(existing)
    assert len(await all_txns(maker)) == 1


async def test_a_rechecked_atm_message_goes_to_cash(client, maker, user_auth, acct, wallet):
    tid = await make_unmatched(maker, user_auth, "1234")
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == tid))).scalar_one()
        task.parsed_result = {**task.parsed_result, "amount": "4000.00", "merchant": "ATM WDL", "date": month_ago(1, 6).astimezone(IST).date().isoformat()}
        await s.commit()
    assert (await client.post("/review/recheck", headers=H(user_auth))).json() == {"matched": 1}
    (tx,) = [t for t in await all_txns(maker) if not cash.is_rollup(t)]
    assert tx.type == "transfer" and str(tx.destination_account_id) == wallet["id"]
    assert (await reload_task(maker, tid)).parsed_result["transfer_pair"]["rule"] == "atm_cash"
    assert [l.total_amount for l in await lines(maker)] == [D("4000.00")]


async def test_a_failing_item_does_not_lose_the_others(client, maker, user_auth, monkeypatch):
    first = await make_unmatched(maker, user_auth, "3005")
    second = await make_unmatched(maker, user_auth, "3005")
    real = processing.service.rematch_task
    calls = {"n": 0}

    async def flaky(session, task):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return await real(session, task)

    monkeypatch.setattr(processing.service, "rematch_task", flaky)
    await add_card(client, user_auth)
    linked = [(await reload_task(maker, i)).linked_transaction_id is not None for i in (first, second)]
    assert sorted(linked) == [False, True]


async def test_no_message_text_is_logged_or_kept_by_the_recheck(client, maker, user_auth, caplog):
    tid = await make_unmatched(maker, user_auth, "3005", raw=None)
    await add_card(client, user_auth)
    assert "Corner Shop" not in caplog.text
    assert (await reload_task(maker, tid)).raw_input is None


async def test_an_atm_sms_through_the_worker_moves_to_cash(client, maker, user_auth, acct, wallet):
    from tests.test_phase_18_1 import drain, sms, task_of  # noqa: PLC0415

    body = "INR 5,000.00 debited from A/c no. XX1234 on 05-12-25 12:30:45 at ATM WDL. Avl Bal INR 10,000.50 - Axis Bank"
    tid = await sms(maker, user_auth, body, received="2025-12-05T07:30:00+00:00", sender="AXISBK")
    await drain(maker)
    task = await task_of(maker, tid)
    assert task.parsed_result["transfer_pair"]["rule"] == "atm_cash"
    tx = next(t for t in await all_txs(maker) if not cash.is_rollup(t))
    assert tx.type == "transfer" and str(tx.destination_account_id) == wallet["id"] and task.linked_transaction_id == tx.id


# ------------------------------------------------------------------ itemised cash: receipts and manual entries


async def test_a_paid_in_cash_receipt_goes_to_the_cash_account(client, maker, user_auth, wallet, monkeypatch, tmp_path):
    from app.ai.ocr.mock_provider import MockOCRProvider  # noqa: PLC0415
    from app.ai.worker_main import run_once  # noqa: PLC0415
    from app.config import settings  # noqa: PLC0415
    from tests.test_receipt_flow import PRINTED_TEXT, llm_for  # noqa: PLC0415

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    cashed = await client.post(
        "/ai/receipt", files={"file": ("b.jpg", b"\xff\xd8\xff\xe0" + b"1" * 20, "image/jpeg")}, data={"paid_in_cash": "true"},
        headers=H(user_auth),
    )
    assert cashed.status_code == 202
    llm, ocr = llm_for(day=month_ago(0, 3).astimezone(IST).date().isoformat()), MockOCRProvider(PRINTED_TEXT)
    for _ in range(6):
        await run_once(maker, "w1", llm, ocr)
    async with maker() as s:
        task = (await s.execute(select(AITask).where(AITask.id == uuid.UUID(cashed.json()["id"])))).scalar_one()
        tx = (await s.execute(select(Transaction).where(Transaction.id == task.linked_transaction_id))).scalar_one()
    assert task.parsed_result["account_id"] == wallet["id"] and task.parsed_result["payment_method"] == "cash"
    assert str(tx.source_account_id) == wallet["id"] and tx.status == "pending_review"


async def test_paid_in_cash_picks_the_one_cash_account_makes_one_or_leaves_several_to_review(client, maker, user_auth):
    async with maker() as s:
        made = await cash.account_for_cash_payment(s, uid(user_auth), "INR")
        await s.commit()
        assert made.name == "Cash" and made.type == "cash"
    async with maker() as s:
        assert (await cash.account_for_cash_payment(s, uid(user_auth), "INR")).id == made.id
        assert await cash.account_for_cash_payment(s, uid(user_auth), "USD") is None
    await make_account(client, H(user_auth), type="cash", name="Jar", bank_name=None)
    async with maker() as s:
        assert await cash.account_for_cash_payment(s, uid(user_auth), "INR") is None


async def test_cash_is_offered_for_a_manual_entry_and_balances_follow(client, maker, user_auth, wallet):
    accounts = (await client.get("/accounts", headers=H(user_auth))).json()
    assert [a["name"] for a in accounts if a["type"] == "cash"] == ["Wallet"]
    await spend(client, user_auth, wallet, "40.00", month_ago(0, 1))
    assert await balance(client, user_auth, wallet) == D("-40.00")
