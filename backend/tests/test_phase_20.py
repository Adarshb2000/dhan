"""Phase 20: richer defaults, starter budgets, reset data."""

import importlib.util
import json
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai import duplicates as dup
from app.ai import queue
from app.ai import service as ai_service
from app.ai.llm.mock_provider import MockProvider
from app.ai.merchant_rules import rule_category
from app.ai.worker_main import run_once
from app.auth import reset as reset_mod
from app.auth import seed
from app.budgets import service as budgets
from app.config import settings
from app.models import (
    AITask, Budget, BudgetCategory, Category, DuplicatePair, Holding, HoldingImport, InboxMessage, MailAlias,
    MailImport, Receipt, Split, StatementImport, Tag, Transaction, TransactionComponent, TransactionTag,
    TransferSuggestion, User, UserSecret,
)
from tests.test_ai_worker import HDFC_DEBIT, add_task

pytestmark = pytest.mark.asyncio

NEW_LEAVES = [f"expenses/{p}/{s}" for p, _, s in [(l[0], l[1], l[2]) for l in seed.DEFAULT_LEAVES[-15:]]]
NEW_TAGS = ["family", "friends", "office", "festival", "medical", "online", "cash", "trip", "subscription", "weekend"]


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


def H(auth):
    return auth["headers"]


def uid(auth) -> uuid.UUID:
    return uuid.UUID(auth["user"]["id"])


async def second_user(client):
    resp = await client.post("/auth/register", json={"password": "password123", "name": "Other"})
    assert resp.status_code == 201
    d = resp.json()
    return {"headers": {"Authorization": f"Bearer {d['access_token']}"}, "user": d["user"]}


# ------------------------------------------------------------------ defaults


async def test_signup_gets_new_leaves_group_tags_and_stamp(client, user_auth, maker):
    cats = (await client.get("/categories", headers=H(user_auth))).json()
    paths = {c["path"] for c in cats}
    assert set(NEW_LEAVES) <= paths and "expenses/family" in paths
    assert len(NEW_LEAVES) == 15
    tags = {t["name"] for t in (await client.get("/tags", headers=H(user_auth))).json()}
    assert set(NEW_TAGS) <= tags
    async with maker() as s:
        user = await s.get(User, uid(user_auth))
        assert user.defaults_version == seed.DEFAULTS_VERSION and user.budgets_auto_at is not None
    assert "expenses/essentials/healthcare" in paths  # an existing leaf stays where it was


