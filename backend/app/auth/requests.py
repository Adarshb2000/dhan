"""Public requests for an admin (Phase 23): an account, or a new password. No FastAPI types here.

Nothing here tells the caller whether an account or an earlier request exists.
"""

from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import service
from app.auth.schemas import AccessRequestIn
from app.models import AccessRequest

# Pending requests allowed per kind. The per-IP limit is skipped when the client address is hidden behind the Docker
# gateway, so this is what bounds a flood. It is per kind so that junk access requests cannot block password requests.
MAX_PENDING = 10
# Requests hold names and addresses of people without an account, so none is kept longer than this, handled or not.
KEEP_FOR = timedelta(days=7)


class TooManyPending(Exception):
    """The queue is full (mapped to 429)."""


async def _store(session: AsyncSession, **values: object) -> None:
    """Add a pending request, or do nothing when this person already has one (the partial unique indexes). Commits."""
    await session.execute(insert(AccessRequest).values(**values).on_conflict_do_nothing())
    await session.commit()


async def _check_room(session: AsyncSession, kind: str) -> None:
    pending = select(func.count()).select_from(AccessRequest).where(
        AccessRequest.kind == kind, AccessRequest.status == "pending"
    )
    if (await session.execute(pending)).scalar_one() >= MAX_PENDING:
        raise TooManyPending()


async def delete_old(session: AsyncSession) -> int:
    """Delete every request made more than KEEP_FOR ago. Returns how many. Commits."""
    result = await session.execute(delete(AccessRequest).where(AccessRequest.created_at < func.now() - KEEP_FOR))
    await session.commit()
    return result.rowcount


async def request_access(session: AsyncSession, data: AccessRequestIn) -> None:
    await _check_room(session, "access")
    await _store(session, kind="access", email=data.email.lower(), name=data.name, message=data.message or None)


async def request_password(session: AsyncSession, identifier: str) -> None:
    """Stored only when it matches an account that can sign in. A username has no "@", so the two never overlap."""
    await _check_room(session, "password_reset")
    lookup = service.get_user_by_email if "@" in identifier else service.get_user_by_username
    user = await lookup(session, identifier)
    if user is not None and user.disabled_at is None:
        await _store(session, kind="password_reset", identifier=identifier, user_id=user.id)
