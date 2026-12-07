"""Remembered document passwords. No FastAPI types here.

Every query is scoped by user_id. Plaintext exists only in local variables and is
never logged, returned, or put into an exception message.
"""

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import UserSecret
from app.secrets import crypto

logger = logging.getLogger(__name__)

DISABLED_MESSAGE = "Remembering passwords is disabled: SECRETS_KEY is not set"
MAX_SECRETS_PER_USER = 50


class SecretError(Exception):
    pass


class NotFound(SecretError):
    """404."""


class Disabled(SecretError):
    """409: no usable SECRETS_KEY."""


class Invalid(SecretError):
    """422."""


class Conflict(SecretError):
    """409 (duplicate label)."""


def normalise(kind: str, value: str) -> str:
    if kind == "pan":
        value = value.strip().upper()
        if not crypto.PAN_PATTERN.match(value):
            raise Invalid("PAN must be 5 letters, 4 digits and 1 letter, for example ABCDE1234F")
        return value
    if not value or len(value) > 128:
        raise Invalid("Password must be between 1 and 128 characters")
    return value


async def list_secrets(session: AsyncSession, user_id: uuid.UUID) -> list[UserSecret]:
    result = await session.execute(
        select(UserSecret).where(UserSecret.user_id == user_id).order_by(UserSecret.created_at, UserSecret.id)
    )
    return list(result.scalars().all())


async def add_secret(session: AsyncSession, user_id: uuid.UUID, kind: str, label: str, value: str) -> UserSecret:
    if not crypto.secrets_enabled():
        raise Disabled(DISABLED_MESSAGE)
    label = label.strip()
    if not label:
        raise Invalid("Label cannot be empty")
    value = normalise(kind, value)
    existing = await list_secrets(session, user_id)
    if len(existing) >= MAX_SECRETS_PER_USER:
        raise Invalid("Too many saved passwords")
    secret = UserSecret(
        user_id=user_id,
        kind=kind,
        label=label[:60],
        ciphertext=crypto.encrypt(value),
        hint=crypto.hint_for(value, kind),
    )
    session.add(secret)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise Conflict("A saved password with this kind and label already exists") from exc
    await session.refresh(secret)
    return secret


async def upsert_secret(session: AsyncSession, user_id: uuid.UUID, kind: str, label: str, value: str) -> bool:
    """Used by 'remember' after a successful unlock: replace a same-label secret, else add.
    Returns False (and stores nothing) when secrets are disabled."""
    if not crypto.secrets_enabled():
        return False
    value = normalise(kind, value)
    label = label.strip()[:60] or "statement"
    row = (
        await session.execute(
            select(UserSecret).where(UserSecret.user_id == user_id, UserSecret.kind == kind, UserSecret.label == label)
        )
    ).scalar_one_or_none()
    if row is None:
        session.add(
            UserSecret(user_id=user_id, kind=kind, label=label, ciphertext=crypto.encrypt(value), hint=crypto.hint_for(value, kind))
        )
    else:
        row.ciphertext = crypto.encrypt(value)
        row.hint = crypto.hint_for(value, kind)
    await session.flush()
    return True


async def delete_secret(session: AsyncSession, user_id: uuid.UUID, secret_id: uuid.UUID) -> None:
    secret = (
        await session.execute(select(UserSecret).where(UserSecret.id == secret_id, UserSecret.user_id == user_id))
    ).scalar_one_or_none()
    if secret is None:
        raise NotFound("Secret not found")
    await session.delete(secret)
    await session.commit()


async def stored_candidates(session: AsyncSession, user_id: uuid.UUID) -> list[tuple[str, str, uuid.UUID]]:
    """Decrypted (pattern_name, password, secret_id) for the user: the PAN(s) first, then each
    pdf_password. Pattern names are generic (never contain the value). A secret that cannot be
    decrypted (key rotated away) is logged by class only and skipped. Empty when disabled."""
    if not crypto.secrets_enabled():
        return []
    rows = (
        await session.execute(
            select(UserSecret)
            .where(UserSecret.user_id == user_id)
            .order_by((UserSecret.kind != "pan"), UserSecret.created_at, UserSecret.id)
        )
    ).scalars().all()
    out: list[tuple[str, str, uuid.UUID]] = []
    for row in rows:
        try:
            value = crypto.decrypt(row.ciphertext)
        except crypto.DecryptFailed as exc:
            logger.warning("stored secret %s could not be decrypted (%s); skipped", row.id, exc)
            continue
        out.append(("stored_pan" if row.kind == "pan" else "stored_password", value, row.id))
    return out


async def touch_used(session: AsyncSession, user_id: uuid.UUID, secret_id: uuid.UUID) -> None:
    row = (
        await session.execute(select(UserSecret).where(UserSecret.id == secret_id, UserSecret.user_id == user_id))
    ).scalar_one_or_none()
    if row is not None:
        row.last_used_at = datetime.now(timezone.utc)
        await session.flush()
