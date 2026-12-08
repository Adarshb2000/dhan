"""Auth business logic. No FastAPI types here."""

import uuid
from datetime import date, datetime, timedelta, timezone

from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import LoginRequest, ProfileUpdate, RegisterRequest
from app.auth.seed import seed_defaults
from app.config import settings
from app.mail import keys as mail_keys
from app.models import Account, Transaction, User

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
# Verified against when a login names no user, to even out response time.
_DUMMY_HASH = pwd_context.hash("not-a-real-password")


class AuthError(Exception):
    """Raised for auth failures; router maps to HTTP responses."""


class ProfileValidationError(Exception):
    """Bad profile values (mapped to 422)."""


class WrongPassword(AuthError):
    """Current password did not match (mapped to 400)."""


class DuplicateUser(AuthError):
    """Username or email already in use."""


class CredentialsError(AuthError):
    """Unacceptable new credentials (mapped to 422)."""


BOOTSTRAP_USERNAME = "admin"


MIN_DATE_OF_BIRTH = date(1900, 1, 1)


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def create_access_token(user: User) -> str:
    """JWT for the user. "ver" ties it to user.token_version so a bump revokes it."""
    expire = datetime.now(timezone.utc) + timedelta(days=settings.jwt_expire_days)
    payload = {"sub": str(user.id), "ver": user.token_version, "exp": expire}
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> tuple[uuid.UUID, int | None]:
    """Return (user id, token version or None if absent) from a valid token, else raise AuthError."""
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        sub = payload.get("sub")
        if sub is None:
            raise AuthError("Token missing subject")
        ver = payload.get("ver")
        return uuid.UUID(sub), ver if isinstance(ver, int) and not isinstance(ver, bool) else None
    except (JWTError, ValueError) as exc:
        raise AuthError("Invalid or expired token") from exc


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    result = await session.execute(select(User).where(User.email == email.lower()))
    return result.scalar_one_or_none()


async def get_user_by_username(session: AsyncSession, username: str) -> User | None:
    result = await session.execute(select(User).where(User.username == username.strip().lower()))
    return result.scalar_one_or_none()


async def create_user(
    session: AsyncSession,
    *,
    username: str,
    password: str,
    name: str,
    email: str | None = None,
    date_of_birth: date | None = None,
    default_currency: str = "INR",
    is_admin: bool = False,
    must_change_password: bool = False,
) -> User:
    """Create a user and run registration seeding in the same transaction. Commits.

    Registration, the admin API and the bootstrap all go through here.
    """
    email = email.lower() if email else None
    if await get_user_by_username(session, username) is not None:
        raise DuplicateUser("Username already taken")
    if email is not None and await get_user_by_email(session, email) is not None:
        raise DuplicateUser("Email already registered")

    user = User(
        username=username.strip().lower(),
        email=email,
        password_hash=hash_password(password),
        name=name,
        date_of_birth=date_of_birth,
        default_currency=default_currency.upper(),
        is_admin=is_admin,
        must_change_password=must_change_password,
    )
    await mail_keys.install_new_key(user, password)  # the key is wrapped by the initial password
    session.add(user)
    try:
        await session.flush()  # assign user.id before seeding FKs
    except IntegrityError as exc:  # lost a race against a concurrent create
        await session.rollback()
        raise DuplicateUser("Username or email already in use") from exc

    await seed_defaults(session, user)
    await session.commit()
    await session.refresh(user)
    return user


async def register_user(session: AsyncSession, data: RegisterRequest) -> User:
    return await create_user(
        session,
        username=data.username,
        password=data.password,
        name=data.name,
        email=data.email,
        date_of_birth=data.date_of_birth,
        default_currency=data.default_currency,
    )


async def authenticate_user(session: AsyncSession, data: LoginRequest) -> User:
    """Look the user up by username (or by email when the identifier has an "@") and check the password.

    Unknown user, wrong password and disabled account all give the same error.
    """
    ident = data.username.strip().lower()
    user = await (get_user_by_email(session, ident) if "@" in ident else get_user_by_username(session, ident))
    if user is None:
        # Spend comparable time so a missing user is not distinguishable by latency.
        verify_password(data.password, _DUMMY_HASH)
        raise AuthError("Invalid username or password")
    if not verify_password(data.password, user.password_hash) or user.disabled_at is not None:
        raise AuthError("Invalid username or password")
    return user


async def _lock_credentials(session: AsyncSession, user: User) -> None:
    """Lock the user's row and re-read the columns a password change depends on, so two concurrent
    changes (or an admin reset) cannot interleave on stale values. Pending changes to other
    attributes of ``user`` are left alone."""
    await session.refresh(
        user,
        attribute_names=[
            "password_hash", "token_version",
            "mail_key_id", "mail_public_key", "mail_key_wrapped", "mail_key_salt", "mail_key_iterations",
        ],
        with_for_update=True,
    )


