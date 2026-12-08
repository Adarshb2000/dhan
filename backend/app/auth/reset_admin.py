"""Reset a forgotten password from the command line.

Run as ``python -m app.auth.reset_admin <username>`` inside the backend container
(``docker compose exec backend python -m app.auth.reset_admin <username>``). It sets a
random temporary password, prints it once, and forces a password change at the next login.
All of the user's sessions end. The user's mail key cannot be opened without the old
password, so a NEW mail key replaces it and mail already stored in the Inbox becomes
unreadable (the same as an admin reset in the Admin page).
"""

import asyncio
import logging
import secrets
import sys

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import service

logger = logging.getLogger("paisa.reset_admin")


class UnknownUser(Exception):
    pass


async def reset_password(session: AsyncSession, username: str) -> str:
    """Give the user a random temporary password (change forced at next login). Returns it."""
    user = await service.get_user_by_username(session, username)
    if user is None:
        raise UnknownUser(f"No user named {username.strip().lower()!r}")
    password = secrets.token_urlsafe(15)  # 20 characters
    await service.set_password(session, user, password, must_change=True)
    await session.commit()
    return password


async def run(username: str, maker: async_sessionmaker[AsyncSession] | None = None) -> int:
    """Entry point body; returns the process exit code."""
    if maker is None:
        from app.database import async_session_maker

        maker = async_session_maker
    try:
        async with maker() as session:
            password = await reset_password(session, username)
    except UnknownUser as exc:
        logger.error("%s", exc)
        return 1
    print(f"Temporary password for {username.strip().lower()}: {password}", flush=True)
    print("Sign in with it; you will be asked to choose a new password.", flush=True)
    print("Mail already stored in the Inbox can no longer be opened (new mail key).", flush=True)
    return 0


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if len(sys.argv) != 2:
        print("usage: python -m app.auth.reset_admin <username>", file=sys.stderr)
        sys.exit(2)
    sys.exit(asyncio.run(run(sys.argv[1])))


if __name__ == "__main__":
    main()
