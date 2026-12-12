"""Phase 22.13: emoji icons, Sources that open, why a category, subscription keywords."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import text

from app.ai.llm.mock_provider import MockProvider
from app.ai.merchant_rules import rule_category
from app.ai.worker_main import run_once
from app.icons import clean_icon
from app.models import Receipt, StatementImport, TransactionEvidence
from tests import test_release_prep as rp
from tests.test_phase_12_1 import mail_on, new_user  # noqa: F401
from tests.test_phase_22_6 import add_task as add_task22, add_tx, mail_for
from tests.test_ai_worker import HDFC_DEBIT, add_task, all_txns, reload_task  # noqa: F401
from tests.test_review import (  # noqa: F401
    GROC, H, OTHER, TODAY, acct, add_pending, leaf, maker, make_tx, post, register_other, uid, when,
)

# ------------------------------------------------------------------ emoji validation


@pytest.mark.parametrize(
    "value",
    ["😀", "💳", "❤️", "❤", "👍🏽", "👨‍👩‍👧‍👦", "🧑‍💻", "🇮🇳", "1️⃣", "🏴\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f"],
)
def test_one_emoji_is_accepted(value):
    assert clean_icon(value) == value


@pytest.mark.parametrize("value", ["a", "12", "abc😀", "😀a", "😀😀", "🇮", "🏽", "1", "#", "‍", "<b>", "😀 😀", "x" * 40])
def test_text_and_more_than_one_emoji_are_refused(value):
    with pytest.raises(ValueError):
        clean_icon(value)


def test_empty_means_no_icon():
    assert clean_icon("") is None and clean_icon("  ") is None and clean_icon(None) is None
    assert clean_icon(" 😀 ") == "😀"


# ------------------------------------------------------------------ icons over the API


async def test_account_icon_saved_returned_and_text_refused(client, user_auth, acct):
    h = user_auth["headers"]
    resp = await client.put(f"/accounts/{acct['id']}", json={"icon": "🏦"}, headers=h)
    assert resp.status_code == 200 and resp.json()["icon"] == "🏦"
    assert (await client.get(f"/accounts/{acct['id']}", headers=h)).json()["icon"] == "🏦"
    assert (await client.put(f"/accounts/{acct['id']}", json={"icon": "bank"}, headers=h)).status_code == 422
    assert (await client.put(f"/accounts/{acct['id']}", json={"icon": "😀😀"}, headers=h)).status_code == 422
    cleared = await client.put(f"/accounts/{acct['id']}", json={"icon": ""}, headers=h)
    assert cleared.status_code == 200 and cleared.json()["icon"] is None
    made = await client.post("/accounts", json={"name": "Wallet", "type": "wallet", "icon": "👛"}, headers=h)
    assert made.status_code == 201 and made.json()["icon"] == "👛"
    assert (await client.post("/accounts", json={"name": "Bad", "type": "wallet", "icon": "hi"}, headers=h)).status_code == 422


async def test_category_icon_in_tree_list_and_aggregated(client, user_auth):
    h = user_auth["headers"]
    cid = await leaf(client, user_auth, GROC)
    resp = await client.put(f"/categories/{cid}", json={"icon": "🛒"}, headers=h)
    assert resp.status_code == 200 and resp.json()["icon"] == "🛒"
    assert (await client.put(f"/categories/{cid}", json={"icon": "cart"}, headers=h)).status_code == 422
    made = await client.post("/categories", json={"name": "Pets", "icon": "🐶"}, headers=h)
    assert made.status_code == 201 and made.json()["icon"] == "🐶"
    flat = {c["path"]: c for c in (await client.get("/categories", headers=h)).json()}
    assert flat[GROC]["icon"] == "🛒"

    def walk(nodes):
        for n in nodes:
            yield n
            yield from walk(n["children"])

    for url in ("/categories/tree", "/categories/tree/aggregated"):
        nodes = {n["path"]: n for n in walk((await client.get(url, headers=h)).json())}
        assert nodes[GROC]["icon"] == "🛒" and nodes["pets"]["icon"] == "🐶"
    # renaming does not touch the icon; an update that omits it keeps it; null clears it
    await client.put(f"/categories/{cid}", json={"name": "Food shop"}, headers=h)
    assert next(c for c in (await client.get("/categories", headers=h)).json() if c["id"] == cid)["icon"] == "🛒"
    await client.put(f"/categories/{cid}", json={"icon": None}, headers=h)
    assert next(c for c in (await client.get("/categories", headers=h)).json() if c["id"] == cid)["icon"] is None


async def test_tag_icon_saved_and_returned(client, user_auth):
    h = user_auth["headers"]
    made = await client.post("/tags", json={"name": "Trip", "color": "#112233", "icon": "✈️"}, headers=h)
    assert made.status_code == 201 and made.json()["icon"] == "✈️"
    assert (await client.post("/tags", json={"name": "Bad", "color": "#112233", "icon": "plane"}, headers=h)).status_code == 422
    upd = await client.put(f"/tags/{made.json()['id']}", json={"icon": "🏖️"}, headers=h)
    assert upd.status_code == 200 and upd.json()["icon"] == "🏖️"
    assert next(t for t in (await client.get("/tags", headers=h)).json() if t["name"] == "Trip")["icon"] == "🏖️"
    assert (await client.put(f"/tags/{made.json()['id']}", json={"color": "#445566"}, headers=h)).json()["icon"] == "🏖️"


async def test_category_icon_on_transaction_list_and_detail(client, user_auth, acct):
    h = user_auth["headers"]
    cid = await leaf(client, user_auth, GROC)
    await client.put(f"/categories/{cid}", json={"icon": "🛒"}, headers=h)
    tx_id = await make_tx(client, user_auth, acct)
    detail = (await client.get(f"/transactions/{tx_id}", headers=h)).json()
    assert detail["category_icon"] == "🛒" and detail["components"][0]["category_icon"] == "🛒"
    page = (await client.get("/transactions", headers=h)).json()
    assert [i["category_icon"] for i in page["items"] if i["id"] == tx_id] == ["🛒"]


# ------------------------------------------------------------------ migration 0021


async def test_migration_0021_adds_columns_and_round_trips(monkeypatch):
    monkeypatch.setattr(rp, "SCRATCH_DB", "paisa_migration_scratch_r2213")
    db = await rp._scratch_db(create=True)
    try:
        p = rp._alembic(db, "upgrade", "0020"); assert p.returncode == 0, p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        u, b, t1, cat = (uuid.uuid4() for _ in range(4))
        await c.execute("INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1,'x','n','INR','u1')", u)
        await c.execute("INSERT INTO accounts (id,user_id,name,type,currency,opening_balance,icon,is_active) VALUES ($1,$2,'A','bank','INR',0,'old words',true)", b, u)
        await c.execute("INSERT INTO transactions (id,user_id,date,description,total_amount,currency,exchange_rate,type,source_account_id,status,ai_source) VALUES ($1,$2,now(),'X',5,'INR',1,'expense',$3,'confirmed','sms')", t1, u, b)
        await c.execute("INSERT INTO categories (id,user_id,name,path,level,sort_order,is_leaf,is_default) VALUES ($1,$2,'C','c',0,0,true,false)", cat, u)
        await c.close()
        p = rp._alembic(db, "upgrade", "head"); assert p.returncode == 0, p.stderr
        p = rp._alembic(db, "check"); assert p.returncode == 0, p.stdout + p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        assert await c.fetchval("SELECT category_source FROM transactions WHERE id=$1", t1) is None
        assert await c.fetchval("SELECT icon FROM categories WHERE id=$1", cat) is None
        assert await c.fetchval("SELECT icon FROM accounts WHERE id=$1", b) == "old words"  # kept as it was
        await c.execute("UPDATE transactions SET category_source='rule' WHERE id=$1", t1)
        with pytest.raises(Exception):
            await c.execute("UPDATE transactions SET category_source='guess' WHERE id=$1", t1)
        await c.close()
        p = rp._alembic(db, "downgrade", "0020"); assert p.returncode == 0, p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        assert await c.fetchval("SELECT count(*) FROM information_schema.columns WHERE table_name='tags' AND column_name='icon'") == 0
        assert await c.fetchval("SELECT count(*) FROM information_schema.columns WHERE table_name='transactions' AND column_name='category_source'") == 0
        assert await c.fetchval("SELECT count(*) FROM transactions") == 1
        await c.close()
        p = rp._alembic(db, "upgrade", "head"); assert p.returncode == 0, p.stderr
        p = rp._alembic(db, "downgrade", "base"); assert p.returncode == 0, p.stderr
    finally:
        await rp._scratch_db(create=False)


# ------------------------------------------------------------------ Sources rows carry origin


@pytest.fixture
async def user(client, session):
    return await new_user(client, session)


async def _evidence(maker, u, tx_id, kind, **fields):
    async with maker() as s:
        s.add(
            TransactionEvidence(
                user_id=u["id"], transaction_id=tx_id, kind=kind, amount=D("250.00"), currency="INR",
                direction="debit", occurred_at=datetime.now(timezone.utc) + timedelta(seconds=len(fields)), **fields,
            )
        )
        await s.commit()


async def test_evidence_rows_carry_where_they_came_from(client, maker, mail_on, user):
    u = user
    tx_id = await add_tx(maker, u, "sms")
    sms_task = await add_task22(maker, u, "sms", raw=json.dumps({"sender": "HDFCBK", "body": "Rs.250 debited", "received_at": "2025-12-05T10:00:00+00:00"}))
    mail_task = await add_task22(maker, u, "email")
    locked_task = await add_task22(maker, u, "email")
    receipt_task = await add_task22(maker, u, "receipt")
    message_id = await mail_for(maker, u, mail_task)
    await mail_for(maker, u, locked_task, key_id=uuid.uuid4())  # sealed to an old key
    async with maker() as s:
        s.add(Receipt(ai_task_id=receipt_task, file_path="/nope", file_type="image", original_filename="bill.jpg"))
        acct_id = uuid.uuid4()
        await s.execute(
            text("INSERT INTO accounts (id,user_id,name,type,currency,opening_balance,is_active) VALUES (:a,:u,'A','bank','INR',0,true)"),
            {"a": acct_id, "u": u["id"]},
        )
        imp = StatementImport(
            user_id=u["id"], account_id=acct_id, filename="dec.csv", file_type="csv", file_sha256="a" * 64, cells=[], mapping={}, rows=[],
        )
        s.add(imp)
        await s.commit()
        import_id = imp.id
    await _evidence(maker, u, tx_id, "sms", task_id=sms_task)
    await _evidence(maker, u, tx_id, "email", task_id=mail_task)
    await _evidence(maker, u, tx_id, "email", task_id=locked_task)
    await _evidence(maker, u, tx_id, "receipt", task_id=receipt_task)
    await _evidence(maker, u, tx_id, "statement_row", statement_import_id=import_id)
    await _evidence(maker, u, tx_id, "sms")  # its task is gone
    await _evidence(maker, u, tx_id, "statement_row")  # its import is gone

    rows = (await client.get(f"/review/duplicates/evidence/{tx_id}", headers=u["headers"])).json()
    by = {}
    for r in rows:
        by.setdefault(r["kind"], []).append(r["origin"])
    sms_origin = next(o for o in by["sms"] if not o["gone"])
    assert sms_origin["kind"] == "sms" and sms_origin["sms_text"] == "Rs.250 debited" and sms_origin["sms_sender"] == "HDFCBK"
    assert next(o for o in by["sms"] if o["gone"])["kind"] == "sms"
    opens = next(o for o in by["email"] if not o["gone"])
    assert opens["kind"] == "mail" and opens["inbox_message_id"] == str(message_id)
    locked = next(o for o in by["email"] if o["gone"])
    assert locked["kind"] == "mail" and locked["inbox_message_id"] is None
    receipt = by["receipt"][0]
    assert receipt["kind"] == "receipt" and receipt["receipt_task_id"] == str(receipt_task) and receipt["filename"] == "bill.jpg"
    stmt = next(o for o in by["statement_row"] if not o["gone"])
    assert stmt["kind"] == "statement" and stmt["statement_import_id"] == str(import_id) and stmt["filename"] == "dec.csv"
    assert next(o for o in by["statement_row"] if o["gone"])["kind"] == "statement"


async def test_evidence_origin_is_owner_scoped(client, session, maker, mail_on, user):
    tx_id = await add_tx(maker, user, "sms")
    task = await add_task22(maker, user, "sms", raw=json.dumps({"sender": "S", "body": "secret words"}))
    await _evidence(maker, user, tx_id, "sms", task_id=task)
    other = await new_user(client, session, username="bob")
    assert (await client.get(f"/review/duplicates/evidence/{tx_id}", headers=other["headers"])).json() == []
    mine = (await client.get(f"/review/duplicates/evidence/{tx_id}", headers=user["headers"])).json()
    assert mine[0]["origin"]["sms_text"] == "secret words"


# ------------------------------------------------------------------ category source


async def _run_sms(maker, user_auth, body, llm=None):
    await add_task(maker, uid(user_auth), body=body)
    assert await run_once(maker, "w1", llm or MockProvider()) is True
    return await all_txns(maker)


def _debit(merchant: str) -> str:
    return f"Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA {merchant} (UPI Ref No 1)"


async def test_rule_read_records_rule(maker, user_auth, acct):
    (tx,) = await _run_sms(maker, user_auth, _debit("swiggy@icici"))
    assert tx.category_source == "rule"
    assert (await reload_task(maker, tx.ai_task_id)).parsed_result["category_source"] == "rule"


async def test_youtube_and_other_subscription_words_map_to_subscriptions(client, user_auth):
    h = user_auth["headers"]
    paths = {c["path"] for c in (await client.get("/categories", headers=h)).json()}
    subs = "expenses/lifestyle/subscriptions"
    assert subs in paths
    leaves = {p: 1 for p in paths}
    for word in ("Youtube", "YouTube Google", "NETFLIX.COM", "Spotify India", "Prime Video", "Hotstar", "apple.com/bill", "Google Play", "GOOGLE PLAY STORE"):
        assert rule_category(leaves, word) == subs, word


async def test_history_read_records_history(client, maker, user_auth, acct):
    h = user_auth["headers"]
    cid = await leaf(client, user_auth, GROC)
    resp = await client.post(
        "/transactions",
        json={"date": when(), "description": "Corner Shop", "total_amount": "50.00", "type": "expense",
              "source_account_id": acct["id"], "components": [{"category_id": cid, "amount": "50.00"}]},
        headers=h,
    )
    assert resp.status_code == 201 and resp.json()["category_source"] == "manual"
    txs = await _run_sms(maker, user_auth, _debit("corner shop@upi"))
    read = next(t for t in txs if t.ai_source == "sms")
    assert read.category_source == "history"


async def test_model_pick_and_abstain_and_fallback(maker, user_auth, acct):
    llm = MockProvider({
        "Allowed groups": {"group": "Lifestyle"},
        "Allowed category paths": {"category": "expenses/lifestyle/clothing-and-accessories"},
    })
    (tx,) = await _run_sms(maker, user_auth, _debit("zork stores@upi"), llm)
    assert tx.category_source == "llm"
    none = MockProvider({"Allowed groups": {"group": "none"}})
    txs = await _run_sms(maker, user_auth, _debit("quux traders@upi"), none)
    assert next(t for t in txs if "quux" in t.description).category_source == "llm_abstain"
    broken = MockProvider({"Allowed groups": "not json"})
    txs = await _run_sms(maker, user_auth, _debit("blorp inc@upi"), broken)
    assert next(t for t in txs if "blorp" in t.description).category_source == "fallback"


async def test_user_edit_of_components_is_manual_and_it_teaches_history(client, maker, user_auth, acct):
    h = user_auth["headers"]
    # a read the model filed under Other; the user moves it in Review
    (tx,) = await _run_sms(maker, user_auth, _debit("blorp inc@upi"), MockProvider({"Allowed groups": "not json"}))
    assert tx.category_source == "fallback"
    groc = await leaf(client, user_auth, GROC)
    resp = await client.put(f"/transactions/{tx.id}", json={"components": [{"category_id": groc, "amount": "250.00"}]}, headers=h)
    assert resp.status_code == 200 and resp.json()["category_source"] == "manual"
    assert (await client.get(f"/transactions/{tx.id}", headers=h)).json()["category_source"] == "manual"
    # the next read of the same merchant follows the user's choice
    await add_task(maker, uid(user_auth), body=_debit("blorp inc@upi").replace("Ref No 1", "Ref No 2"))
    await run_once(maker, "w1", MockProvider())
    again = [t for t in await all_txns(maker) if t.id != tx.id]
    assert again and again[0].category_source == "history"


async def test_review_edit_and_approve_with_components_is_manual(client, maker, user_auth, acct):
    h = user_auth["headers"]
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    groc = await leaf(client, user_auth, GROC)
    resp = await client.post(
        f"/review/transactions/{tx_id}/edit",
        json={"components": [{"category_id": groc, "amount": "250.00"}]},
        headers=h,
    )
    assert resp.status_code == 200, resp.text
    assert (await client.get(f"/transactions/{tx_id}", headers=h)).json()["category_source"] == "manual"


async def test_unchanged_review_edit_keeps_the_original_source(client, maker, user_auth, acct):
    h = user_auth["headers"]
    tx_id, _ = await add_pending(client, user_auth, maker, acct)
    async with maker() as s:
        await s.execute(text("UPDATE transactions SET category_source='llm' WHERE id=:i"), {"i": tx_id})
        await s.commit()
    other = await leaf(client, user_auth, OTHER)
    resp = await client.post(
        f"/review/transactions/{tx_id}/edit", json={"components": [{"category_id": other, "amount": "250.00"}]}, headers=h
    )
    assert resp.status_code == 200, resp.text
    assert (await client.get(f"/transactions/{tx_id}", headers=h)).json()["category_source"] == "llm"


async def test_statement_rows_record_rule_history_or_fallback(session, user_auth):
    from app.statements.service import _categories

    rows = [
        {"line": 1, "direction": "debit", "description": "UPI-NETFLIX-netflix@icici-1"},
        {"line": 2, "direction": "debit", "description": "UPI-ZZZ UNKNOWN SHOP-zzz@upi-2"},
        {"line": 3, "direction": "credit", "description": "SALARY FOR DEC"},
        {"line": 4, "direction": "credit", "description": "random credit"},
    ]
    chosen, income_default, expense_default, sources = await _categories(session, uid(user_auth), rows)
    assert sources == {1: "rule", 2: "fallback", 3: "rule", 4: "fallback"}
    assert chosen[2] == expense_default and chosen[4] == income_default


# ------------------------------------------------------------------ review fixes


async def test_unmerge_restores_the_source_from_before_the_merge(client, user_auth, acct, maker):
    from tests.test_review import _MAKER, auto_merged_fixture, get_tx

    _MAKER["m"] = maker  # test_review's autouse binding does not run in this module
    tx, task = await auto_merged_fixture(client, user_auth, acct, maker)  # make_tx: booked by hand -> manual
    assert (await get_tx(maker, tx)).category_source == "receipt"
    assert (await post(client, user_auth, f"/review/tasks/{task}/unmerge")).status_code == 200
    assert (await get_tx(maker, tx)).category_source == "manual"


async def test_new_amount_alone_keeps_the_source_and_a_transfer_has_none(client, maker, user_auth, acct):
    h = user_auth["headers"]
    (tx,) = await _run_sms(maker, user_auth, _debit("swiggy@icici"))
    assert tx.category_source == "rule"
    cat = (await client.get(f"/transactions/{tx.id}", headers=h)).json()["components"][0]["category_id"]
    resp = await client.put(
        f"/transactions/{tx.id}", json={"total_amount": "300.00", "components": [{"category_id": cat, "amount": "300.00"}]}, headers=h
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["category_source"] == "rule"
    two = [{"category_id": cat, "amount": "100.00"}, {"category_id": await leaf(client, user_auth, GROC), "amount": "200.00"}]
    assert (await client.put(f"/transactions/{tx.id}", json={"components": two}, headers=h)).json()["category_source"] == "manual"
    other = await client.post("/accounts", json={"name": "Second", "type": "bank"}, headers=h)
    moved = await client.put(
        f"/transactions/{tx.id}",
        json={"type": "transfer", "destination_account_id": other.json()["id"], "components": []},
        headers=h,
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["category_source"] is None


async def test_a_user_fix_outranks_a_newer_model_read_in_history(client, maker, user_auth, acct):
    h = user_auth["headers"]
    groc = await leaf(client, user_auth, GROC)
    broken = MockProvider({"Allowed groups": "not json"})
    (first,) = await _run_sms(maker, user_auth, _debit("blorp inc@upi"), broken)
    txs = await _run_sms(maker, user_auth, _debit("blorp inc@upi").replace("Ref No 1", "Ref No 2").replace("05-12-25", "06-12-25"), broken)
    second = next(t for t in txs if t.id != first.id)
    async with maker() as s:  # both confirmed; the newer one stays under Other
        await s.execute(text("UPDATE transactions SET status='confirmed'"))
        await s.commit()
    other = await leaf(client, user_auth, OTHER)
    assert (await client.get(f"/transactions/{second.id}", headers=h)).json()["components"][0]["category_id"] == other
    # the user moves the OLDER read; a newer model read of the same merchant exists
    resp = await client.put(f"/transactions/{first.id}", json={"components": [{"category_id": groc, "amount": "250.00"}]}, headers=h)
    assert resp.status_code == 200 and resp.json()["category_source"] == "manual"
    async with maker() as s:  # a newer AI row with a real (wrong) category, not the fallback
        await s.execute(
            text("UPDATE transaction_components SET category_id=:c WHERE transaction_id=:t"),
            {"c": await leaf(client, user_auth, "expenses/lifestyle/subscriptions"), "t": second.id},
        )
        await s.commit()
    await add_task(maker, uid(user_auth), body=_debit("blorp inc@upi").replace("Ref No 1", "Ref No 3").replace("05-12-25", "07-12-25"))
    await run_once(maker, "w1", broken)
    third = [t for t in await all_txns(maker) if t.id not in (first.id, second.id)]
    assert third and third[0].category_source == "history"
    assert (await client.get(f"/transactions/{third[0].id}", headers=h)).json()["components"][0]["category_id"] == groc
