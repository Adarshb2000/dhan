"""Admin user management. No FastAPI types here."""

import asyncio
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.schemas import AdminUserCreate, AdminUserPatch
from app.auth import service as auth_service
from app.config import settings
from app.models import AITask, HoldingImport, Receipt, User


class UserNotFound(Exception):
    pass


class GuardError(Exception):
    """The action would break an admin invariant (mapped to 409)."""


class ConfirmMismatch(Exception):
    """Typed username does not match (mapped to 422)."""


async def list_users(session: AsyncSession) -> list[User]:
    return list((await session.execute(select(User).order_by(User.created_at, User.id))).scalars())


async def create_user(session: AsyncSession, data: AdminUserCreate) -> User:
    """Raises auth_service.DuplicateUser. The new user must change the password at first login."""
    return await auth_service.create_user(
        session,
        username=data.username,
        password=data.password,
        name=data.name,
        email=data.email,
        date_of_birth=data.date_of_birth,
        default_currency=data.default_currency,
        is_admin=data.is_admin,
        must_change_password=True,
    )


async def _lock_active_admins(session: AsyncSession) -> list[User]:
    """Lock and return the active admins, so concurrent demotions cannot both pass the guard."""
    stmt = (
        select(User).where(User.is_admin.is_(True), User.disabled_at.is_(None)).order_by(User.id).with_for_update()
    )
    return list((await session.execute(stmt)).scalars())


async def _get_target(session: AsyncSession, user_id: uuid.UUID) -> User:
    user = (await session.execute(select(User).where(User.id == user_id).with_for_update())).scalar_one_or_none()
    if user is None:
        raise UserNotFound()
    return user


def _is_last_active_admin(target: User, active_admins: list[User]) -> bool:
    return target.is_admin and target.disabled_at is None and len(active_admins) <= 1


async def update_user(session: AsyncSession, actor: User, user_id: uuid.UUID, data: AdminUserPatch) -> User:
    active_admins = await _lock_active_admins(session)
    target = await _get_target(session, user_id)
    changes = data.model_dump(exclude_unset=True)

    new_admin = changes["is_admin"] if changes.get("is_admin") is not None else target.is_admin
    new_disabled = changes["disabled"] if changes.get("disabled") is not None else target.disabled_at is not None

    if new_disabled and target.id == actor.id:
        raise GuardError("You cannot disable your own account")
    if _is_last_active_admin(target, active_admins) and not (new_admin and not new_disabled):
        raise GuardError("This would leave no active admin")

    if changes.get("name") is not None:
        target.name = changes["name"]
    target.is_admin = new_admin
    if new_disabled and target.disabled_at is None:
        target.disabled_at = datetime.now(timezone.utc)
        target.token_version += 1  # ends the user's sessions immediately
    elif not new_disabled and target.disabled_at is not None:
        target.disabled_at = None

    await session.commit()
    await session.refresh(target)
    return target


async def reset_password(session: AsyncSession, user_id: uuid.UUID, password: str) -> User:
    target = await _get_target(session, user_id)
    await auth_service.set_password(session, target, password, must_change=True)
    await session.commit()
    await session.refresh(target)
    return target


async def delete_user(session: AsyncSession, actor: User, user_id: uuid.UUID, confirm_username: str) -> None:
    active_admins = await _lock_active_admins(session)
    target = await _get_target(session, user_id)
    if confirm_username.strip().lower() != target.username:
        raise ConfirmMismatch("confirm_username does not match the username")
    if target.id == actor.id:
        raise GuardError("You cannot delete your own account")
    if _is_last_active_admin(target, active_admins):
        raise GuardError("This would leave no active admin")
    files = await _user_file_paths(session, target.id)
    # Core delete: the foreign keys' ON DELETE CASCADE removes all of the user's data.
    await session.execute(delete(User).where(User.id == target.id))
    await session.commit()
    await asyncio.to_thread(_remove_paths, files)


async def _user_file_paths(session: AsyncSession, user_id: uuid.UUID) -> list[Path]:
    """Everything the user left on disk: receipt/email directories per AI task, the
    per-user receipt upload directory, and stored receipt and statement files."""
    root = Path(settings.data_dir) / "receipts"
    paths = [root / str(user_id), Path(settings.data_dir) / "mail-imports" / str(user_id)]
    task_ids = (await session.execute(select(AITask.id).where(AITask.user_id == user_id))).scalars().all()
    paths += [root / str(t) for t in task_ids]
    receipt_files = await session.execute(
        select(Receipt.file_path).join(AITask, AITask.id == Receipt.ai_task_id).where(AITask.user_id == user_id)
    )
    import_files = await session.execute(
        select(HoldingImport.file_path).where(HoldingImport.user_id == user_id, HoldingImport.file_path.is_not(None))
    )
    paths += [Path(p) for p in list(receipt_files.scalars()) + list(import_files.scalars()) if p]
    return paths


def _remove_paths(paths: list[Path]) -> None:
    """Best-effort removal. A path that does not resolve to somewhere inside DATA_DIR is skipped."""
    base = Path(settings.data_dir).resolve()
    for path in paths:
        try:
            resolved = path.resolve()
            if resolved == base or base not in resolved.parents:
                continue
            if resolved.is_dir():
                shutil.rmtree(resolved, ignore_errors=True)
            else:
                resolved.unlink(missing_ok=True)
        except OSError:
            continue
