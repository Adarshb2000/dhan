"""Passkeys (Phase 24.2): WebAuthn registration and sign-in. No FastAPI types here.

The server verifies and stores public keys. It never sees the authenticator's PRF output or the user's mail private
key: a passkey's ``mail_key_wrapped`` is made and opened in the browser (format in app/mail/crypto.py).
"""

import base64
import json
import logging
import os
import uuid
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, parse_client_data_json
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.auth import devices
from app.config import settings
from app.email import sender, templates
from app.models import Passkey, User, WebauthnChallenge

logger = logging.getLogger(__name__)

CHALLENGE_LIFETIME = timedelta(minutes=5)
# A visitor who is not signed in can ask for a sign-in challenge; this many waiting at once is the ceiling.
MAX_WAITING_LOGIN = 5000
MAX_PASSKEYS = 20
NAME_MAX = 60
PRF_SALT_LEN = 32


class PasskeyError(Exception):
    """Refused. The text is safe to show."""


class SignInFailed(PasskeyError):
    """Any sign-in failure: unknown credential, bad signature, used challenge, disabled user. One answer for all."""


class TooManyWaiting(PasskeyError):
    pass


def _json(options) -> dict:
    return json.loads(options_to_json(options))


def b64(data: bytes | None) -> str | None:
    return base64.b64encode(bytes(data)).decode() if data is not None else None


def _challenge_of(credential: dict) -> bytes:
    try:
        return parse_client_data_json(base64url_to_bytes(credential["response"]["clientDataJSON"])).challenge
    except (WebAuthnException, KeyError, TypeError, ValueError) as exc:
        raise PasskeyError("The passkey response is not valid") from exc


async def _store_challenge(session: AsyncSession, challenge: bytes, kind: str, user_id=None, prf_salt=None) -> None:
    await session.execute(delete(WebauthnChallenge).where(WebauthnChallenge.expires_at < func.now()))
    session.add(
        WebauthnChallenge(
            challenge=challenge, kind=kind, user_id=user_id, prf_salt=prf_salt,
            # The database clock, as every expiry check uses func.now(): app and DB clocks can differ.
            expires_at=func.now() + CHALLENGE_LIFETIME,
        )
    )
    await session.commit()


async def delete_expired_challenges(session: AsyncSession) -> int:
    """Hourly worker job: challenges nobody answered. Commits."""
    result = await session.execute(delete(WebauthnChallenge).where(WebauthnChallenge.expires_at < func.now()))
    await session.commit()
    return result.rowcount


async def _take_challenge(session: AsyncSession, challenge: bytes, kind: str, user_id=None) -> WebauthnChallenge | None:
    """Use a challenge up, atomically: of two requests with the same one (on any workers) only one gets it."""
    stmt = delete(WebauthnChallenge).where(
        WebauthnChallenge.challenge == challenge,
        WebauthnChallenge.kind == kind,
        WebauthnChallenge.expires_at > func.now(),
    )
    if user_id is not None:
        stmt = stmt.where(WebauthnChallenge.user_id == user_id)
    row = (await session.execute(stmt.returning(WebauthnChallenge.prf_salt, WebauthnChallenge.user_id))).first()
    await session.commit()  # used up even when the verification that follows fails
    return row


def default_name(user_agent: str | None) -> str:
    device = devices.describe_agent(user_agent)
    return device.split(" on ", 1)[1] if " on " in device else "Passkey"


async def list_for(session: AsyncSession, user: User) -> list[Passkey]:
    # A wrap for a key the user no longer has must not be offered, even before anything cleared it.
    await clear_stale(session, user)
    await session.commit()
    result = await session.execute(select(Passkey).where(Passkey.user_id == user.id).order_by(Passkey.created_at))
    return list(result.scalars())


def opens_inbox(passkey: Passkey, user: User) -> bool:
    return passkey.mail_key_wrapped is not None and passkey.mail_key_id is not None and passkey.mail_key_id == user.mail_key_id


async def clear_stale(session: AsyncSession, user: User) -> None:
    """Drop wraps that hold a mail key other than the user's current one. Does not commit."""
    await session.execute(
        update(Passkey)
        .where(Passkey.user_id == user.id, Passkey.mail_key_wrapped.is_not(None))
        .where(Passkey.mail_key_id.is_distinct_from(user.mail_key_id))
        .values(mail_key_id=None, mail_key_wrapped=None)
    )


async def registration_options(session: AsyncSession, user: User) -> tuple[dict, bytes]:
    """(WebAuthn creation options, prf_salt). The salt belongs to the passkey this ceremony makes."""
    count = (await session.execute(select(func.count()).select_from(Passkey).where(Passkey.user_id == user.id))).scalar_one()
    if count >= MAX_PASSKEYS:
        raise PasskeyError("You have as many passkeys as are allowed. Remove one first.")
    existing = (await session.execute(select(Passkey.credential_id).where(Passkey.user_id == user.id))).scalars().all()
    options = generate_registration_options(
        rp_id=settings.passkey_rp_id,
        rp_name="Paisa",
        user_id=user.id.bytes,
        user_name=user.username,
        user_display_name=user.name,
        exclude_credentials=[PublicKeyCredentialDescriptor(id=bytes(c)) for c in existing],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED
        ),
    )
    salt = os.urandom(PRF_SALT_LEN)
    await _store_challenge(session, options.challenge, "register", user.id, salt)
    return _json(options), salt


