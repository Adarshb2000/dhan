"""Adversarial Phase 20 checks (reviewer). Each test ASSERTS the safe outcome."""
import asyncio
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text, update

from app.ai import duplicates as dup
from app.auth import reset as reset_mod
from app.budgets import service as budgets
from app.main import app as fastapi_app
from app.models import Budget, Category, StatementImport, Transaction, TransactionComponent, User
from app.statements import service as stmt_service
from tests.test_phase_20 import (  # noqa: F401
    H, add_spend, as_old_user, at, data_dir, leaf_id, maker, populate, run_migration, uid,
)

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------- migration: parents that are leaves

async def _leaf_with_children(maker, u):
    async with maker() as s:
        rows = (await s.execute(text(
            "SELECT p.path FROM categories p JOIN categories c ON c.parent_id = p.id "
            "WHERE p.user_id = :u AND p.is_leaf GROUP BY p.path"), {"u": u})).scalars().all()
    return rows


async def test_migration_never_adds_children_under_a_leaf_that_holds_spend(client, user_auth, maker, test_engine):
    """A user who deleted every Travel leaf: the app flips Travel to a leaf; they then booked spend on it."""
    u = uid(user_auth)
    await as_old_user(maker, u)
    async with maker() as s:
        await s.execute(text("DELETE FROM categories WHERE user_id = :u AND path LIKE 'expenses/travel/%'"), {"u": u})
        await s.execute(text("UPDATE categories SET is_leaf = true WHERE user_id = :u AND path = 'expenses/travel'"), {"u": u})
        await s.commit()
    await add_spend(maker, u, "expenses/travel", "900.00", at(2026, 11, 3))
    await run_migration(test_engine)
    assert await _leaf_with_children(maker, u) == []


async def test_migration_never_adds_children_under_a_user_made_family_leaf(client, user_auth, maker, test_engine):
    u = uid(user_auth)
    await as_old_user(maker, u)
    async with maker() as s:
        root = (await s.execute(select(Category.id).where(Category.user_id == u, Category.path == "expenses"))).scalar_one()
        s.add(Category(user_id=u, name="Family", parent_id=root, path="expenses/family", level=1, sort_order=50, is_leaf=True, is_default=False))
        await s.commit()
    await add_spend(maker, u, "expenses/family", "300.00", at(2026, 11, 3))
    await run_migration(test_engine)
    assert await _leaf_with_children(maker, u) == []


# ---------------------------------------------------------------- reset vs statement apply lock order


# ---------------------------------------------------------------- pages after reset

async def test_every_get_page_survives_a_reset(client, user_auth, maker, data_dir):
    await populate(client, maker, user_auth, data_dir)
    assert (await client.post("/auth/reset-data", json={"password": "password123"}, headers=H(user_auth))).status_code == 200
    bad = []
    for route in fastapi_app.routes:
        methods = getattr(route, "methods", set()) or set()
        path = getattr(route, "path", "")
        if "GET" not in methods or "{" in path or path.startswith(("/docs", "/openapi", "/redoc")):
            continue
        r = await client.get(path, headers=H(user_auth))
        if r.status_code >= 500 and path != "/currency/rates":  # that one needs the network (503 in tests)
            bad.append((path, r.status_code))
    assert bad == []


# ---------------------------------------------------------------- budgets

TODAY = date(2026, 12, 10)


async def test_suggestion_ist_month_edges(client, user_auth, maker):
    u = uid(user_auth)
    g = "expenses/essentials/groceries"
    await add_spend(maker, u, g, "3000.00", datetime(2026, 8, 31, 19, 0, tzinfo=timezone.utc))   # 1 Sep 00:30 IST: in
    await add_spend(maker, u, g, "90000.00", datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc))  # 1 Dec 00:30 IST: out
    await add_spend(maker, u, g, "90000.00", datetime(2026, 8, 31, 18, 0, tzinfo=timezone.utc))   # 31 Aug 23:30 IST: out
    async with maker() as s:
        out = await budgets.suggest(s, u, TODAY)
    ess = [x for x in out["suggestions"] if x["group_path"] == "expenses/essentials"][0]
    assert ess["monthly_average"] == Decimal("1000.00") and ess["suggested"] == Decimal("1000")


