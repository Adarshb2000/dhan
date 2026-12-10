"""Phase 20 review: a mail import never stores after the user reset their data."""

import asyncio

import pytest
from sqlalchemy import func, select

from app.auth import reset as reset_mod
from app.mail import importer
from app.models import InboxMessage, MailImport, User
from tests.test_phase_16_4 import (  # noqa: F401
    mail_dated, mail_on, maker, mbox_bytes, mbox_files, new_user, post_import,
)

pytestmark = pytest.mark.asyncio


async def test_reset_between_messages_stops_the_import_and_stores_nothing_more(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    resp = await post_import(client, u["headers"], mbox_files(mbox_bytes(mail_on, [mail_dated(None) for _ in range(4)])))
    assert resp.status_code == 202
    real = importer._advance
    state = {"n": 0}

    async def advance_then_reset(sess, import_id, position):
        out = await real(sess, import_id, position)
        state["n"] += 1
        if state["n"] == 1:  # the user presses Reset after the first message
            async with maker() as other:
                await reset_mod.reset_data(other, await other.get(User, u["id"]))
        return out

    monkeypatch.setattr(importer, "_advance", advance_then_reset)
    await asyncio.wait_for(importer.run_pending(maker), 30)
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(InboxMessage))).scalar_one() == 0
        assert (await s.execute(select(func.count()).select_from(MailImport))).scalar_one() == 0
    assert not list((mail_on / "mail-imports").rglob("*.mbox"))
