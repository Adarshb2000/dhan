"""First-start admin account.

Run as ``python -m app.auth.bootstrap`` (after ``alembic upgrade head``). When the
users table is empty it creates the admin and prints the credentials banner; when
users already exist it does nothing. Safe to run on every container start.
"""

import asyncio
import logging
import secrets
import sys

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import service
from app.config import settings
from app.models import User

logger = logging.getLogger("paisa.bootstrap")

MIN_PASSWORD_LENGTH = 8
# Arbitrary constant: serialises concurrent bootstraps (e.g. two backend replicas starting together).
ADVISORY_LOCK_KEY = 5_150_001_101


class BootstrapError(Exception):
    pass


def _banner(password: str | None) -> str:
    password_line = f"Password: {password}" if password is not None else "Password: from ADMIN_PASSWORD"
    return "\n".join(
        [
            "=" * 20 + " paisa admin " + "=" * 20,
            "Username: admin",
            password_line,
            "Change the username and password at first login.",
            "=" * 53,
        ]
    )


async def bootstrap_admin(session: AsyncSession, env_password: str | None = None) -> bool:
    """Create the admin if no user exists. Returns whether it was created.

    Raises BootstrapError for a too-short ``env_password`` (only when it would be used).
    """
    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": ADVISORY_LOCK_KEY})
    try:
        if (await session.execute(select(func.count()).select_from(User))).scalar_one() > 0:
            return False

        generated = None
        if env_password:
            if len(env_password) < MIN_PASSWORD_LENGTH:
                raise BootstrapError(f"ADMIN_PASSWORD must be at least {MIN_PASSWORD_LENGTH} characters")
            password = env_password
        else:
            password = generated = secrets.token_urlsafe(15)  # 20 characters

        # create_user commits, which also releases the advisory lock.
        await service.create_user(
            session,
            username=service.BOOTSTRAP_USERNAME,
            password=password,
            name="Admin",
            is_admin=True,
            must_change_password=True,
        )
    finally:
        await session.rollback()  # no-op after a commit; releases the lock on every other path

    print(_banner(generated), flush=True)
    return True


async def run(maker: async_sessionmaker[AsyncSession] | None = None) -> int:
    """Entry point body; returns the process exit code."""
    if maker is None:
        from app.database import async_session_maker

        maker = async_session_maker
    try:
        async with maker() as session:
            created = await bootstrap_admin(session, settings.admin_password)
    except BootstrapError as exc:
        logger.error("%s", exc)
        return 1
    if not created:
        logger.info("Users already exist; admin bootstrap skipped")
    return 0


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(asyncio.run(run()))


if __name__ == "__main__":
    main()
