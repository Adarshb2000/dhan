"""Phase 22.6: every Review item says where it came from (mail link, SMS text, statement row, receipt)."""

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, event, select, update

from app.models import (
    AITask, FixedDeposit, InboxMessage, MailAlias, Receipt, StatementImport, Transaction, TransactionEvidence, TransferSuggestion, User,
)
from tests.test_phase_12_1 import mail_on, maker, new_user  # noqa: F401

NOW = datetime(2026, 3, 10, 6, 30, tzinfo=timezone.utc)
SMS = {"sender": "HDFCBK", "body": "Rs 250 debited from a/c XX1234 at SWIGGY", "received_at": "2026-03-10T09:00:00+00:00"}


@pytest.fixture
async def user(client, session):
    return await new_user(client, session)


async def add_task(maker, u, kind, *, raw=None, parsed=None, status="completed"):
    async with maker() as s:
        t = AITask(user_id=u["id"], type=kind, status=status, raw_input=raw, parsed_result=parsed)
        s.add(t)
        await s.commit()
        return t.id


async def add_tx(
    maker, u, source, task_id=None, *, amount="250.00", import_id=None, notes=None, status="pending_review", type="expense", src=None, desc="Swiggy"
):
    async with maker() as s:
        t = Transaction(
            user_id=u["id"], date=NOW, description=desc, total_amount=Decimal(amount), type=type, source_account_id=src,
            status=status, ai_source=source, ai_task_id=task_id, statement_import_id=import_id, notes=notes,
        )
        s.add(t)
        await s.commit()
        return t.id


async def mail_for(maker, u, task_id, key_id=None):
    async with maker() as s:
        alias = (await s.execute(select(MailAlias).where(MailAlias.user_id == u["id"]))).scalars().first()
        if key_id is None:
            key_id = (await s.execute(select(User.mail_key_id).where(User.id == u["id"]))).scalar_one()
        msg = InboxMessage(
            user_id=u["id"], alias_id=alias.id, size_bytes=1, key_id=key_id, kind="mail",
            meta_sealed=b"x", raw_sealed=b"x", ai_task_id=task_id, status="processed",
        )
        s.add(msg)
        await s.commit()
        return msg.id


async def pending(client, u):
    r = await client.get("/review/pending", headers=u["headers"])
    assert r.status_code == 200, r.text
    return r.json()


async def origin_of(client, u, tx_id):
    item = next(i for i in await pending(client, u) if i["id"] == str(tx_id))
    return item["origin"]


async def test_email_transaction_links_its_mail(client, user, maker):
    task = await add_task(maker, user, "email", raw="enc:v1:SECRET-MAIL-TEXT")
    msg = await mail_for(maker, user, task)
    tx = await add_tx(maker, user, "email", task)
    origin = await origin_of(client, user, tx)
    assert origin["kind"] == "mail" and origin["inbox_message_id"] == str(msg) and origin["gone"] is False
    assert "SECRET-MAIL-TEXT" not in json.dumps(await pending(client, user))  # privacy: only a link


async def test_deleted_or_old_key_mail_is_gone(client, user, maker):
    task = await add_task(maker, user, "email")
    msg = await mail_for(maker, user, task)
    tx = await add_tx(maker, user, "email", task)
    async with maker() as s:
        await s.execute(update(InboxMessage).where(InboxMessage.id == msg).values(key_id=uuid.uuid4()))
        await s.commit()
    origin = await origin_of(client, user, tx)
    assert origin["kind"] == "mail" and origin["inbox_message_id"] is None and origin["gone"] is True
    async with maker() as s:
        await s.execute(delete(InboxMessage).where(InboxMessage.id == msg))
        await s.commit()
    origin = await origin_of(client, user, tx)
    assert origin["inbox_message_id"] is None and origin["gone"] is True


async def test_another_users_message_is_never_linked(client, session, user, maker):
    bob = await new_user(client, session, username="bob")
    task = await add_task(maker, user, "email")
    msg = await mail_for(maker, user, task)
    tx = await add_tx(maker, user, "email", task)
    async with maker() as s:
        await s.execute(update(InboxMessage).where(InboxMessage.id == msg).values(user_id=bob["id"]))
        await s.commit()
    origin = await origin_of(client, user, tx)
    assert origin["inbox_message_id"] is None and origin["gone"] is True
    assert str(msg) not in json.dumps(await pending(client, bob))