async def test_paused_budget_blocks_auto_setup_and_marks_group(client, user_auth, maker):
    u = uid(user_auth)
    await add_spend(maker, u, "expenses/essentials/groceries", "3000.00", at(2026, 10, 3))
    groc = await leaf_id(maker, u, "expenses/essentials/groceries")
    async with maker() as s:
        b = Budget(user_id=u, name="Old", amount=Decimal("100"), period_type="monthly", is_active=False)
        s.add(b)
        await s.flush()
        from app.models import BudgetCategory
        s.add(BudgetCategory(budget_id=b.id, category_id=groc))
        await s.execute(update(User).where(User.id == u).values(budgets_auto_at=None))
        await s.commit()
    async with maker() as s:
        assert await budgets.auto_setup(s, u, TODAY) == []
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(Budget).where(Budget.user_id == u))).scalar_one() == 1


async def test_two_tabs_auto_setup_make_one_set(client, user_auth, maker):
    u = uid(user_auth)
    await add_spend(maker, u, "expenses/essentials/groceries", "3000.00", at(2026, 10, 3))
    async with maker() as s:
        await s.execute(update(User).where(User.id == u).values(budgets_auto_at=None))
        await s.commit()

    async def one():
        async with maker() as s:
            return await budgets.auto_setup(s, u, TODAY)
    a, b = await asyncio.gather(one(), one())
    assert sorted([len(a), len(b)]) == [0, 1]
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(Budget).where(Budget.user_id == u))).scalar_one() == 1


async def test_two_concurrent_applies_do_not_duplicate_budgets(client, user_auth, maker):
    u = uid(user_auth)
    await add_spend(maker, u, "expenses/essentials/groceries", "3000.00", at(2026, 10, 3))

    async def one():
        async with maker() as s:
            return await budgets.create_from_suggestions(s, u, [("expenses/essentials", None)], TODAY)
    await asyncio.gather(one(), one())
    async with maker() as s:
        n = (await s.execute(select(func.count()).select_from(Budget).where(Budget.user_id == u))).scalar_one()
    assert n == 1


async def test_apply_rejects_absurd_amount_cleanly(client, user_auth, maker):
    u = uid(user_auth)
    await add_spend(maker, u, "expenses/essentials/groceries", "3000.00", at(2026, 10, 3))
    r = await client.post("/budgets/suggestions", json={"picks": [{"group_path": "expenses/essentials", "amount": "1e20"}]}, headers=H(user_auth))
    assert r.status_code == 422, r.status_code


async def test_zero_and_negative_amounts_are_refused(client, user_auth):
    for amount in ("0", "-5"):
        r = await client.post("/budgets/suggestions", json={"picks": [{"group_path": "expenses/essentials", "amount": amount}]}, headers=H(user_auth))
        assert r.status_code == 422


async def test_sync_forwarding_status_never_creates_an_address(client, user_auth, maker, monkeypatch):
    from cryptography.fernet import Fernet

    from app.config import settings
    from app.models import MailAlias

    monkeypatch.setattr(settings, "mail_domain", "mail.example.com")
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())
    r = await client.get("/mail/address/current", headers=H(user_auth))
    assert r.status_code == 200 and r.json()["enabled"] is True and r.json()["address"] is None
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(MailAlias))).scalar_one() == 0
    made = (await client.get("/mail/address", headers=H(user_auth))).json()["address"]  # the Connect email page makes it
    assert (await client.get("/mail/address/current", headers=H(user_auth))).json()["address"] == made


async def test_chained_stage_does_not_commit_after_a_reset(client, user_auth, maker, data_dir):
    """The worker re-checks its task row right before it completes, whatever the stage wrote."""
    from app.ai import queue
    from app.models import AITask
    from tests.test_ai_worker import add_task

    u = uid(user_auth)
    await add_task(maker, u)
    s_w = maker()
    try:
        task = await queue.claim_next(s_w, "worker-A")
        async with maker() as other:
            await reset_mod.reset_data(other, await other.get(User, u))
        with pytest.raises(dup.TaskGone):
            await dup.lock_task(s_w, task)
    finally:
        await s_w.close()
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(AITask))).scalar_one() == 0


