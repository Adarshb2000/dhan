"""Auth business logic. No FastAPI types here."""

import uuid
from datetime import datetime, timedelta, timezone

from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import LoginRequest, RegisterRequest
from app.auth.seed import seed_defaults
from app.config import settings
from app.models import User

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


class AuthError(Exception):
    """Raised for auth failures; router maps to HTTP responses."""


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
