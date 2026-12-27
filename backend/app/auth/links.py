"""Set-password links (Phase 24.1). No FastAPI types here.

The token is 32 random bytes in the URL fragment, so it never reaches a server log. Only its SHA-256 is stored. A link
works once and for LIFETIME. Making a link deletes the user's earlier unused ones.
"""

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import service
from app.config import settings
from app.email import sender, templates
from app.models import PasswordLink, User

logger = logging.getLogger(__name__)

LIFETIME = timedelta(hours=24)
# A link used or expired this long ago is deleted by the hourly worker job.
KEEP_FOR = timedelta(days=7)


class LinkInvalid(Exception):
    """Unknown, used or expired link, or the account cannot sign in (mapped to 410)."""


@dataclass
class Sent:
    """Result of making and mailing a link. ``link`` is filled only when the email failed, so an admin can pass it on."""

    emailed: bool
    reason: str | None
    link: str | None
    expires_at: datetime


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def url_for(token: str) -> str:
    return f"{settings.public_url.strip().rstrip('/')}/set-password#{token}"


async def create(session: AsyncSession, user: User, purpose: str, created_by: User | None) -> tuple[str, PasswordLink]:
    """Make a link for the user and delete their earlier unused ones. Returns (token, row). Does not commit."""
    await session.execute(delete(PasswordLink).where(PasswordLink.user_id == user.id, PasswordLink.used_at.is_(None)))
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    link = PasswordLink(
        user_id=user.id,
        token_hash=hash_token(token),
        purpose=purpose,
        created_by=created_by.id if created_by else None,
        created_at=now,
        expires_at=now + LIFETIME,
    )
    session.add(link)
    await session.flush()
    return token, link


async def _open_link(session: AsyncSession, token: str, *, lock: bool) -> tuple[PasswordLink, User]:
    stmt = select(PasswordLink).where(PasswordLink.token_hash == hash_token(token))
    if lock:
        stmt = stmt.with_for_update()
    link = (await session.execute(stmt)).scalar_one_or_none()
    if link is None or link.used_at is not None or link.expires_at <= datetime.now(timezone.utc):
        raise LinkInvalid()
    user = await session.get(User, link.user_id)
    if user is None or user.disabled_at is not None:
        raise LinkInvalid()
    return link, user


async def check(session: AsyncSession, token: str) -> tuple[PasswordLink, User]:
    return await _open_link(session, token, lock=False)


async def use(session: AsyncSession, token: str, new_password: str) -> User:
    """Set the password from a link. A new mail key is made (the old one cannot be opened without the old password), so
    for a reset the stored mail stays locked, as with any reset. Marks the link used. Commits."""
    link, user = await _open_link(session, token, lock=True)
    link.used_at = datetime.now(timezone.utc)
    await session.flush()  # used before set_password clears the user's unused links
    await service.set_password(session, user, new_password, must_change=False)
    await session.commit()
    await session.refresh(user)
    return user


async def pending(session: AsyncSession) -> dict:
    """user id -> (expires_at, purpose) of each user's unused, unexpired link."""
    stmt = select(PasswordLink.user_id, PasswordLink.expires_at, PasswordLink.purpose).where(
        PasswordLink.used_at.is_(None), PasswordLink.expires_at > func.now()
    )
    return {row[0]: (row[1], row[2]) for row in (await session.execute(stmt)).all()}


async def delete_old(session: AsyncSession) -> int:
    """Delete links used or expired more than KEEP_FOR ago. Returns how many. Commits."""
    cutoff = func.now() - KEEP_FOR
    result = await session.execute(
        delete(PasswordLink).where(or_(PasswordLink.used_at < cutoff, PasswordLink.expires_at < cutoff))
    )
    await session.commit()
    return result.rowcount


async def send_new(session: AsyncSession, user: User, purpose: str, admin: User) -> Sent:
    """Make a link for the user and email it to the address on the account. The link is saved either way; a failed
    email changes nothing else. Commits. The caller has checked that email is on and the user has an address."""
    token, link = await create(session, user, purpose, admin)
    await session.commit()
    url = url_for(token)
    if purpose == "welcome":
        subject, text, html = templates.welcome(name=user.name, username=user.username, invited_by=admin.name, link=url)
    else:
        subject, text, html = templates.reset(name=user.name, username=user.username, link=url)
    try:
        await sender.send(user.email, subject, text, html)
    except sender.EmailFailed as exc:
        return Sent(emailed=False, reason=str(exc), link=url, expires_at=link.expires_at)
    except ValueError:  # includes UnicodeError; the account and link are saved, so never a 500 here
        return Sent(emailed=False, reason="The address or subject cannot be used", link=url, expires_at=link.expires_at)
    return Sent(emailed=True, reason=None, link=None, expires_at=link.expires_at)