async def register(
    session: AsyncSession,
    user: User,
    credential: dict,
    *,
    name: str | None,
    user_agent: str | None,
    mail_key_id: uuid.UUID | None,
    mail_key_wrapped: bytes | None,
) -> Passkey:
    """Verify the creation response and store the passkey. Commits. A wrap is kept only when it holds the user's
    current mail key; otherwise the passkey is stored as sign-in only."""
    user_id, current_key = user.id, user.mail_key_id
    taken = await _take_challenge(session, _challenge_of(credential), "register", user_id)
    if taken is None:
        raise PasskeyError("This passkey request has expired. Start again.")
    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=_challenge_of(credential),
            expected_rp_id=settings.passkey_rp_id,
            expected_origin=settings.passkey_origin,
            require_user_verification=True,
        )
    except (WebAuthnException, KeyError, TypeError, ValueError) as exc:
        raise PasskeyError("The passkey could not be verified") from exc
    keep_wrap = bool(mail_key_wrapped and mail_key_id and mail_key_id == current_key)
    transports = credential.get("response", {}).get("transports")
    passkey = Passkey(
        user_id=user_id,
        credential_id=verified.credential_id,
        public_key=verified.credential_public_key,
        sign_count=verified.sign_count,
        transports=",".join(t for t in transports if isinstance(t, str))[:100] if isinstance(transports, list) else None,
        name=((name or "").strip() or default_name(user_agent))[:NAME_MAX],
        prf_salt=taken.prf_salt,
        mail_key_id=mail_key_id if keep_wrap else None,
        mail_key_wrapped=mail_key_wrapped if keep_wrap else None,
    )
    session.add(passkey)
    try:
        await session.commit()
    except Exception as exc:  # a credential id that is already stored
        await session.rollback()
        raise PasskeyError("This passkey is already registered") from exc
    await session.refresh(passkey)
    return passkey


async def login_options(session: AsyncSession) -> dict:
    """Options for a discoverable-credential sign-in: no username, any passkey of this site may answer."""
    waiting = (
        await session.execute(select(func.count())
            .select_from(WebauthnChallenge)
            .where(WebauthnChallenge.kind == "login", WebauthnChallenge.expires_at > func.now())
        )
    ).scalar_one()
    if waiting >= MAX_WAITING_LOGIN:
        raise TooManyWaiting("Too many sign-ins are waiting. Try again later.")
    options = generate_authentication_options(
        rp_id=settings.passkey_rp_id, user_verification=UserVerificationRequirement.REQUIRED
    )
    await _store_challenge(session, options.challenge, "login")
    return _json(options)


async def login(session: AsyncSession, credential: dict) -> tuple[User, Passkey]:
    """Verify an assertion. Returns the user and the passkey (its wrap already checked against the user's key).
    Commits. Every failure is SignInFailed. An assertion whose counter did not go up is refused when either count is
    not zero (a cloned authenticator); authenticators that always report 0 are fine."""
    try:
        challenge = _challenge_of(credential)
        raw_id = base64url_to_bytes(credential["rawId"])
    except (PasskeyError, KeyError, TypeError, ValueError) as exc:
        raise SignInFailed("Passkey sign-in failed") from exc
    if await _take_challenge(session, challenge, "login") is None:
        raise SignInFailed("Passkey sign-in failed")
    passkey = (await session.execute(select(Passkey).where(Passkey.credential_id == raw_id))).scalar_one_or_none()
    if passkey is None:
        raise SignInFailed("Passkey sign-in failed")
    user = await session.get(User, passkey.user_id)
    if user is None or user.disabled_at is not None:
        raise SignInFailed("Passkey sign-in failed")
    try:
        handle = credential["response"].get("userHandle")
        # Sign-in is discoverable: the authenticator must say whose credential it is, and it must be this user.
        if not handle or base64url_to_bytes(handle) != user.id.bytes:
            raise SignInFailed("Passkey sign-in failed")
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=settings.passkey_rp_id,
            expected_origin=settings.passkey_origin,
            credential_public_key=bytes(passkey.public_key),
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=True,
        )
    except (WebAuthnException, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise SignInFailed("Passkey sign-in failed") from exc
    passkey.sign_count = verified.new_sign_count
    passkey.last_used_at = func.now()
    await clear_stale(session, user)
    await session.commit()
    await session.refresh(passkey)
    await session.refresh(user)
    return user, passkey


async def get_own(session: AsyncSession, user: User, passkey_id: uuid.UUID) -> Passkey | None:
    return (
        await session.execute(select(Passkey).where(Passkey.id == passkey_id, Passkey.user_id == user.id))
    ).scalar_one_or_none()


async def rename(session: AsyncSession, passkey: Passkey, name: str) -> Passkey:
    passkey.name = name.strip()[:NAME_MAX]
    await session.commit()
    await session.refresh(passkey)
    return passkey


async def set_wrap(session: AsyncSession, user: User, passkey: Passkey, key_id: uuid.UUID, wrapped: bytes) -> bool:
    """Store a wrap the browser made after the user unlocked the Inbox with the password. False (nothing stored) when
    it is not for the user's current key."""
    if user.mail_key_id is None or key_id != user.mail_key_id:
        return False
    passkey.mail_key_id = key_id
    passkey.mail_key_wrapped = wrapped
    await session.commit()
    return True


async def remove(session: AsyncSession, passkey: Passkey) -> None:
    await session.delete(passkey)
    await session.commit()


async def send_added_email(to: str, name: str, passkey_name: str) -> None:
    """After the response. A failure is logged without the address or any secret, never shown."""
    when = datetime.now(devices.IST).strftime("%-d %b %Y, %H:%M")
    subject, text, html = templates.passkey_added(
        name=name, passkey_name=passkey_name, when=when, site=settings.public_url.strip().rstrip("/")
    )
    try:
        await sender.send(to, subject, text, html)
    except sender.EmailFailed as exc:
        logger.warning("passkey added email not sent: %s", exc)
    except Exception as exc:  # noqa: BLE001 - nothing here may reach the person who added the passkey
        logger.warning("passkey added email not sent (%s)", type(exc).__name__)