async def test_concurrent_applies_via_api_make_one_budget(client, user_auth, maker):
    u = uid(user_auth)
    await add_spend(maker, u, "expenses/essentials/groceries", "3000.00", datetime.now(timezone.utc).replace(day=1) - __import__("datetime").timedelta(days=10))
    body = {"picks": [{"group_path": "expenses/essentials"}]}
    rs = await asyncio.gather(*[client.post("/budgets/suggestions", json=body, headers=H(user_auth)) for _ in range(3)])
    assert all(r.status_code == 201 for r in rs)
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(Budget).where(Budget.user_id == u))).scalar_one() == 1



# ---------------------------------------------------------------- keyword rules (pure)

from app.ai.merchant_rules import normalise_merchant, rule_category  # noqa: E402
from app.auth.seed import DEFAULT_LEAVES  # noqa: E402

ALL_LEAVES = {f"expenses/{p}/{s}": 1 for p, _, s in DEFAULT_LEAVES}


def cat(merchant):
    return rule_category(ALL_LEAVES, normalise_merchant(merchant), merchant)


@pytest.mark.parametrize("merchant,expected", [
    ("UBER INDIA", "expenses/travel/cabs-and-auto"),
    ("Starbucks Coffee", "expenses/food-and-dining/cafes-and-coffee"),
    ("RELIANCE JIO INFOCOMM", "expenses/essentials/mobile-and-internet"),
    ("IDFC FASTAG RECHARGE", "expenses/travel/parking-and-tolls"),
    ("SHELL INDIA MARKETS", "expenses/essentials/fuel"),
    ("BSNL", "expenses/essentials/mobile-and-internet"),
    ("Namma Yatri", "expenses/travel/cabs-and-auto"),
    ("JIO MART", "expenses/essentials/groceries"),
    ("JIO-BP FUEL STATION", "expenses/essentials/fuel"),
    ("Jio bp pulse", "expenses/essentials/fuel"),
])
def test_rules_match(merchant, expected):
    assert cat(merchant) == expected


@pytest.mark.parametrize("merchant", [
    "AIRTEL PAYMENTS BANK", "Airtel Payments", "OLA ELECTRIC TECHNOLOGIES",
    "ACT OF KINDNESS NGO", "SHELLYS BAKERY", "HP WORLD STORE",
])
def test_rules_do_not_match(merchant):
    got = cat(merchant)
    assert got not in {"expenses/essentials/mobile-and-internet", "expenses/travel/cabs-and-auto", "expenses/essentials/fuel"}


# ---------------------------------------------------------------- round 2: lock order and worker lock

from app.ai.llm.mock_provider import MockProvider  # noqa: E402
from app.ai.worker_main import run_once  # noqa: E402
from app.models import AITask  # noqa: E402



async def _import_with_pages(client, maker, auth, status="processing", page_status="completed"):
    u = uid(auth)
    acct = (await client.post("/accounts", json={"name": "HDFC", "type": "bank", "last_four_digits": "1234"}, headers=H(auth))).json()
    async with maker() as s:
        imp = StatementImport(user_id=u, account_id=uuid.UUID(acct["id"]), filename="s.pdf", file_type="pdf",
                              file_sha256=uuid.uuid4().hex * 2, cells=[], mapping={}, status=status)
        s.add(imp)
        await s.flush()
        s.add(AITask(user_id=u, type="statement_page", status=page_status, model="text", statement_import_id=imp.id,
                     parsed_result={"import_id": str(imp.id), "page": 1, "rows": []}))
        await s.commit()
        return u, imp.id


async def _race(maker, u, first, second):
    """first(session) runs and holds its locks; reset starts; then second(session) runs in the same transaction."""
    errors = []
    s_api = maker()
    try:
        await first(s_api)
        async def do_reset():
            async with maker() as s:
                try:
                    await reset_mod.reset_data(s, await s.get(User, u))
                except Exception as exc:  # noqa: BLE001
                    errors.append("reset " + exc.__class__.__name__ + str(getattr(exc, "orig", ""))[:60])
        t = asyncio.create_task(do_reset())
        await asyncio.sleep(0.6)
        try:
            await second(s_api)
            await s_api.commit()
        except Exception as exc:  # noqa: BLE001
            errors.append("api " + exc.__class__.__name__ + str(getattr(exc, "orig", ""))[:60])
            await s_api.rollback()
        await asyncio.wait_for(t, 15)
    finally:
        await s_api.close()
    return errors


