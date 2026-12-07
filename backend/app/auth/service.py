"""Auth business logic. No FastAPI types here."""

import uuid
from datetime import date, datetime, timedelta, timezone

from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import LoginRequest, ProfileUpdate, RegisterRequest
from app.auth.seed import seed_defaults
from app.config import settings
from app.models import Account, Transaction, User

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


class AuthError(Exception):
    """Raised for auth failures; router maps to HTTP responses."""


class ProfileValidationError(Exception):
    """Bad profile values (mapped to 422)."""


class WrongPassword(AuthError):
    """Current password did not match (mapped to 400)."""


MIN_DATE_OF_BIRTH = date(1900, 1, 1)


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def create_access_token(user_id: uuid.UUID) -> str:
    expire = datetime.now(timezone.utc) + timedelta(days=settings.jwt_expire_days)
    payload = {"sub": str(user_id), "exp": expire}
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> uuid.UUID:
    """Return the user id from a valid token, else raise AuthError."""
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        sub = payload.get("sub")
        if sub is None:
            raise AuthError("Token missing subject")
        return uuid.UUID(sub)
    except (JWTError, ValueError) as exc:
        raise AuthError("Invalid or expired token") from exc


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    result = await session.execute(select(User).where(User.email == email.lower()))
    return result.scalar_one_or_none()


async def register_user(session: AsyncSession, data: RegisterRequest) -> User:
    """Create the user + run registration seeding in the same transaction."""
    existing = await get_user_by_email(session, data.email)
    if existing is not None:
        raise AuthError("Email already registered")

    user = User(
        email=data.email.lower(),
        password_hash=hash_password(data.password),
        name=data.name,
        date_of_birth=data.date_of_birth,
        default_currency=data.default_currency,
    )
    session.add(user)
    await session.flush()  # assign user.id before seeding FKs

    await seed_defaults(session, user)
    await session.commit()
    await session.refresh(user)
    return user


async def authenticate_user(session: AsyncSession, data: LoginRequest) -> User:
    user = await get_user_by_email(session, data.email)
    if user is None or not verify_password(data.password, user.password_hash):
        raise AuthError("Invalid email or password")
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


async def change_password(
    session: AsyncSession, user: User, current_password: str, new_password: str
) -> None:
    if not verify_password(current_password, user.password_hash):
        raise WrongPassword("Current password is incorrect")
    user.password_hash = hash_password(new_password)
    await session.commit()
