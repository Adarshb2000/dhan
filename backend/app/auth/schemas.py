"""Auth request/response schemas."""

import unicodedata
import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.auth.usernames import normalize_username


# The looks the frontend ships (frontend/src/styles/tokens/*.css) and the modes it can apply.
ThemeName = Literal["ledger", "fintech", "swiss", "soft", "classic"]
ThemeMode = Literal["light", "dark", "system"]


class AuthConfig(BaseModel):
    allow_signup: bool
    mail_enabled: bool = False
    # Server email is set up (SMTP_HOST, SMTP_FROM and PUBLIC_URL), and passkeys can be used on PUBLIC_URL.
    email_enabled: bool = False
    passkeys_enabled: bool = False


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
    # The browser's random id (localStorage "paisa-device"), for the new sign-in alert.
    device_id: str | None = Field(default=None, max_length=100)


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
    # Plain strings on purpose: a value that was valid once and is later removed from the lists must not turn
    # GET /auth/me into a 500. ProfileUpdate (below) is where the lists are enforced.
    theme_name: str | None = None
    theme_mode: str | None = None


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
    # Present and null clears the saved choice; absent leaves it alone.
    theme_name: ThemeName | None = None
    theme_mode: ThemeMode | None = None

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


# Longer than any field below. Such a value is not cleaned: the field's own limit refuses it, and walking megabytes of
# text from an anonymous caller would block the event loop.
_CLEAN_MAX = 2_000
# Embeddings, overrides and isolates: they can make text read differently from what it is.
_BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _storable(value: object) -> object:
    """Drop what is not text: control characters (PostgreSQL refuses NUL), lone surrogates and bidi controls. Line
    breaks stay, and so do the joiners that Indian scripts need."""
    if not isinstance(value, str) or len(value) > _CLEAN_MAX:
        return value
    return "".join(
        c for c in value if c in "\n\t" or (unicodedata.category(c) not in ("Cc", "Cs") and c not in _BIDI_CONTROLS)
    ).strip()


class AccessRequestIn(BaseModel):
    email: EmailStr = Field(max_length=255)
    name: str = Field(min_length=1, max_length=100)
    message: str | None = Field(default=None, max_length=500)

    _clean_message = field_validator("message", mode="before")(_storable)

    @field_validator("name", mode="before")
    @classmethod
    def _name_is_one_line(cls, value: object) -> object:
        value = _storable(value)
        if not isinstance(value, str) or len(value) > _CLEAN_MAX:
            return value
        if all(unicodedata.category(c) == "Cf" or c.isspace() for c in value):
            return ""  # only invisible characters: refused like an empty name
        return " ".join(value.split())


class PasswordRequestIn(BaseModel):
    identifier: str = Field(min_length=1, max_length=255)

    _clean_identifier = field_validator("identifier", mode="before")(_storable)


class RequestReceived(BaseModel):
    detail: str


class LinkTokenIn(BaseModel):
    token: str = Field(min_length=1, max_length=200)


class LinkInfoOut(BaseModel):
    purpose: Literal["welcome", "reset"]
    username: str
    name: str


class LinkUseIn(BaseModel):
    token: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=8, max_length=128)
    device_id: str | None = Field(default=None, max_length=100)


# --- passkeys (24.2) ---------------------------------------------------------------


class PasswordIn(BaseModel):
    password: str = Field(min_length=1, max_length=255)


class PasskeyRegisterOptionsOut(BaseModel):
    options: dict
    # HKDF salt for this passkey's mail key wrap, base64. Not secret.
    prf_salt: str


class PasskeyRegisterIn(BaseModel):
    # The credential as the browser made it, with binary fields base64url (id, rawId, response.*).
    credential: dict
    name: str | None = Field(default=None, max_length=60)
    # The mail key wrapped by this passkey's PRF output (base64) and the key it holds. Both or neither.
    mail_key_id: uuid.UUID | None = None
    mail_key_wrapped: str | None = Field(default=None, max_length=2048)


class PasskeyLoginIn(BaseModel):
    credential: dict
    device_id: str | None = Field(default=None, max_length=100)


class PasskeyOut(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    last_used_at: datetime | None
    # True when this passkey also opens the Inbox (it holds a wrap of the current mail key).
    opens_inbox: bool


class PasskeyWrapIn(BaseModel):
    mail_key_id: uuid.UUID
    mail_key_wrapped: str = Field(min_length=1, max_length=2048)


class PasskeyRenameIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class PasskeySignInOut(BaseModel):
    """What the browser needs to open the Inbox with this passkey. Nulls: sign-in only, or the wrap was stale."""

    id: uuid.UUID
    prf_salt: str | None = None
    mail_key_id: str | None = None
    mail_key_wrapped: str | None = None


class PasskeyTokenOut(TokenOut):
    passkey: PasskeySignInOut