async def test_sms_shows_the_text_it_still_has(client, user, maker):
    task = await add_task(maker, user, "sms", raw=json.dumps(SMS))
    tx = await add_tx(maker, user, "sms", task)
    origin = await origin_of(client, user, tx)
    assert origin["kind"] == "sms" and origin["sms_text"] == SMS["body"] and origin["sms_sender"] == "HDFCBK"
    assert origin["received_at"].startswith("2026-03-10T09:00:00")


async def test_sms_with_the_text_erased_shows_the_time_only(client, user, maker):
    task = await add_task(maker, user, "sms", raw=None)
    tx = await add_tx(maker, user, "sms", task)
    origin = await origin_of(client, user, tx)
    assert origin["kind"] == "sms" and origin["sms_text"] is None and origin["sms_sender"] is None
    assert origin["received_at"] is not None


async def test_unlinked_sms_item_has_its_source(client, user, maker):
    task = await add_task(maker, user, "sms", raw=json.dumps(SMS), parsed={"unlinked_reason": "no_account_match", "amount": "250"})
    items = await pending(client, user)
    item = next(i for i in items if i["id"] == str(task))
    assert item["kind"] == "unlinked" and item["origin"]["kind"] == "sms" and item["origin"]["sms_text"] == SMS["body"]


async def make_import(client, maker, u, rows, filename="march.xlsx", file_type="xlsx", with_account=False):
    acct = (
        await client.post("/accounts", json={"name": "HDFC", "type": "bank", "last_four_digits": "1234", "opening_balance": "0"}, headers=u["headers"])
    ).json()
    async with maker() as s:
        imp = StatementImport(
            user_id=u["id"], account_id=uuid.UUID(acct["id"]), filename=filename, file_type=file_type, file_sha256=uuid.uuid4().hex + "0" * 32,
            status="applied", cells=[], mapping={}, rows=rows, row_count=len(rows),
        )
        s.add(imp)
        await s.commit()
        return (imp.id, uuid.UUID(acct["id"])) if with_account else imp.id


def row(line, description, amount="250.00", skip=None):
    return {"line": line, "date": "2026-03-10", "description": description, "reference": None, "amount": amount,
            "direction": "debit", "balance": None, "skip": skip}


async def test_statement_row_gets_file_and_row_number(client, user, maker):
    imp = await make_import(client, maker, user, [row(5, "Zomato"), row(6, "Swiggy order"), row(1_000_003, "Swiggy order")])
    tx = await add_tx(maker, user, "statement", import_id=imp, notes="Swiggy order")
    origin = await origin_of(client, user, tx)
    assert origin["kind"] == "statement" and origin["filename"] == "march.xlsx" and origin["statement_line"] == 6
    assert origin["statement_import_id"] == str(imp)


async def test_statement_row_number_is_left_out_when_unsure(client, user, maker):
    imp = await make_import(client, maker, user, [row(5, "Swiggy order"), row(6, "Swiggy order")])  # identical rows
    tx = await add_tx(maker, user, "statement", import_id=imp, notes="Swiggy order")
    origin = await origin_of(client, user, tx)
    assert origin["kind"] == "statement" and origin["filename"] == "march.xlsx" and origin["statement_line"] is None


async def add_receipt(maker, u, task_id, name="bill.jpg"):
    async with maker() as s:
        s.add(Receipt(ai_task_id=task_id, file_path=None, file_type="image", original_filename=name))
        await s.commit()


async def test_uploaded_receipt_shows_its_file(client, user, maker):
    task = await add_task(maker, user, "receipt")
    await add_receipt(maker, user, task)
    tx = await add_tx(maker, user, "receipt", task)
    origin = await origin_of(client, user, tx)
    assert origin["kind"] == "receipt" and origin["filename"] == "bill.jpg" and origin["receipt_task_id"] == str(task)


async def test_receipt_from_a_mail_links_the_mail(client, user, maker):
    receipt = await add_task(maker, user, "receipt")
    await add_receipt(maker, user, receipt, "invoice.pdf")
    mail_task = await add_task(maker, user, "email", parsed={"receipt_task_ids": [str(receipt)]})
    msg = await mail_for(maker, user, mail_task)
    tx = await add_tx(maker, user, "receipt", receipt)
    origin = await origin_of(client, user, tx)
    assert origin["kind"] == "mail" and origin["inbox_message_id"] == str(msg) and origin["filename"] == "invoice.pdf"
    assert origin["receipt_task_id"] == str(receipt)


async def test_manual_has_a_manual_source(client, user, maker):
    tx = await add_tx(maker, user, "manual")
    assert (await origin_of(client, user, tx))["kind"] == "manual"


