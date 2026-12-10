"""Auth request/response schemas."""

import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.auth.usernames import normalize_username


class AuthConfig(BaseModel):
    allow_signup: bool
    mail_enabled: bool = False


class RegisterRequest(BaseModel):
    username: str
    email: EmailStr | None = None
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(min_length=1, max_length=100)
    date_of_birth: date | None = None
    default_currency: str = Field(default="INR", min_length=3, max_length=3)

    @field_validator("username")
    @classmethod
    def _username(cls, value: str) -> str:
        return normalize_username(value)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=255)
    password: str


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    username: str
    email: EmailStr | None = None
    name: str
    date_of_birth: date | None
    default_currency: str
    is_admin: bool
    must_change_password: bool
    created_at: datetime
    setup_completed: bool


class MailKeyOut(BaseModel):
    """The wrapped private key, base64. Safe to send: opening it needs the login password."""

    key_id: str
    # Raw X25519 public key, base64. The browser needs it to open sealed mail; it is public by nature.
    public_key: str
    wrapped: str
    salt: str
    iterations: int


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut
    mail_key: MailKeyOut | None = None


class ProfileUpdate(BaseModel):
    """PATCH /auth/me — only the fields present are applied."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    date_of_birth: date | None = None
    default_currency: str | None = Field(default=None, min_length=3, max_length=3, pattern="^[A-Za-z]{3}$")

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str | None) -> str | None:
        if value is not None:
            value = value.strip()
            if not value:
                raise ValueError("name must not be blank")
        return value


class ResetDataRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class ResetDataOut(BaseModel):
    deleted: dict[str, int]


class ChangeCredentialsRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=128)
    new_username: str | None = None

    @field_validator("new_username")
    @classmethod
    def _new_username(cls, value: str | None) -> str | None:
        return None if value is None else normalize_username(value)
