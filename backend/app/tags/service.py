"""Tag business logic (NEXT_TASK.md §D). `list_tags` is unchanged from
Phase 2 — its created_at ordering is contract (Phase 2 tests depend on it)."""

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Tag
from app.tags.schemas import TagCreate, TagUpdate


class TagError(Exception):
    """Raised for tag failures; router maps to HTTP responses."""


class TagNotFound(TagError):
    """Tag does not exist or belongs to another user (mapped to 404)."""


class TagConflict(TagError):
    """Name already taken by the caller (mapped to 409)."""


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


async def _owned_tag(
    session: AsyncSession, user_id: uuid.UUID, tag_id: uuid.UUID
) -> Tag:
    stmt = select(Tag).where(Tag.id == tag_id, Tag.user_id == user_id)
    tag = (await session.execute(stmt)).scalar_one_or_none()
    if tag is None:
        raise TagNotFound("Tag not found")
    return tag


async def create_tag(
    session: AsyncSession, user_id: uuid.UUID, data: TagCreate
) -> Tag:
    tag = Tag(user_id=user_id, name=data.name, color=data.color, icon=data.icon)
    session.add(tag)
    try:
        await session.commit()
    except IntegrityError as exc:
        # uq_tags_user_name — catch the unique violation without leaking
        # the constraint name (NEXT_TASK.md §D15).
        await session.rollback()
        raise TagConflict("A tag with this name already exists") from exc
    return tag


async def update_tag(
    session: AsyncSession, user_id: uuid.UUID, tag_id: uuid.UUID, data: TagUpdate
) -> Tag:
    tag = await _owned_tag(session, user_id, tag_id)
    updates = data.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(tag, field, value)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise TagConflict("A tag with this name already exists") from exc
    return tag


async def delete_tag(
    session: AsyncSession, user_id: uuid.UUID, tag_id: uuid.UUID
) -> None:
    tag = await _owned_tag(session, user_id, tag_id)
    await session.delete(tag)
    await session.commit()
