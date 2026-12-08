"""Per-user mail key lifecycle on the User row. No FastAPI types.

The wrapped private key is the only secret form stored; the password-derived key and the
unwrapped private key live in local variables for the length of one call, never longer.
PBKDF2 at 600k iterations is slow, so the work runs in a thread.
"""

import asyncio
import base64
import logging

from app.mail import crypto
from app.models import User

logger = logging.getLogger(__name__)


def bundle_of(user: User) -> crypto.KeyBundle | None:
    if (
        user.mail_key_id is None
        or user.mail_public_key is None
        or user.mail_key_wrapped is None
        or user.mail_key_salt is None
        or user.mail_key_iterations is None
    ):
        return None
    return crypto.KeyBundle(
        key_id=user.mail_key_id,
        public_key=bytes(user.mail_public_key),
        wrapped=bytes(user.mail_key_wrapped),
        salt=bytes(user.mail_key_salt),
        iterations=user.mail_key_iterations,
    )


def apply_bundle(user: User, bundle: crypto.KeyBundle) -> None:
    user.mail_key_id = bundle.key_id
    user.mail_public_key = bundle.public_key
    user.mail_key_wrapped = bundle.wrapped
    user.mail_key_salt = bundle.salt
    user.mail_key_iterations = bundle.iterations


def wrapped_form(user: User) -> dict | None:
    """What may leave the server: the wrapped key, base64. Unwrapping needs the password."""
    bundle = bundle_of(user)
    if bundle is None:
        return None
    return {
        "key_id": str(bundle.key_id),
        "public_key": base64.b64encode(bundle.public_key).decode(),
        "wrapped": base64.b64encode(bundle.wrapped).decode(),
        "salt": base64.b64encode(bundle.salt).decode(),
        "iterations": bundle.iterations,
    }


async def install_new_key(user: User, password: str) -> None:
    """Replace the user's key with a brand-new one wrapped by ``password`` (new key_id)."""
    apply_bundle(user, await asyncio.to_thread(crypto.generate_user_key, password))


async def rewrap_key(user: User, old_password: str, new_password: str) -> None:
    """Keep the key (same key_id), wrap it under the new password. Generates a key if there is none
    or the old password cannot open it."""
    bundle = bundle_of(user)
    if bundle is not None:
        try:
            apply_bundle(user, await asyncio.to_thread(crypto.rewrap, bundle, old_password, new_password))
            return
        except crypto.WrongKeyPassword:
            # Cannot happen for a verified password unless the row is damaged: replace the key, loudly.
            logger.warning("mail key could not be re-wrapped (%s); generating a new key", "WrongKeyPassword")
    await install_new_key(user, new_password)
