"""Phase 8.2: income categories (seed, data migration, kind guard, AI routing)."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import select, text

from app.ai.merchant_rules import income_rule_category
from app.ai.worker_main import run_once
from app.ai.llm.mock_provider import MockProvider
from app.categories.kinds import category_kind, required_kind
from app.categories.service import aggregate_net_by_category
from app.models import Category, Transaction, TransactionComponent
from tests.test_ai_worker import HDFC_CREDIT, HDFC_DEBIT, acct, add_task, all_txns, maker, reload_task, uid  # noqa: F401
from tests.test_phase_8_1 import CAT, G1, comp_path
from tests.test_review import H, post

INCOME_PATHS_8_2 = ["income", "income/salary", "income/interest", "income/refunds-and-cashback", "income/other-income"]
INCOME_PATHS = sorted([*INCOME_PATHS_8_2, "income/dividends"])  # the seed since Phase 9.2
FALLBACK = "expenses/miscellaneous/other"
GROC = "expenses/essentials/groceries"
NOW = datetime(2026, 3, 10, tzinfo=timezone.utc)


async def cat_id(client, headers, path):
    cats = (await client.get("/categories", headers=headers)).json()
    return next(c["id"] for c in cats if c["path"] == path)


def txn_body(account, category, type_="expense", amount="100.00", **extra):
    body = {
        "date": NOW.isoformat(),
        "description": "T",
        "total_amount": amount,
        "type": type_,
        "components": [{"category_id": category, "amount": amount}],
    }
    body["source_account_id" if type_ == "expense" else "destination_account_id"] = account["id"]
    body.update(extra)
    return body


# ------------------------------------------------------------------ K1 seed / kind helpers


async def test_seed_has_income_tree(client, user_auth):
    cats = (await client.get("/categories", headers=user_auth["headers"])).json()
    income = {c["path"]: c for c in cats if category_kind(c["path"]) == "income"}
    assert sorted(income) == sorted(INCOME_PATHS)
    assert income["income"]["name"] == "Income" and income["income"]["level"] == 0 and not income["income"]["is_leaf"]
    assert all(c["is_leaf"] and c["level"] == 1 for p, c in income.items() if p != "income")
    assert income["income/refunds-and-cashback"]["name"] == "Refunds & Cashback"


def test_category_kind_and_required_kind():
    assert category_kind("income") == "income" and category_kind("income/salary") == "income"
    assert category_kind("expenses/x") == "expense" and category_kind("incomex") == "expense"
    assert category_kind("income-other/x") == "expense" and category_kind("side-hustle") == "expense"
    assert required_kind("expense") == "expense" and required_kind("income") == "income"
    assert required_kind("transfer") is None


# ------------------------------------------------------------------ K2 data migration

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "income_revision", Path(__file__).parent.parent / "alembic" / "versions" / "a8b2c4d6e8f0_income_categories.py"
)
_revision = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_revision)  # the revision's own (frozen) functions
ensure_income_tree, remove_income_tree = _revision.ensure_income_tree, _revision.remove_income_tree


async def run_sync(engine, fn):
    async with engine.begin() as conn:
        await conn.run_sync(fn)


async def strip_income(engine, user_id):
    async with engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM categories WHERE user_id = :u AND (path = 'income' OR path LIKE 'income/%')"),
            {"u": user_id},
        )


async def insert_tx(maker, user_id, account_id, category_path, type_):
    """Insert directly (bypasses the guard) to model pre-migration data."""
    async with maker() as s:
        cid = (await s.execute(select(Category.id).where(Category.user_id == user_id, Category.path == category_path))).scalar_one()
        tx = Transaction(
            user_id=user_id, date=NOW, description=type_, total_amount=D("100.00"), currency="INR",
            exchange_rate=1, type=type_, status="confirmed",
            source_account_id=account_id if type_ == "expense" else None,
            destination_account_id=account_id if type_ == "income" else None,
        )
        s.add(tx)
        await s.flush()
        s.add(TransactionComponent(transaction_id=tx.id, category_id=cid, amount=D("100.00")))
        await s.commit()
        return tx.id


async def paths_of(maker, user_id):
    async with maker() as s:
        rows = await s.execute(select(Category.path).where(Category.user_id == user_id))
        return sorted(r for r in rows.scalars())


async def comp_paths(maker, user_id):
    async with maker() as s:
        rows = await s.execute(
            select(Transaction.type, Category.path)
            .join(TransactionComponent, TransactionComponent.transaction_id == Transaction.id)
            .join(Category, Category.id == TransactionComponent.category_id)
            .where(Transaction.user_id == user_id)
        )
        return sorted(rows.all())


async def test_migration_creates_tree_idempotently_and_repoints_only_income(test_engine, maker, session, user_auth, acct):
    user = uid(user_auth)
    account = uuid.UUID(acct["id"])
    await strip_income(test_engine, user)
    await insert_tx(maker, user, account, FALLBACK, "income")
    await insert_tx(maker, user, account, FALLBACK, "expense")
    await insert_tx(maker, user, account, GROC, "expense")
    window = (date(2026, 1, 1), date(2026, 12, 31))
    before = await aggregate_net_by_category(session, user, *window)

    await run_sync(test_engine, ensure_income_tree)
    first = await paths_of(maker, user)
    assert all(p in first for p in INCOME_PATHS_8_2)
    assert await comp_paths(maker, user) == sorted(
        [("income", "income/other-income"), ("expense", FALLBACK), ("expense", GROC)]
    )
    await run_sync(test_engine, ensure_income_tree)  # second run: no duplicates, nothing moves
    assert await paths_of(maker, user) == first
    assert await comp_paths(maker, user) == sorted(
        [("income", "income/other-income"), ("expense", FALLBACK), ("expense", GROC)]
    )
    async with maker() as s:
        assert await aggregate_net_by_category(s, user, *window) == before  # income never counted as spend
        root = (await s.execute(select(Category).where(Category.user_id == user, Category.path == "income"))).scalar_one()
        assert root.is_default and not root.is_leaf and root.parent_id is None and root.level == 0


async def test_migration_respects_existing_income_root_and_leaf(test_engine, maker, user_auth):
    user = uid(user_auth)
    await strip_income(test_engine, user)
    async with maker() as s:
        root = Category(user_id=user, name="My Money In", path="income", level=0, is_leaf=False)
        s.add(root)
        await s.flush()
        s.add(Category(user_id=user, name="Pay", path="income/salary", parent_id=root.id, level=1, is_leaf=True))
        await s.commit()
    await run_sync(test_engine, ensure_income_tree)
    paths = await paths_of(maker, user)
    assert [p for p in paths if p.startswith("income")] == sorted(INCOME_PATHS_8_2)  # no duplicates
    async with maker() as s:
        rows = {c.path: c for c in (await s.execute(select(Category).where(Category.user_id == user, Category.path.like("income%")))).scalars()}
        assert rows["income"].name == "My Money In" and not rows["income"].is_default
        assert rows["income/salary"].name == "Pay" and not rows["income/salary"].is_default
        assert rows["income/interest"].parent_id == rows["income"].id and rows["income/interest"].is_default


async def test_migration_leaves_a_used_leaf_root_alone(test_engine, maker, user_auth, acct):
    user = uid(user_auth)
    await strip_income(test_engine, user)
    async with maker() as s:
        s.add(Category(user_id=user, name="Income", path="income", level=0, is_leaf=True))
        await s.commit()
    await insert_tx(maker, user, uuid.UUID(acct["id"]), "income", "income")
    await run_sync(test_engine, ensure_income_tree)
    assert [p for p in await paths_of(maker, user) if p.startswith("income")] == ["income"]


async def test_migration_downgrade_reverses_and_keeps_referenced(test_engine, maker, user_auth, acct):
    user = uid(user_auth)
    account = uuid.UUID(acct["id"])
    await strip_income(test_engine, user)
    await insert_tx(maker, user, account, FALLBACK, "income")
    await run_sync(test_engine, ensure_income_tree)
    await run_sync(test_engine, remove_income_tree)
    assert await comp_paths(maker, user) == [("income", FALLBACK)]
    assert not [p for p in await paths_of(maker, user) if p.startswith("income")]

    # a leaf that a transaction still uses (and so its root) survives the downgrade
    await run_sync(test_engine, ensure_income_tree)
    await insert_tx(maker, user, account, "income/salary", "income")
    await run_sync(test_engine, remove_income_tree)
    assert [p for p in await paths_of(maker, user) if p.startswith("income")] == ["income", "income/salary"]


async def test_migration_scopes_each_user(test_engine, maker, client, user_auth, acct):
    other = await client.post(
        "/auth/register", json={"email": f"o-{uuid.uuid4().hex[:8]}@example.com", "password": "password123", "name": "O"}
    )
    other_id = uuid.UUID(other.json()["user"]["id"])
    for u in (uid(user_auth), other_id):
        await strip_income(test_engine, u)
    await run_sync(test_engine, ensure_income_tree)
    for u in (uid(user_auth), other_id):
        assert [p for p in await paths_of(maker, u) if p.startswith("income")] == sorted(INCOME_PATHS_8_2)


# ------------------------------------------------------------------ K3 kind guard


async def test_create_guard_both_directions(client, user_auth, acct):
    h = user_auth["headers"]
    salary, groc = await cat_id(client, h, "income/salary"), await cat_id(client, h, GROC)
    bad_expense = await client.post("/transactions", json=txn_body(acct, salary), headers=h)
    assert bad_expense.status_code == 422 and "income" in bad_expense.json()["detail"]
    bad_income = await client.post("/transactions", json=txn_body(acct, groc, "income"), headers=h)
    assert bad_income.status_code == 422
    assert (await client.post("/transactions", json=txn_body(acct, groc), headers=h)).status_code == 201
    assert (await client.post("/transactions", json=txn_body(acct, salary, "income"), headers=h)).status_code == 201
    mixed = txn_body(acct, groc, amount="100.00")
    mixed["components"] = [{"category_id": groc, "amount": "50.00"}, {"category_id": salary, "amount": "50.00"}]
    assert (await client.post("/transactions", json=mixed, headers=h)).status_code == 422


async def test_user_created_root_counts_as_expense(client, user_auth, acct):
    h = user_auth["headers"]
    root = await client.post("/categories", json={"name": "Side Hustle"}, headers=h)
    child = await client.post("/categories", json={"name": "Gear", "parent_id": root.json()["id"]}, headers=h)
    assert child.status_code == 201, child.text
    gear = child.json()["id"]
    assert (await client.post("/transactions", json=txn_body(acct, gear), headers=h)).status_code == 201
    assert (await client.post("/transactions", json=txn_body(acct, gear, "income"), headers=h)).status_code == 422


async def test_update_guard(client, user_auth, acct):
    h = user_auth["headers"]
    salary, groc = await cat_id(client, h, "income/salary"), await cat_id(client, h, GROC)
    exp = (await client.post("/transactions", json=txn_body(acct, groc), headers=h)).json()["id"]
    inc = (await client.post("/transactions", json=txn_body(acct, salary, "income"), headers=h)).json()["id"]

    # components change to the wrong kind
    r = await client.put(f"/transactions/{exp}", json={"components": [{"category_id": salary, "amount": "100.00"}]}, headers=h)
    assert r.status_code == 422
    r = await client.put(f"/transactions/{inc}", json={"components": [{"category_id": groc, "amount": "100.00"}]}, headers=h)
    assert r.status_code == 422
    # type changes while the stored components keep the old kind
    r = await client.put(
        f"/transactions/{exp}", json={"type": "income", "source_account_id": None, "destination_account_id": acct["id"]}, headers=h
    )
    assert r.status_code == 422
    r = await client.put(
        f"/transactions/{inc}", json={"type": "expense", "destination_account_id": None, "source_account_id": acct["id"]}, headers=h
    )
    assert r.status_code == 422
    # description-only edit and a same-kind component swap pass; a coherent type+components change passes
    assert (await client.put(f"/transactions/{inc}", json={"description": "x"}, headers=h)).status_code == 200
    interest = await cat_id(client, h, "income/interest")
    assert (await client.put(f"/transactions/{inc}", json={"components": [{"category_id": interest, "amount": "100.00"}]}, headers=h)).status_code == 200
    r = await client.put(
        f"/transactions/{exp}",
        json={"type": "income", "source_account_id": None, "destination_account_id": acct["id"],
              "components": [{"category_id": salary, "amount": "100.00"}]},
        headers=h,
    )
    assert r.status_code == 200, r.text


async def test_review_edit_guard(client, user_auth, acct, maker):
    h = user_auth["headers"]
    salary, groc = await cat_id(client, h, "income/salary"), await cat_id(client, h, GROC)
    tx_id = (await client.post("/transactions", json=txn_body(acct, salary, "income"), headers=h)).json()["id"]
    async with maker() as s:
        await s.execute(text("UPDATE transactions SET status='pending_review' WHERE id=:i"), {"i": tx_id})
        await s.commit()
    r = await post(client, user_auth, f"/review/transactions/{tx_id}/edit", {"components": [{"category_id": groc, "amount": "100.00"}]})
    assert r.status_code == 422
    r = await post(client, user_auth, f"/review/transactions/{tx_id}/edit", {"components": [{"category_id": salary, "amount": "100.00"}]})
    assert r.status_code == 200, r.text


async def test_review_create_picks_kind_matched_default(client, user_auth, acct, maker):
    h = user_auth["headers"]
    parsed = {"amount": "500.00", "type": "credit", "merchant": "Acme", "date": date.today().isoformat(),
              "currency": "INR", "unlinked_reason": "no_account_match"}
    from tests.test_review import add_task as add_review_task

    task = await add_review_task(maker, user_auth, parsed, type="sms")
    r = await post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": acct["id"]})
    assert r.status_code == 201, r.text
    tx = await client.get(f"/transactions/{r.json()['transaction']['id']}", headers=h)
    assert tx.json()["type"] == "income" and tx.json()["components"][0]["category_path"] == "income/other-income"


async def test_review_create_income_without_income_tree_is_422(client, user_auth, acct, maker, test_engine):
    await strip_income(test_engine, uid(user_auth))
    from tests.test_review import add_task as add_review_task

    parsed = {"amount": "500.00", "type": "credit", "merchant": "Acme", "date": date.today().isoformat(), "currency": "INR",
              "unlinked_reason": "no_account_match"}
    task = await add_review_task(maker, user_auth, parsed, type="sms")
    r = await post(client, user_auth, f"/review/tasks/{task}/create", {"account_id": acct["id"]})
    assert r.status_code == 422 and "income" in r.json()["detail"].lower()


async def test_budget_categories_must_be_expense_kind(client, user_auth):
    h = user_auth["headers"]
    base = {"name": "B", "amount": "1000.00", "period_type": "monthly", "start_date": date.today().isoformat()}
    salary, groc = await cat_id(client, h, "income/salary"), await cat_id(client, h, GROC)
    assert (await client.post("/budgets", json={**base, "category_ids": [salary]}, headers=h)).status_code == 422
    assert (await client.post("/budgets", json={**base, "category_ids": [groc, salary]}, headers=h)).status_code == 422
    ok = await client.post("/budgets", json={**base, "category_ids": [groc]}, headers=h)
    assert ok.status_code == 201
    r = await client.put(f"/budgets/{ok.json()['id']}", json={"category_ids": [salary]}, headers=h)
    assert r.status_code == 422


async def test_cross_kind_moves(client, user_auth, acct):
    h = user_auth["headers"]
    salary, groc = await cat_id(client, h, "income/salary"), await cat_id(client, h, GROC)
    interest, other_income = await cat_id(client, h, "income/interest"), await cat_id(client, h, "income/other-income")
    essentials = await cat_id(client, h, "expenses/essentials")
    income_root = await cat_id(client, h, "income")
    await client.post("/transactions", json=txn_body(acct, salary, "income"), headers=h)
    await client.post("/transactions", json=txn_body(acct, groc), headers=h)

    # referenced: either direction is 422
    assert (await client.post(f"/categories/{salary}/move", json={"parent_id": essentials}, headers=h)).status_code == 422
    assert (await client.post(f"/categories/{groc}/move", json={"parent_id": income_root}, headers=h)).status_code == 422
    # a subtree holding a referenced leaf is blocked too
    exp_parent = await cat_id(client, h, "expenses/essentials")
    assert (await client.post(f"/categories/{exp_parent}/move", json={"parent_id": income_root}, headers=h)).status_code == 422
    # same kind: fine
    assert (await client.post(f"/categories/{salary}/move", json={"parent_id": income_root, "sort_order": 3}, headers=h)).status_code == 200
    # unreferenced: allowed, and the subtree is re-pathed
    r = await client.post(f"/categories/{interest}/move", json={"parent_id": essentials}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["path"] == "expenses/essentials/interest"
    # now an expense category, so it is usable on an expense and refused on an income
    assert (await client.post("/transactions", json=txn_body(acct, interest), headers=h)).status_code == 201
    assert (await client.post("/transactions", json=txn_body(acct, interest, "income"), headers=h)).status_code == 422
    # roots still cannot be deleted
    assert (await client.delete(f"/categories/{income_root}", headers=h)).status_code == 409
    assert other_income


# ------------------------------------------------------------------ K4 AI


@pytest.mark.parametrize(
    "text_,expected",
    [
        ("SALARY CREDIT ACME", "income/salary"),
        ("NEFT sal cr acme", "income/salary"),
        ("payroll dec", "income/salary"),
        ("Interest credited", "income/interest"),
        ("INT. CR for quarter", "income/interest"),
        ("int pd 12.5", "income/interest"),
        ("Refund from amazon", "income/refunds-and-cashback"),
        ("cashback received", "income/refunds-and-cashback"),
        ("UPI reversal", "income/refunds-and-cashback"),
        ("internet bill", None),
        ("salaried person", None),
        ("print dept", None),
        ("rahul@upi", None),
    ],
)
def test_income_rules_use_token_boundaries(text_, expected):
    leaves = {p: 1 for p in INCOME_PATHS[1:]}
    assert income_rule_category(leaves, text_) == expected
    assert income_rule_category({}, text_) is None  # missing leaf -> no answer


async def credit_sms(maker, user_auth, body):
    await add_task(maker, uid(user_auth), body=body)


async def test_salary_sms_goes_to_income_salary_via_rule(maker, user_auth, acct):
    llm = MockProvider()
    await credit_sms(maker, user_auth, "Rs.50,000.00 credited to a/c **1234 on 05-12-25 by ACME PAYROLL")
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert tx.type == "income" and await comp_path(maker, tx) == "income/salary" and llm.calls == []


async def test_salary_email_goes_to_income_salary_via_rule(maker, user_auth, acct):
    llm = MockProvider({"Subject:": {"amount": "50000", "type": "credit", "last_four_digits": "1234",
                                     "merchant": "ACME SALARY", "date": "2025-12-05"}})
    task_id = await add_task(maker, uid(user_auth), type_="email", body="Salary credited to your account 1234")
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "income/salary"
    assert (await reload_task(maker, task_id)).parsed_result["category_source"] == "rule"
    assert not any(CAT in c["prompt"] for c in llm.calls)  # the rule answered; no categoriser call


async def test_rules_for_a_debit_never_return_income(maker, user_auth, acct):
    # "salary" in a debit's merchant must not reach income/salary
    body = "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA salary-cafe@icici (UPI Ref No 1)"
    llm = MockProvider({CAT: {"category": "income/salary"}, G1: {"group": "Income"}})
    await add_task(maker, uid(user_auth), body=body)
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert tx.type == "expense" and await comp_path(maker, tx) == FALLBACK


@pytest.mark.parametrize("answer", ["income/salary", "income", "expenses/essentials/groceries", "income/nope"])
async def test_debit_llm_never_gets_income_path(maker, user_auth, acct, answer):
    body = "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA zorbaz@icici (UPI Ref No 1)"
    llm = MockProvider({G1: {"group": "Food & Dining"}, "Allowed category paths": {"category": answer}})
    await add_task(maker, uid(user_auth), body=body)
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert (await comp_path(maker, tx)).startswith("expenses/")


@pytest.mark.parametrize("answer", ["expenses/essentials/groceries", "expenses/miscellaneous/other", "income", "nope"])
async def test_credit_llm_never_gets_expense_path(maker, user_auth, acct, answer):
    llm = MockProvider({CAT: {"category": answer}})
    await add_task(maker, uid(user_auth), body=HDFC_CREDIT)
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "income/other-income"


async def test_credit_fallback_uses_any_income_leaf_when_default_deleted(client, maker, user_auth, acct, test_engine):
    async with test_engine.begin() as conn:
        await conn.execute(text("DELETE FROM categories WHERE user_id=:u AND path='income/other-income'"), {"u": uid(user_auth)})
    await add_task(maker, uid(user_auth), body=HDFC_CREDIT)
    await run_once(maker, "w1", MockProvider())
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "income/salary"  # neutral fallback: not dividends or interest


async def test_no_income_category_is_unlinked_and_visible_in_review(client, maker, user_auth, acct, test_engine):
    await strip_income(test_engine, uid(user_auth))
    task_id = await add_task(maker, uid(user_auth), body=HDFC_CREDIT)
    await run_once(maker, "w1", MockProvider())
    task = await reload_task(maker, task_id)
    assert task.status == "completed" and task.linked_transaction_id is None
    assert task.parsed_result["unlinked_reason"] == "no_income_category"
    assert await all_txns(maker) == []
    (item,) = (await client.get("/review/pending", headers=user_auth["headers"])).json()
    assert item["kind"] == "unlinked" and item["reason"] == "no_income_category"
    assert "income category" in item["reason_text"]


async def test_debit_still_books_without_an_income_tree(maker, user_auth, acct, test_engine):
    await strip_income(test_engine, uid(user_auth))
    await add_task(maker, uid(user_auth), body=HDFC_DEBIT)
    await run_once(maker, "w1", MockProvider())
    (tx,) = await all_txns(maker)
    assert tx.type == "expense"


async def test_receipt_items_never_use_income_categories(client, maker, user_auth, acct):
    from app.ai.categorizer import load_leaf_paths

    async with maker() as s:
        expense = await load_leaf_paths(s, uid(user_auth), "expense")
        income = await load_leaf_paths(s, uid(user_auth), "income")
    assert expense and all(p.startswith("expenses/") for p in expense)
    assert sorted(income) == sorted(INCOME_PATHS[1:])


# ------------------------------------------------------------------ review round


async def test_downgrade_restores_leaf_on_users_own_income_root(test_engine, maker, user_auth):
    user = uid(user_auth)
    await strip_income(test_engine, user)
    async with maker() as s:
        s.add(Category(user_id=user, name="Income", path="income", level=0, is_leaf=True))
        await s.commit()
    await run_sync(test_engine, ensure_income_tree)  # becomes a parent, gains seeded leaves
    await run_sync(test_engine, remove_income_tree)
    async with maker() as s:
        root = (await s.execute(select(Category).where(Category.user_id == user, Category.path == "income"))).scalar_one()
    assert root.is_leaf and not root.is_default


async def test_refund_email_footer_does_not_become_interest(maker, user_auth, acct):
    llm = MockProvider({"Subject:": {"amount": "500", "type": "credit", "last_four_digits": "1234",
                                     "merchant": "Shop", "date": "2025-12-05"}})
    body = "Credited to account 1234. Shop your next order on interest-free EMI."
    task_id = await add_task(maker, uid(user_auth), type_="email", body=body)
    # the fixture's subject is "Alert"; the body footer must never be scanned for income rules
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) != "income/interest"
    assert (await reload_task(maker, task_id)).parsed_result["category_source"] != "rule"


async def test_refund_subject_wins_over_interest_footer(maker, user_auth, acct):
    raw = {"from": "a@b.com", "subject": "Refund processed", "attachments": [],
           "body": "Credited to account 1234. Get interest-free EMI on your next order."}
    llm = MockProvider({"Subject:": {"amount": "500", "type": "credit", "last_four_digits": "1234",
                                     "merchant": "Shop", "date": "2025-12-05"}})
    await add_task(maker, uid(user_auth), type_="email", raw=raw)
    await run_once(maker, "w1", llm)
    (tx,) = await all_txns(maker)
    assert await comp_path(maker, tx) == "income/refunds-and-cashback"


def test_refund_checked_before_interest():
    leaves = {p: 1 for p in INCOME_PATHS[1:]}
    assert income_rule_category(leaves, "refund of interest charged") == "income/refunds-and-cashback"


async def test_cross_kind_move_blocked_by_budget(client, user_auth):
    h = user_auth["headers"]
    groc = await cat_id(client, h, GROC)
    income_root = await cat_id(client, h, "income")
    base = {"name": "B", "amount": "1000.00", "period_type": "monthly", "start_date": date.today().isoformat()}
    assert (await client.post("/budgets", json={**base, "category_ids": [groc]}, headers=h)).status_code == 201
    r = await client.post(f"/categories/{groc}/move", json={"parent_id": income_root}, headers=h)
    assert r.status_code == 422 and "budgets" in r.json()["detail"]
    essentials = await cat_id(client, h, "expenses/essentials")  # subtree holds the budgeted leaf
    assert (await client.post(f"/categories/{essentials}/move", json={"parent_id": income_root}, headers=h)).status_code == 422


async def test_same_parent_move_keeps_path(client, user_auth):
    h = user_auth["headers"]
    income_root = await cat_id(client, h, "income")
    r = await client.post(f"/categories/{income_root}/move", json={"parent_id": None}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["path"] == "income"
    cats = (await client.get("/categories", headers=h)).json()
    assert sum(c["path"].startswith("income") for c in cats) == 6