async def set_password(
    session: AsyncSession,
    user: User,
    new_password: str,
    *,
    must_change: bool,
    old_password: str | None = None,
) -> None:
    """The one place a password is set or reset: hash, force-change flag, session revocation,
    and the user's mail key.

    ``old_password`` is passed only when the caller has just verified it (a user changing their
    own password): the mail key is re-wrapped, keeping its key_id, so stored mail stays readable.
    Without it (an admin reset) the old key cannot be opened, so a NEW key pair replaces it and
    mail sealed to the old key becomes unreadable. That is intended. Does not commit.
    """
    await _lock_credentials(session, user)
    if old_password is not None and not verify_password(old_password, user.password_hash):
        # Someone else changed or reset the password since this user object was loaded.
        raise WrongPassword("Current password is incorrect")
    if old_password is not None:
        await mail_keys.rewrap_key(user, old_password, new_password)
    else:
        await mail_keys.install_new_key(user, new_password)
    user.password_hash = hash_password(new_password)
    user.must_change_password = must_change
    user.token_version = (user.token_version or 0) + 1


async def ensure_mail_key(session: AsyncSession, user: User, password: str) -> None:
    """Login hook: a user with no mail key yet (created before Phase 12, or the bootstrap admin)
    gets one, wrapped by the password just verified. Commits only when it creates a key."""
    if user.mail_key_id is not None:
        return
    await session.refresh(user, with_for_update=True)  # two concurrent first logins must not both generate
    if user.mail_key_id is None:
        await mail_keys.install_new_key(user, password)
    await session.commit()  # also releases the row lock


async def change_credentials(
    session: AsyncSession,
    user: User,
    current_password: str,
    new_password: str,
    new_username: str | None = None,
) -> User:
    """Change the password (and optionally the username) after verifying the current password. Commits."""
    # Lock first and verify against the locked hash; assigning the username before this could
    # autoflush it outside the IntegrityError handling below.
    await _lock_credentials(session, user)
    if not verify_password(current_password, user.password_hash):
        raise WrongPassword("Current password is incorrect")
    if verify_password(new_password, user.password_hash):
        raise CredentialsError("New password must differ from the current password")

    is_bootstrap_admin = user.must_change_password and user.is_admin and user.username == BOOTSTRAP_USERNAME
    if is_bootstrap_admin and (new_username is None or new_username == BOOTSTRAP_USERNAME):
        raise CredentialsError("Choose a new username (not 'admin') along with the new password")

    if new_username is not None and new_username != user.username:
        if await get_user_by_username(session, new_username) is not None:
            raise DuplicateUser("Username already taken")
        user.username = new_username

    try:
        await set_password(session, user, new_password, must_change=False, old_password=current_password)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise DuplicateUser("Username already taken") from exc
    await session.refresh(user)
    return user


async def update_profile(session: AsyncSession, user: User, data: ProfileUpdate) -> User:
    """Apply a profile PATCH in one DB transaction.

    default_currency is the base of every stored exchange_rate, the Splits
    account currency and all split math, so it may only change while the user
    has no transactions (any status). The Splits account follows in the same
    transaction.
    """
    updates = data.model_dump(exclude_unset=True)

    if "name" in updates:
        if updates["name"] is None:
            raise ProfileValidationError("name cannot be null")
        user.name = updates["name"]

    if "date_of_birth" in updates:
        dob = updates["date_of_birth"]
        if dob is not None and not (MIN_DATE_OF_BIRTH <= dob < datetime.now(timezone.utc).date()):
            raise ProfileValidationError("date_of_birth must be a real date in the past")
        user.date_of_birth = dob

    if "default_currency" in updates and updates["default_currency"] is not None:
        new_currency = updates["default_currency"].upper()
        if new_currency != user.default_currency:
            # Serialise against concurrent transaction creation for this user
            # (which also touches the user row via FK checks): lock first,
            # then check.
            await session.execute(select(User.id).where(User.id == user.id).with_for_update())
            has_transactions = (
                await session.execute(
                    select(Transaction.id).where(Transaction.user_id == user.id).limit(1)
                )
            ).first() is not None
            if has_transactions:
                raise ProfileValidationError(
                    "Default currency cannot change once you have transactions: "
                    "every stored exchange rate is relative to it"
                )
            user.default_currency = new_currency
            await session.execute(
                update(Account)
                .where(Account.user_id == user.id, Account.type == "splits")
                .values(currency=new_currency)
            )

    await session.commit()
    await session.refresh(user)
    return user