async def test_reset_vs_refresh_processing_lock_order(client, user_auth, maker, data_dir):
    """refresh_processing (called on every GET of a processing import) locks the import row, then its page tasks."""
    u, imp_id = await _import_with_pages(client, maker, user_auth)
    errors = await _race(
        maker, u,
        lambda s: stmt_service.get_import(s, u, imp_id, lock=True),
        lambda s: s.execute(select(AITask).where(AITask.statement_import_id == imp_id).with_for_update()),
    )
    assert not any("Deadlock" in e for e in errors), errors


async def test_reset_vs_approve_all_lock_order(client, user_auth, maker, data_dir):
    """approve_all locks the import row, then the import's transactions."""
    u, imp_id = await _import_with_pages(client, maker, user_auth, status="applied")
    from app.models import Transaction
    async with maker() as s:
        s.add(Transaction(user_id=u, date=__import__("datetime").datetime.now(__import__("datetime").timezone.utc), description="x",
                          total_amount=1, currency="INR", exchange_rate=1, type="expense", status="pending_review",
                          ai_source="statement", statement_import_id=imp_id))
        await s.commit()
    errors = await _race(
        maker, u,
        lambda s: stmt_service.get_import(s, u, imp_id, lock=True, load=False),
        lambda s: s.execute(select(Transaction.id).where(Transaction.statement_import_id == imp_id).with_for_update()),
    )
    assert not any("Deadlock" in e for e in errors), errors


async def test_real_apply_started_first_then_reset_both_finish(client, user_auth, maker, data_dir, monkeypatch):
    """The original interleaving: apply is inside its locks when reset arrives."""
    u, imp_id = await _import_with_pages(client, maker, user_auth, status="pending_review")
    gate = asyncio.Event()
    real = stmt_service.find_duplicates

    async def slow(*a, **k):
        await gate.wait()
        return await real(*a, **k)
    monkeypatch.setattr(stmt_service, "find_duplicates", slow)
    out = []

    async def apply():
        async with maker() as s:
            try:
                await stmt_service.apply_import(s, await s.get(User, u), imp_id)
                out.append("applied")
            except Exception as exc:  # noqa: BLE001
                out.append("apply " + exc.__class__.__name__)

    async def reset():
        async with maker() as s:
            try:
                await reset_mod.reset_data(s, await s.get(User, u))
                out.append("reset")
            except Exception as exc:  # noqa: BLE001
                out.append("reset " + exc.__class__.__name__)
    a = asyncio.create_task(apply())
    await asyncio.sleep(0.4)
    r = asyncio.create_task(reset())
    await asyncio.sleep(0.6)
    gate.set()
    await asyncio.wait_for(asyncio.gather(a, r), 20)
    assert sorted(out) == ["applied", "reset"], out
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(StatementImport).where(StatementImport.user_id == u))).scalar_one() == 0


async def test_statement_page_completes_while_a_long_apply_holds_the_lock(client, user_auth, maker, data_dir, monkeypatch):
    """A page read only writes its task row. Before round 2 it completed regardless of the user lock; now it needs
    the lock at complete. With a short worker timeout, a held lock must not throw the page's model work away."""
    u, imp_id = await _import_with_pages(client, maker, user_auth, page_status="queued")
    async with maker() as s:
        await s.execute(text("UPDATE ai_tasks SET raw_input = 'Date Desc Amount', parsed_result = :p WHERE statement_import_id = :i"),
                        {"p": '{"page": 1}', "i": imp_id})
        await s.commit()
    monkeypatch.setattr(dup, "WORKER_LOCK_TIMEOUT", "1s")
    holder = maker()
    try:
        await dup.lock_user(holder, u)  # a long statement apply of another import
        llm = MockProvider({"": {"rows": []}})
        await run_once(maker, "worker-A", llm)
    finally:
        await holder.rollback()
        await holder.close()
    async with maker() as s:
        status = (await s.execute(select(AITask.status).where(AITask.statement_import_id == imp_id))).scalar_one()
    assert status == "completed", status