async def test_auto_added_and_auto_merged_carry_a_source(client, user, maker):
    task = await add_task(maker, user, "sms", raw=json.dumps(SMS), parsed={"trusted_sender": True, "trusted_reason": "r"})
    await add_tx(maker, user, "sms", task, status="confirmed")
    added = (await client.get("/review/auto-added", headers=user["headers"])).json()
    assert added[0]["origin"]["kind"] == "sms" and added[0]["origin"]["sms_text"] == SMS["body"]

    receipt = await add_task(
        maker, user, "receipt",
        parsed={"merge": {"merged": True, "auto": True, "merged_at": datetime.now(timezone.utc).isoformat()}},
    )
    await add_receipt(maker, user, receipt, "r.jpg")
    merged = (await client.get("/review/auto-merged", headers=user["headers"])).json()
    assert merged[0]["origin"]["kind"] == "receipt" and merged[0]["origin"]["filename"] == "r.jpg"


async def test_query_count_does_not_grow_with_items(client, user, maker, test_engine):
    async def count_for() -> int:
        n = 0

        def bump(*args, **kwargs):
            nonlocal n
            n += 1

        event.listen(test_engine.sync_engine, "before_cursor_execute", bump)
        try:
            await pending(client, user)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", bump)
        return n

    async def one(i):
        mail = await add_task(maker, user, "email")
        await mail_for(maker, user, mail)
        await add_tx(maker, user, "email", mail, amount=f"{10 + i}.00")
        sms = await add_task(maker, user, "sms", raw=json.dumps(SMS))
        await add_tx(maker, user, "sms", sms, amount=f"{20 + i}.00")
        receipt = await add_task(maker, user, "receipt")
        await add_receipt(maker, user, receipt)
        await add_tx(maker, user, "receipt", receipt, amount=f"{30 + i}.00")

    await one(0)
    few = await count_for()
    for i in range(1, 5):
        await one(i)
    assert len(await pending(client, user)) == 15
    assert await count_for() <= few


async def test_pdf_row_has_no_row_number_only_a_page(client, user, maker):
    # a PDF's rows are numbered across a grid of all pages: "row 5" is not a place in the file
    grid = await make_import(client, maker, user, [row(5, "Swiggy order")], filename="m.pdf", file_type="pdf")
    tx = await add_tx(maker, user, "statement", import_id=grid, notes="Swiggy order")
    origin = await origin_of(client, user, tx)
    assert origin["filename"] == "m.pdf" and origin["statement_line"] is None and origin["statement_page"] is None
    paged = await make_import(client, maker, user, [{**row(2_030_001, "Uber ride"), "page": 3}], filename="p.pdf", file_type="pdf")
    tx2 = await add_tx(maker, user, "statement", import_id=paged, notes="Uber ride", desc="Uber")
    origin = await origin_of(client, user, tx2)
    assert origin["statement_line"] is None and origin["statement_page"] == 3


async def test_huge_import_gets_no_row_number(client, user, maker):
    rows = [row(i, f"Line {i}", amount="1.00", skip="Totals line") for i in range(2, 5003)] + [row(9, "Swiggy order")]
    imp = await make_import(client, maker, user, rows)
    tx = await add_tx(maker, user, "statement", import_id=imp, notes="Swiggy order")
    assert (await origin_of(client, user, tx))["statement_line"] is None


async def test_row_lookup_never_loads_the_rows_json_and_is_fast(client, user, maker, test_engine):
    import time

    for n in range(3):
        rows = [row(i, f"Narration {i}", amount=f"{i}.00") for i in range(2, 5000)]
        imp = await make_import(client, maker, user, rows, filename=f"f{n}.xlsx")
        for k in range(20):
            await add_tx(maker, user, "statement", import_id=imp, notes=f"Narration {100 + k}", amount=f"{100 + k}.00")
    seen = []

    def grab(conn, cursor, statement, *args):
        seen.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", grab)
    try:
        started = time.monotonic()
        items = await pending(client, user)
        took = time.monotonic() - started
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", grab)
    assert len(items) == 60
    assert all(i["origin"]["statement_line"] == int(Decimal(i["amount"])) for i in items)
    assert not any("statement_imports.rows" in st for st in seen)  # the rows column is never selected whole
    assert took < 3.0


