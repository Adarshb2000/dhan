"""Which Inbox message a document came from: the one shared lookup (locked PDFs, Review). Only ids, never mail text.

A mail stays sealed: a link is the most anything outside the Inbox gets. A message sealed to an old mail key (the
user's password was reset) or deleted gives None, which callers show as "gone"."""

import uuid
from collections.abc import Iterable

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AITask, InboxMessage, User


async def inbox_links(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    mail_task_ids: Iterable[uuid.UUID] = (),
    receipt_task_ids: Iterable[uuid.UUID] = (),
    import_ids: Iterable[uuid.UUID] = (),
) -> dict[str, uuid.UUID | None]:
    """{id: Inbox message id, or None when that message is gone or sealed to an old mail key}.

    ``mail_task_ids`` are email tasks (their own message); ``receipt_task_ids`` and ``import_ids`` are documents a
    mail chained (its ``receipt_task_ids`` / ``holding_import_ids``). An id appears in the result only when it came
    from a mail (every ``mail_task_ids`` entry does). At most three queries for any number of items, scoped to the user."""
    mail_ids = [str(i) for i in mail_task_ids]
    receipts = [str(i) for i in receipt_task_ids]
    imports = [str(i) for i in import_ids]
    if not (mail_ids or receipts or imports):
        return {}
    mail_key_id = (await session.execute(select(User.mail_key_id).where(User.id == user_id))).scalar_one_or_none()

    def usable(message_id, key_id):
        return message_id if message_id is not None and mail_key_id is not None and key_id == mail_key_id else None

    links: dict[str, uuid.UUID | None] = {}
    if mail_ids:
        rows = await session.execute(
            select(InboxMessage.ai_task_id, InboxMessage.id, InboxMessage.key_id).where(
                InboxMessage.user_id == user_id, InboxMessage.ai_task_id.in_([uuid.UUID(i) for i in mail_ids])
            )
        )
        for task_id, message_id, key_id in rows.all():
            links[str(task_id)] = usable(message_id, key_id)
        for i in mail_ids:
            links.setdefault(i, None)
    if receipts or imports:
        conditions = []
        if receipts:
            conditions.append(AITask.parsed_result["receipt_task_ids"].has_any(array(receipts)))
        if imports:
            conditions.append(AITask.parsed_result["holding_import_ids"].has_any(array(imports)))
        rows = await session.execute(
            select(
                AITask.parsed_result["receipt_task_ids"],
                AITask.parsed_result["holding_import_ids"],
                InboxMessage.id,
                InboxMessage.key_id,
            )
            .select_from(AITask)
            .outerjoin(InboxMessage, and_(InboxMessage.ai_task_id == AITask.id, InboxMessage.user_id == user_id))
            .where(AITask.user_id == user_id, AITask.type == "email", or_(*conditions))
        )
        wanted = {*receipts, *imports}
        for chained_receipts, chained_imports, message_id, key_id in rows.all():
            for i in (*(chained_receipts or []), *(chained_imports or [])):
                if str(i) in wanted and links.get(str(i)) is None:
                    links[str(i)] = usable(message_id, key_id)
    return links
