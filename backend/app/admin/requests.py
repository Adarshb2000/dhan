"""Handling of public access and password requests by an admin (Phase 23). No FastAPI types here."""

import secrets
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import service
from app.admin.schemas import AdminUserCreate
from app.auth import service as auth_service
from app.auth.usernames import usernames_from_email
from app.models import AccessRequest, User

# No look-alike characters: the password may be read from a mail and typed. Same set as frontend/src/utils/password.js.
PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
PASSWORD_LENGTH = 16


class RequestNotFound(Exception):
    pass


class RequestConflict(Exception):
    """The request cannot be handled this way (mapped to 409)."""


def _temporary_password() -> str:
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(PASSWORD_LENGTH))


async def list_pending(session: AsyncSession) -> list[tuple[AccessRequest, str | None]]:
    """Pending requests, oldest first, with the username of the matched account."""
    stmt = (
        select(AccessRequest, User.username)
        .outerjoin(User, User.id == AccessRequest.user_id)
        .where(AccessRequest.status == "pending")
        .order_by(AccessRequest.created_at, AccessRequest.id)
    )
    return [(row[0], row[1]) for row in (await session.execute(stmt)).all()]


async def _close(
    session: AsyncSession, admin: User, request_id: uuid.UUID, *, status: str, kind: str | None = None
) -> AccessRequest:
    """Lock the request and mark it handled. Does not commit: the caller's own commit saves both or neither.

    A second admin waits on the lock, then finds the request already handled.
    """
    stmt = select(AccessRequest).where(AccessRequest.id == request_id).with_for_update()
    req = (await session.execute(stmt)).scalar_one_or_none()
    if req is None or (kind is not None and req.kind != kind):
        raise RequestNotFound()
    if req.status != "pending":
        raise RequestConflict("This request was already handled")
    req.status = status
    req.handled_at = datetime.now(timezone.utc)
    req.handled_by = admin.id
    return req


async def _free_username(session: AsyncSession, email: str) -> str:
    for username in usernames_from_email(email):
        # "admin" is the first-start account: never hand that name to someone who asked for access.
        if username == auth_service.BOOTSTRAP_USERNAME:
            continue
        if await auth_service.get_user_by_username(session, username) is None:
            return username
    raise AssertionError("unreachable: the candidates never end")


async def create_account(session: AsyncSession, admin: User, request_id: uuid.UUID) -> tuple[User, str]:
    """Create the requested account. Returns it with its temporary password. Commits."""
    req = await _close(session, admin, request_id, status="done", kind="access")
    existing = await auth_service.get_user_by_email(session, req.email)
    if existing is not None:
        raise RequestConflict(f"An account with this email already exists: {existing.username}")
    password = _temporary_password()
    data = AdminUserCreate(
        username=await _free_username(session, req.email), name=req.name, password=password, email=req.email
    )
    return await service.create_user(session, data), password


async def reset_password(session: AsyncSession, admin: User, request_id: uuid.UUID) -> tuple[User, str]:
    """Give the matched account a temporary password. Returns both. Commits."""
    req = await _close(session, admin, request_id, status="done", kind="password_reset")
    if req.user_id == admin.id:
        # It would end this very session, and with it the only view of the new password.
        raise RequestConflict("This is your own account. Change your password in Settings instead.")
    password = _temporary_password()
    return await service.reset_password(session, req.user_id, password), password


async def dismiss(session: AsyncSession, admin: User, request_id: uuid.UUID) -> None:
    await _close(session, admin, request_id, status="dismissed")
    await session.commit()
