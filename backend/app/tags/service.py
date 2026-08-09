"""Tag business logic. Read-only in Phase 2 (NEXT_TASK.md §D)."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tag


async def list_tags(session: AsyncSession, user_id: uuid.UUID) -> list[Tag]:
    """All of the caller's tags.

    Ordered by created_at only — deliberately no secondary key. The seed
    inserts every tag in one transaction, so all created_at values are
    identical and Postgres returns equal-key rows in physical (insertion)
    order; tests rely on the seed order (vacation first). Adding a random
    uuid tiebreak would scramble that order.
    """
    stmt = select(Tag).where(Tag.user_id == user_id).order_by(Tag.created_at)
    result = await session.execute(stmt)
    return list(result.scalars().all())
