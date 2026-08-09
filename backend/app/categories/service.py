"""Category business logic. Read-only in Phase 2 (NEXT_TASK.md §D)."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Category


async def list_categories(session: AsyncSession, user_id: uuid.UUID) -> list[Category]:
    """The caller's category tree flattened, ordered by materialized path.

    Path ordering puts the root ("expenses") first and every node before
    its descendants; tests assert `paths == sorted(paths)`.
    """
    stmt = select(Category).where(Category.user_id == user_id).order_by(Category.path)
    result = await session.execute(stmt)
    return list(result.scalars().all())