def load_migration():
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0013_defaults_and_budget_marker.py"
    spec = importlib.util.spec_from_file_location("mig0013", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def as_old_user(maker, user_id):
    """What a user from before Phase 20 looks like: no new categories or tags, stamp 0."""
    async with maker() as s:
        await s.execute(text("DELETE FROM categories WHERE user_id = :u AND path = ANY(:p)"), {"u": user_id, "p": NEW_LEAVES + ["expenses/family"]})
        await s.execute(text("DELETE FROM tags WHERE user_id = :u AND lower(name) = ANY(:n)"), {"u": user_id, "n": NEW_TAGS})
        await s.execute(update(User).where(User.id == user_id).values(defaults_version=0, budgets_auto_at=None))
        await s.commit()


async def run_migration(test_engine):
    mod = load_migration()
    async with test_engine.begin() as conn:
        return await conn.run_sync(lambda c: mod.apply_defaults(c))


async def paths_of(maker, user_id):
    async with maker() as s:
        return set((await s.execute(select(Category.path).where(Category.user_id == user_id))).scalars())


async def test_migration_adds_defaults_once_and_respects_deletions_and_user_tags(client, user_auth, maker, test_engine):
    u = uid(user_auth)
    await as_old_user(maker, u)
    async with maker() as s:  # the user's own tag "Family" (capitalised) blocks the default "family"
        s.add(Tag(user_id=u, name="Family", color="#123456"))
        # and a user who deleted the whole Travel group: its new leaves have nowhere to go
        await s.execute(text("DELETE FROM categories WHERE user_id = :u AND path = 'expenses/travel'"), {"u": u})
        await s.commit()
    assert await run_migration(test_engine) == 1

    paths = await paths_of(maker, u)
    assert "expenses/essentials/fuel" in paths and "expenses/family/parents" in paths and "expenses/family" in paths
    assert "expenses/travel/cabs-and-auto" not in paths and "expenses/travel" not in paths
    async with maker() as s:
        names = list((await s.execute(select(Tag.name).where(Tag.user_id == u))).scalars())
        assert names.count("Family") == 1 and "family" not in names
        assert {"friends", "weekend"} <= set(names)
        assert (await s.get(User, u)).defaults_version == 1

    # the user deletes Fuel and renames Parents; the step runs again: nothing comes back, nothing is touched
    async with maker() as s:
        await s.execute(text("DELETE FROM categories WHERE user_id = :u AND path = 'expenses/essentials/fuel'"), {"u": u})
        await s.execute(text("UPDATE categories SET name = 'Mum and Dad' WHERE user_id = :u AND path = 'expenses/family/parents'"), {"u": u})
        await s.commit()
    assert await run_migration(test_engine) == 0
    paths = await paths_of(maker, u)
    assert "expenses/essentials/fuel" not in paths
    async with maker() as s:
        assert (await s.execute(select(Category.name).where(Category.user_id == u, Category.path == "expenses/family/parents"))).scalar_one() == "Mum and Dad"


async def test_migration_does_not_touch_other_users_and_stamped_users(client, user_auth, maker, test_engine):
    other = await second_user(client)
    await as_old_user(maker, uid(user_auth))
    before = await paths_of(maker, uid(other))
    assert await run_migration(test_engine) == 1  # only the old user
    assert await paths_of(maker, uid(other)) == before


async def test_migration_keeps_existing_phase_20_path_without_duplicate(client, user_auth, maker, test_engine):
    u = uid(user_auth)
    async with maker() as s:
        await s.execute(update(User).where(User.id == u).values(defaults_version=0))
        await s.commit()
    assert await run_migration(test_engine) == 1  # already has every path: adds none
    async with maker() as s:
        n = (await s.execute(select(func.count()).select_from(Category).where(Category.user_id == u, Category.path == "expenses/essentials/fuel"))).scalar_one()
    assert n == 1


def test_keyword_rules_map_new_merchants():
    leaves = {p: 1 for p in NEW_LEAVES + ["expenses/essentials/transportation", "expenses/essentials/utilities"]}
    assert rule_category(leaves, "UBER INDIA") == "expenses/travel/cabs-and-auto"
    assert rule_category(leaves, "Rapido") == "expenses/travel/cabs-and-auto"
    assert rule_category(leaves, "Namma Yatri") == "expenses/travel/cabs-and-auto"
    assert rule_category(leaves, "Starbucks Coffee") == "expenses/food-and-dining/cafes-and-coffee"
    assert rule_category(leaves, "Third Wave Coffee") == "expenses/food-and-dining/cafes-and-coffee"
    assert rule_category(leaves, "CCD") == "expenses/food-and-dining/cafes-and-coffee"
    assert rule_category(leaves, "Indian Oil Petrol Pump") == "expenses/essentials/fuel"
    assert rule_category(leaves, "HP Petrol Pump") == "expenses/essentials/fuel"
    assert rule_category(leaves, "Shell") == "expenses/essentials/fuel"
    assert rule_category(leaves, "Jio Prepaid") == "expenses/essentials/mobile-and-internet"
    assert rule_category(leaves, "BSNL") == "expenses/essentials/mobile-and-internet"
    assert rule_category(leaves, "NETC FASTag Recharge") == "expenses/travel/parking-and-tolls"
    assert rule_category(leaves, "BESCOM") == "expenses/essentials/utilities"
    # no new leaf (user deleted it): the old leaf is used if they have it, else the model decides
    old = {"expenses/essentials/transportation": 1}
    assert rule_category(old, "Uber") == "expenses/essentials/transportation"
    assert rule_category({"expenses/essentials/groceries": 1}, "Uber") is None


# ------------------------------------------------------------------ starter budgets

TODAY = date(2026, 12, 10)  # last 3 full months: Sep, Oct, Nov 2026


async def leaf_id(maker, user_id, path):
    async with maker() as s:
        return (await s.execute(select(Category.id).where(Category.user_id == user_id, Category.path == path))).scalar_one()


async def add_spend(maker, user_id, path, amount, when, *, type_="expense", status="confirmed", owed=None):
    cat = await leaf_id(maker, user_id, path)
    async with maker() as s:
        tx = Transaction(user_id=user_id, date=when, description="x", total_amount=Decimal(amount), currency="INR",
                         exchange_rate=1, type=type_, status=status, ai_source="manual")
        s.add(tx)
        await s.flush()
        comp = TransactionComponent(transaction_id=tx.id, category_id=cat, amount=Decimal(amount))
        s.add(comp)
        await s.flush()
        if owed:
            s.add(Split(transaction_id=tx.id, component_id=comp.id, person_name="Raj", amount=Decimal(owed), type="owed_to_me"))
        await s.commit()
        return tx.id


def at(y, m, d):
    return datetime(y, m, d, 12, 0, tzinfo=timezone.utc)


async def seed_spend(maker, u):
    g, ut, dn = "expenses/essentials/groceries", "expenses/essentials/utilities", "expenses/food-and-dining/dining-out"
    await add_spend(maker, u, g, "10000.00", at(2026, 9, 3))
    await add_spend(maker, u, ut, "6000.00", at(2026, 11, 20), owed="2000.00")  # my share 4000
    await add_spend(maker, u, dn, "1000.00", at(2026, 10, 5))
    await add_spend(maker, u, dn, "1.00", at(2026, 11, 30))
    # excluded: this month, before the window, a transfer, a casino bet, a pending item
    await add_spend(maker, u, g, "99999.00", at(2026, 12, 2))
    await add_spend(maker, u, g, "99999.00", at(2026, 8, 31))
    await add_spend(maker, u, g, "99999.00", at(2026, 10, 1), type_="transfer")
    await add_spend(maker, u, g, "99999.00", at(2026, 10, 1), type_="casino_bet")
    await add_spend(maker, u, g, "99999.00", at(2026, 10, 1), status="pending_review")


async def test_suggestion_math_window_rounding_and_exclusions(client, user_auth, maker):
    u = uid(user_auth)
    await seed_spend(maker, u)
    async with maker() as s:
        out = await budgets.suggest(s, u, TODAY)
    assert out["months"] == ["Sep 2026", "Oct 2026", "Nov 2026"] and out["ready"] is True
    by = {x["group_path"]: x for x in out["suggestions"]}
    assert set(by) == {"expenses/essentials", "expenses/food-and-dining"}  # no spend, no suggestion
    # essentials: (10000 + 4000) / 3 = 4666.67 -> 5000
    assert by["expenses/essentials"]["monthly_average"] == Decimal("4666.67") and by["expenses/essentials"]["suggested"] == Decimal("5000")
    # dining: 1001 / 3 = 333.67 -> 500
    assert by["expenses/food-and-dining"]["suggested"] == Decimal("500")
    assert not by["expenses/essentials"]["has_budget"]


def test_round_up_to_500():
    r = budgets._round_up
    assert r(Decimal("0.01")) == 500 and r(Decimal("500")) == 500 and r(Decimal("500.01")) == 1000 and r(Decimal("4999.99")) == 5000
    assert budgets._last_full_months(date(2026, 1, 15))[0] == (date(2025, 10, 1), date(2025, 10, 31))
    assert budgets._last_full_months(date(2026, 3, 1))[-1] == (date(2026, 2, 1), date(2026, 2, 28))


async def test_not_ready_without_spending(client, user_auth, maker):
    async with maker() as s:
        out = await budgets.suggest(s, uid(user_auth), TODAY)
    assert out["ready"] is False and out["suggestions"] == []
    resp = await client.get("/budgets/suggestions", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json()["ready"] is False


async def test_apply_skips_groups_with_budget_and_never_overwrites(client, user_auth, maker):
    u = uid(user_auth)
    await seed_spend(maker, u)
    groc = await leaf_id(maker, u, "expenses/essentials/groceries")
    async with maker() as s:
        b = Budget(user_id=u, name="Mine", amount=Decimal("1234"), period_type="monthly")
        s.add(b)
        await s.flush()
        s.add(BudgetCategory(budget_id=b.id, category_id=groc))
        await s.commit()
    async with maker() as s:
        sug = await budgets.suggest(s, u, TODAY)
        assert {x["group_path"]: x["has_budget"] for x in sug["suggestions"]}["expenses/essentials"] is True
    async with maker() as s:
        made = await budgets.create_from_suggestions(
            s, u, [("expenses/essentials", None), ("expenses/food-and-dining", Decimal("750")), ("expenses/travel", None)], TODAY
        )
    assert [m["name"] for m in made] == ["Food & Dining"] and made[0]["amount"] == Decimal("750")
    async with maker() as s:
        rows = (await s.execute(select(Budget.name, Budget.amount).where(Budget.user_id == u))).all()
    assert sorted((n, float(a)) for n, a in rows) == [("Food & Dining", 750.0), ("Mine", 1234.0)]


async def test_auto_setup_runs_once_and_only_without_budgets(client, user_auth, maker):
    u = uid(user_auth)
    await seed_spend(maker, u)
    async with maker() as s:  # an existing user: never tried before
        await s.execute(update(User).where(User.id == u).values(budgets_auto_at=None))
        await s.commit()
    async with maker() as s:
        made = await budgets.auto_setup(s, u, TODAY)
    assert sorted(m["name"] for m in made) == ["Essentials", "Food & Dining"]
    amounts = {m["name"]: m["amount"] for m in made}
    assert amounts["Essentials"] == Decimal("5000") and amounts["Food & Dining"] == Decimal("500")
    async with maker() as s:  # the user deletes them all: it does not run again
        await s.execute(text("DELETE FROM budgets WHERE user_id = :u"), {"u": u})
        await s.commit()
    async with maker() as s:
        assert await budgets.auto_setup(s, u, TODAY) == []
        assert (await s.execute(select(func.count()).select_from(Budget).where(Budget.user_id == u))).scalar_one() == 0


async def test_auto_setup_never_for_a_user_with_a_budget(client, user_auth, maker):
    u = uid(user_auth)
    await seed_spend(maker, u)
    cat = await leaf_id(maker, u, "expenses/essentials/groceries")
    async with maker() as s:
        b = Budget(user_id=u, name="Mine", amount=Decimal("50"), period_type="weekly", is_active=False)  # paused counts
        s.add(b)
        await s.flush()
        s.add(BudgetCategory(budget_id=b.id, category_id=cat))
        await s.execute(update(User).where(User.id == u).values(budgets_auto_at=None))
        await s.commit()
    async with maker() as s:
        assert await budgets.auto_setup(s, u, TODAY) == []
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(Budget).where(Budget.user_id == u))).scalar_one() == 1
        assert (await s.get(User, u)).budgets_auto_at is not None
    resp = await client.post("/budgets/auto-setup", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json() == []


async def test_new_user_first_open_makes_nothing(client, user_auth):
    resp = await client.post("/budgets/auto-setup", headers=H(user_auth))
    assert resp.status_code == 200 and resp.json() == []
    assert (await client.get("/budgets", headers=H(user_auth))).json() == []


# ------------------------------------------------------------------ reset


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


def touch(path: Path, body="x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


async def populate(client, maker, auth, data_dir):
    """One of every kind of row a reset deletes, plus the things it keeps. Returns the file paths made."""
    u = uid(auth)
    acct = (await client.post("/accounts", json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1000.00"}, headers=H(auth))).json()
    groc = await leaf_id(maker, u, "expenses/essentials/groceries")
    tx1 = await add_spend(maker, u, "expenses/essentials/groceries", "500.00", at(2026, 11, 3), owed="100.00")
    tx2 = await add_spend(maker, u, "expenses/essentials/groceries", "700.00", at(2026, 11, 4))
    files = {}
    async with maker() as s:
        tag = (await s.execute(select(Tag).where(Tag.user_id == u).limit(1))).scalar_one()
        s.add(TransactionTag(transaction_id=tx1, tag_id=tag.id))
        low, high = sorted([tx1, tx2])
        s.add(DuplicatePair(user_id=u, tx_low=low, tx_high=high))
        s.add(TransferSuggestion(user_id=u, tx_id=tx1, other_id=tx2, rule="r", reason="x"))
        queued = AITask(user_id=u, type="sms", status="queued", raw_input=json.dumps({"body": "x"}))
        proc = AITask(user_id=u, type="sms", status="processing", claimed_by="w", raw_input=json.dumps({"body": "x"}))
        rec_task = AITask(user_id=u, type="receipt", status="completed")
        s.add_all([queued, proc, rec_task])
        await s.flush()
        files["receipt"] = touch(data_dir / "receipts" / str(u) / f"{uuid.uuid4()}.pdf")
        files["task_dir"] = touch(data_dir / "receipts" / str(proc.id) / "att.pdf")
        s.add(Receipt(ai_task_id=rec_task.id, file_path=str(files["receipt"]), file_type="pdf", original_filename="r.pdf"))
        files["stmt"] = touch(data_dir / "receipts" / str(u) / "stmt.pdf")
        files["stmt_open"] = touch(data_dir / "receipts" / str(u) / "stmt-open.pdf")
        imp = StatementImport(user_id=u, account_id=uuid.UUID(acct["id"]), filename="s.pdf", file_type="pdf", file_sha256=uuid.uuid4().hex * 2,
                              cells=[], mapping={}, file_path=str(files["stmt"]))
        s.add(imp)
        files["hold"] = touch(data_dir / "receipts" / str(u) / "hold.pdf")
        hi = HoldingImport(user_id=u, account_id=uuid.UUID(acct["id"]), source="upload", filename="h.csv", as_of=date(2026, 11, 1), rows=[], file_path=str(files["hold"]))
        s.add(hi)
        await s.flush()
        s.add(Holding(user_id=u, account_id=uuid.UUID(acct["id"]), isin="INE000A01010", name="X", asset_class="equity", quantity=Decimal(1), as_of=date(2026, 11, 1), import_id=hi.id))
        mi = MailImport(user_id=u, status="done")
        s.add(mi)
        await s.flush()
        files["mail"] = touch(data_dir / "mail-imports" / str(u) / str(mi.id) / "a.mbox")
        alias = MailAlias(user_id=u, local_part=uuid.uuid4().hex[:16])
        s.add(alias)
        await s.flush()
        s.add(InboxMessage(user_id=u, alias_id=alias.id, size_bytes=1, key_id=uuid.uuid4(), meta_sealed=b"m", raw_sealed=b"r"))
        s.add(UserSecret(user_id=u, kind="pdf_password", label="bank", ciphertext=b"c", hint="ab"))
        b = Budget(user_id=u, name="B", amount=Decimal("100"), period_type="monthly")
        s.add(b)
        await s.flush()
        s.add(BudgetCategory(budget_id=b.id, category_id=groc))
        await s.commit()
    return files


DELETED = [Transaction, TransactionComponent, TransactionTag, Split, DuplicatePair, TransferSuggestion, AITask, Receipt, StatementImport,
           HoldingImport, Holding, MailImport, InboxMessage, Budget, BudgetCategory]
KEPT = [Category, Tag, MailAlias, UserSecret]


async def counts(maker, u):
    out = {}
    async with maker() as s:
        for m in DELETED + KEPT:
            if hasattr(m, "user_id"):
                q = select(func.count()).select_from(m).where(m.user_id == u)
            elif m is TransactionComponent or m is TransactionTag or m is Split:
                q = select(func.count()).select_from(m).join(Transaction, Transaction.id == m.transaction_id).where(Transaction.user_id == u)
            elif m is Receipt:
                q = select(func.count()).select_from(m).join(AITask, AITask.id == m.ai_task_id).where(AITask.user_id == u)
            else:  # BudgetCategory
                q = select(func.count()).select_from(m).join(Budget, Budget.id == m.budget_id).where(Budget.user_id == u)
            out[m.__name__] = (await s.execute(q)).scalar_one()
        out["Account"] = (await s.execute(text("SELECT count(*) FROM accounts WHERE user_id = :u"), {"u": u})).scalar_one()
    return out


async def test_reset_wrong_password_403_and_deletes_nothing(client, user_auth, maker, data_dir):
    files = await populate(client, maker, user_auth, data_dir)
    before = await counts(maker, uid(user_auth))
    resp = await client.post("/auth/reset-data", json={"password": "nope"}, headers=H(user_auth))
    assert resp.status_code == 403
    assert await counts(maker, uid(user_auth)) == before
    assert all(p.exists() for p in files.values())


async def test_reset_requires_login(client):
    assert (await client.post("/auth/reset-data", json={"password": "x"})).status_code in (401, 403)


async def test_reset_wrong_guesses_are_rate_limited(client, user_auth):
    codes = [(await client.post("/auth/reset-data", json={"password": "nope"}, headers=H(user_auth))).status_code for _ in range(12)]
    assert codes[0] == 403 and 429 in codes
    # even the right password waits while limited
    assert (await client.post("/auth/reset-data", json={"password": "password123"}, headers=H(user_auth))).status_code == 429


async def test_reset_deletes_this_users_data_only_and_keeps_the_rest(client, user_auth, maker, data_dir):
    other = await second_user(client)
    files_a = await populate(client, maker, user_auth, data_dir)
    files_b = await populate(client, maker, other, data_dir)
    a, b = uid(user_auth), uid(other)
    before_a, before_b = await counts(maker, a), await counts(maker, b)
    assert all(before_a[m.__name__] > 0 for m in DELETED), before_a

    resp = await client.post("/auth/reset-data", json={"password": "password123"}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    after_a = await counts(maker, a)
    for m in DELETED:
        assert after_a[m.__name__] == 0, m.__name__
    for m in KEPT:
        assert after_a[m.__name__] == before_a[m.__name__], m.__name__
    assert after_a["Account"] == before_a["Account"]
    assert await counts(maker, b) == before_b  # another user untouched
    # files: this user's are gone, the other user's remain
    assert not any(p.exists() for p in files_a.values())
    assert all(p.exists() for p in files_b.values())
    # still signed in, accounts and categories usable, balance back to the opening balance
    accts = (await client.get("/accounts", headers=H(user_auth))).json()
    assert any(x["name"] == "HDFC" and Decimal(x["balance"]) == Decimal("1000.00") for x in accts)
    # the second reset changes nothing
    again = await client.post("/auth/reset-data", json={"password": "password123"}, headers=H(user_auth))
    assert again.status_code == 200 and sum(again.json()["deleted"].values()) == 0
    assert await counts(maker, a) == after_a


async def test_reset_models_list_covers_every_table_with_a_user_id(test_engine):
    from app.database import Base

    covered = {m.__tablename__ for m in reset_mod.RESET_MODELS}
    kept = {"users", "accounts", "categories", "tags", "user_secrets", "mail_aliases", "account_senders", "access_requests",
            # account-level, not data: a data reset keeps sign-in devices, emailed links, passkeys and their challenges
            "known_devices", "password_links", "passkeys", "webauthn_challenges"}
    for table in Base.metadata.sorted_tables:
        if "user_id" in table.c and table.name not in kept:
            assert table.name in covered, f"{table.name} has a user_id: reset must delete it or the test must list it as kept"


async def test_worker_task_claimed_before_reset_writes_nothing(client, user_auth, maker, data_dir):
    acct = (await client.post("/accounts", json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1000.00"}, headers=H(user_auth))).json()
    u = uid(user_auth)
    await add_task(maker, u)
    s_w = maker()
    try:
        task = await queue.claim_next(s_w, "worker-A")
        assert task is not None
        assert (await client.post("/auth/reset-data", json={"password": "password123"}, headers=H(user_auth))).status_code == 200
        with pytest.raises(dup.TaskGone):
            await ai_service.process_task(s_w, task, MockProvider())
        await s_w.rollback()
    finally:
        await s_w.close()
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(Transaction))).scalar_one() == 0
        assert (await s.execute(select(func.count()).select_from(AITask))).scalar_one() == 0


async def test_run_once_survives_a_reset_in_the_middle_of_a_task(client, user_auth, maker, data_dir, monkeypatch):
    await client.post("/accounts", json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1000.00"}, headers=H(user_auth))
    u = uid(user_auth)
    task_id = await add_task(maker, u)
    real = ai_service.process_task

    async def reset_then_process(session, task, llm, ocr=None):
        async with maker() as other:
            user = await other.get(User, u)
            await reset_mod.reset_data(other, user)  # the user clicks Reset while the worker holds the task
        return await real(session, task, llm, ocr)

    monkeypatch.setattr("app.ai.worker_main.process_task", reset_then_process)
    assert await run_once(maker, "worker-A", MockProvider()) is True  # no exception, no crash
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(Transaction))).scalar_one() == 0
        assert (await s.execute(select(func.count()).select_from(AITask))).scalar_one() == 0
    assert task_id is not None
    assert await run_once(maker, "worker-A", MockProvider()) is False  # nothing left in the queue


async def test_reset_waits_for_a_worker_that_holds_the_user_lock(client, user_auth, maker, data_dir):
    """The worker takes the user's lock first; a reset started meanwhile waits, then deletes what the worker booked."""
    import asyncio

    await client.post("/accounts", json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "1000.00"}, headers=H(user_auth))
    u = uid(user_auth)
    await add_task(maker, u)
    s_w = maker()
    try:
        task = await queue.claim_next(s_w, "worker-A")
        await dup.lock_task(s_w, task)  # the worker is mid-booking, holding the lock
        reset_call = asyncio.create_task(client.post("/auth/reset-data", json={"password": "password123"}, headers=H(user_auth)))
        await asyncio.sleep(0.5)
        assert not reset_call.done()
        parsed = await ai_service.process_task(s_w, task, MockProvider())
        await queue.complete(s_w, task.id, "worker-A", *parsed)
        resp = await asyncio.wait_for(reset_call, 10)
        assert resp.status_code == 200
    finally:
        await s_w.close()
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(Transaction))).scalar_one() == 0
        assert (await s.execute(select(func.count()).select_from(AITask))).scalar_one() == 0


# ------------------------------------------------------------------ migration through alembic


async def test_migration_0013_gives_an_existing_user_the_defaults_through_alembic(monkeypatch):
    from tests import test_release_prep as rp

    monkeypatch.setattr(rp, "SCRATCH_DB", "paisa_migration_scratch_20")
    db_url = await rp._scratch_db(create=True)
    try:
        assert rp._alembic(db_url, "upgrade", "0011").returncode == 0
        conn = await rp._admin_connect(rp.SCRATCH_DB)
        try:
            user, root, travel = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            await conn.execute("INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1, 'x', 'n', 'INR', 'old1')", user)
            for cid, name, parent, path, level, leaf in [(root, "Expenses", None, "expenses", 0, False), (travel, "Travel", root, "expenses/travel", 1, False)]:
                await conn.execute(
                    "INSERT INTO categories (id, user_id, name, parent_id, path, level, sort_order, is_leaf, is_default) VALUES ($1, $2, $3, $4, $5, $6, 0, $7, true)",
                    cid, user, name, parent, path, level, leaf)
            await conn.execute("INSERT INTO tags (id, user_id, name, color) VALUES (gen_random_uuid(), $1, 'Cash', '#000000')", user)
        finally:
            await conn.close()
        proc = rp._alembic(db_url, "upgrade", "head")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        conn = await rp._admin_connect(rp.SCRATCH_DB)
        try:
            paths = {r["path"] for r in await conn.fetch("SELECT path FROM categories WHERE user_id = $1", user)}
            assert "expenses/travel/cabs-and-auto" in paths and "expenses/family/parents" in paths
            assert "expenses/essentials/fuel" not in paths  # the user has no Essentials group: not recreated
            names = [r["name"] for r in await conn.fetch("SELECT name FROM tags WHERE user_id = $1", user)]
            assert names.count("Cash") == 1 and "cash" not in names and "weekend" in names
            row = await conn.fetchrow("SELECT defaults_version, budgets_auto_at FROM users WHERE id = $1", user)
            assert row["defaults_version"] == 1 and row["budgets_auto_at"] is None
        finally:
            await conn.close()
        assert rp._alembic(db_url, "downgrade", "0011").returncode == 0
        assert rp._alembic(db_url, "upgrade", "head").returncode == 0
    finally:
        await rp._scratch_db(create=False)
