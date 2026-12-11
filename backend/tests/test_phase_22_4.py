"""Phase 22.4: a locked PDF that came with a mail carries the id of that Inbox message."""

import uuid

import pytest
from sqlalchemy import delete, event, select, update

from app.models import AITask, InboxMessage, MailAlias, User
from tests.pdf_fixtures import encrypt
from tests.test_phase_12_1 import mail_on, maker, new_user  # noqa: F401
from tests.test_phase_13_3 import PAN, ZERODHA_STATEMENT, build_pdf, email, listing, locked_receipt, shim


@pytest.fixture
async def user(client, session):
    return await new_user(client, session)


async def mail_for(maker, u, task_id, key_id=None):
    """An Inbox message (sealed bytes are placeholders) that the given email task was made from."""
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


async def chain_receipt(maker, u, receipt_task_id):
    async with maker() as s:
        t = AITask(user_id=u["id"], type="email", status="completed", raw_input=None,
                   parsed_result={"receipt_task_ids": [str(receipt_task_id)]})
        s.add(t)
        await s.commit()
        return t.id


def by_kind(items, kind):
    return next(i for i in items if i["kind"] == kind)


async def test_receipt_from_a_mail_lists_its_message(client, user, maker, mail_on):
    tid = await locked_receipt(maker, user, mail_on)
    msg = await mail_for(maker, user, await chain_receipt(maker, user, tid))
    item = by_kind(await listing(client, user), "receipt")
    assert item["source"] == "mail" and item["inbox_message_id"] == str(msg)


async def test_email_statement_lists_its_message(client, user, maker, mail_on):
    task = await email(maker, shim(user), mail_on, "Your holdings statement", pdf=encrypt(build_pdf(ZERODHA_STATEMENT), PAN))
    msg = await mail_for(maker, user, task.id)
    item = by_kind(await listing(client, user), "statement")
    assert item["source"] == "mail" and item["inbox_message_id"] == str(msg)


async def test_upload_has_no_message(client, user, maker, mail_on):
    await locked_receipt(maker, user, mail_on)
    item = by_kind(await listing(client, user), "receipt")
    assert item["source"] == "upload" and item["inbox_message_id"] is None


async def test_deleted_message_gives_null_but_stays_a_mail_item(client, user, maker, mail_on):
    tid = await locked_receipt(maker, user, mail_on)
    msg = await mail_for(maker, user, await chain_receipt(maker, user, tid))
    async with maker() as s:
        await s.execute(delete(InboxMessage).where(InboxMessage.id == msg))
        await s.commit()
    item = by_kind(await listing(client, user), "receipt")
    assert item["source"] == "mail" and item["inbox_message_id"] is None


async def test_message_sealed_to_an_old_key_gives_null(client, user, maker, mail_on):
    tid = await locked_receipt(maker, user, mail_on)
    await mail_for(maker, user, await chain_receipt(maker, user, tid), key_id=uuid.uuid4())
    item = by_kind(await listing(client, user), "receipt")
    assert item["source"] == "mail" and item["inbox_message_id"] is None


async def test_another_users_message_is_never_returned(client, session, user, maker, mail_on):
    bob = await new_user(client, session, username="bob")
    tid = await locked_receipt(maker, user, mail_on)
    msg = await mail_for(maker, user, await chain_receipt(maker, user, tid))
    async with maker() as s:  # the message row now belongs to bob: alice's list must not point at it
        await s.execute(update(InboxMessage).where(InboxMessage.id == msg).values(user_id=bob["id"]))
        await s.commit()
    item = by_kind(await listing(client, user), "receipt")
    assert item["inbox_message_id"] is None
    assert str(msg) not in str(await listing(client, bob))


async def test_query_count_does_not_grow_with_items(client, user, maker, mail_on, test_engine):
    async def count_for() -> int:
        n = 0

        def bump(*args, **kwargs):
            nonlocal n
            n += 1

        event.listen(test_engine.sync_engine, "before_cursor_execute", bump)
        try:
            await listing(client, user)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", bump)
        return n

    t1 = await locked_receipt(maker, user, mail_on, name="a.pdf")
    await mail_for(maker, user, await chain_receipt(maker, user, t1))
    one = await count_for()
    for i in range(4):
        t = await locked_receipt(maker, user, mail_on, name=f"b{i}.pdf")
        await mail_for(maker, user, await chain_receipt(maker, user, t))
    task = await email(maker, shim(user), mail_on, "Your holdings statement", pdf=encrypt(build_pdf(ZERODHA_STATEMENT), PAN))
    await mail_for(maker, user, task.id)
    assert len(await listing(client, user)) == 6
    assert await count_for() <= one