async def test_transfer_leg_with_a_source_account_is_a_debit(client, user, maker):
    imp, acct = await make_import(client, maker, user, [row(7, "Self transfer")], with_account=True)
    tx = await add_tx(maker, user, "statement", import_id=imp, notes="Self transfer", type="transfer", src=acct, desc="Self")
    async with maker() as s:
        await s.execute(update(Transaction).where(Transaction.id == tx).values(pair_snapshot={"one_sided": True}))
        s.add(TransferSuggestion(user_id=user["id"], tx_id=tx, other_id=None, rule="card_pick", reason="r"))
        await s.commit()
    item = next(i for i in await pending(client, user) if i["id"] == str(tx))
    assert item["transfer"]["this"]["origin"]["statement_line"] == 7


async def test_statement_whose_import_was_deleted_has_no_file(client, user, maker):
    tx = await add_tx(maker, user, "statement", import_id=None)
    origin = await origin_of(client, user, tx)
    assert origin["kind"] == "statement" and origin["filename"] is None and origin["statement_line"] is None


async def flag_duplicate(maker, u, tx, other):
    async with maker() as s:
        s.add(TransactionEvidence(
            user_id=u["id"], transaction_id=tx, kind="sms", link="primary", amount=Decimal("250.00"), currency="INR",
            direction="debit", occurred_at=NOW, possible_of=other, possible_reason="Same amount",
        ))
        await s.commit()


async def test_duplicate_sides_each_carry_their_own_source(client, user, maker):
    sms = await add_task(maker, user, "sms", raw=json.dumps(SMS))
    mail_task = await add_task(maker, user, "email")
    msg = await mail_for(maker, user, mail_task)
    this = await add_tx(maker, user, "sms", sms)
    other = await add_tx(maker, user, "email", mail_task, status="confirmed")
    await flag_duplicate(maker, user, this, other)
    item = next(i for i in await pending(client, user) if i["id"] == str(this))
    assert item["kind"] == "possible_duplicate"
    assert item["duplicate"]["this"]["origin"]["kind"] == "sms"
    assert item["duplicate"]["other"]["origin"]["kind"] == "mail"
    assert item["duplicate"]["other"]["origin"]["inbox_message_id"] == str(msg)


async def test_transfer_sides_each_carry_their_own_source(client, user, maker):
    sms = await add_task(maker, user, "sms", raw=json.dumps(SMS))
    mail_task = await add_task(maker, user, "email")
    msg = await mail_for(maker, user, mail_task)
    this = await add_tx(maker, user, "sms", sms)
    other = await add_tx(maker, user, "email", mail_task, type="income", status="confirmed", desc="Credit")
    async with maker() as s:
        s.add(TransferSuggestion(user_id=user["id"], tx_id=this, other_id=other, rule="equal_amount", reason="same"))
        await s.commit()
    item = next(i for i in await pending(client, user) if i["id"] == str(this))
    assert item["kind"] == "possible_transfer"
    assert item["transfer"]["this"]["origin"]["kind"] == "sms"
    assert item["transfer"]["other"]["origin"]["inbox_message_id"] == str(msg)


async def test_fixed_deposit_card_has_its_advice_source(client, user, maker):
    mail_task = await add_task(maker, user, "email")
    msg = await mail_for(maker, user, mail_task)
    async with maker() as s:
        s.add(FixedDeposit(user_id=user["id"], status="review", principal=Decimal("10000"), advice_task_id=mail_task, review_reason="check"))
        await s.commit()
    item = next(i for i in await pending(client, user) if i["kind"] == "fixed_deposit")
    assert item["origin"]["kind"] == "mail" and item["origin"]["inbox_message_id"] == str(msg)


async def test_query_count_stays_flat_with_pairs(client, user, maker, test_engine):
    async def count_for() -> int:
        n = 0

        def bump(conn, cursor, statement, *args):
            nonlocal n
            if "inbox_messages" in statement or "statement_imports" in statement or "FROM transactions" in statement:
                n += 1  # the source lookups and the fetches they need (the older per-pair checks are not counted)

        event.listen(test_engine.sync_engine, "before_cursor_execute", bump)
        try:
            await pending(client, user)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", bump)
        return n

    async def pair(i):
        sms = await add_task(maker, user, "sms", raw=json.dumps(SMS))
        mail_task = await add_task(maker, user, "email")
        await mail_for(maker, user, mail_task)
        this = await add_tx(maker, user, "sms", sms, amount=f"{40 + i}.00")
        other = await add_tx(maker, user, "email", mail_task, amount=f"{40 + i}.00", status="confirmed")
        await flag_duplicate(maker, user, this, other)

    await pair(0)
    one = await count_for()
    for i in range(1, 5):
        await pair(i)
    assert await count_for() <= one
