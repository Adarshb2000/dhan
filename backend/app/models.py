"""All SQLAlchemy 2.0 models — every table from docs/plan/01-database-schema.md.

Balance is COMPUTED on read, never stored (Invariant 1). No current_balance column.
Spend aggregation reads the component_net_amounts view (Invariant 2).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PGUUID
from sqlalchemy.orm import Mapped, deferred, mapped_column, relationship

from app.database import Base

# The component_net_amounts view (Invariant 2: all spend aggregation reads this).
# It lives on its OWN MetaData() — never Base.metadata — so that
# Base.metadata.create_all (used by the test harness) does not try to create
# the view as a table. The view itself is created by raw SQL in migration
# 0001_initial, and tests re-create it via the DDL in tests/conftest.py.
view_metadata = MetaData()

component_net_amounts = Table(
    "component_net_amounts",
    view_metadata,
    Column("component_id", PGUUID(as_uuid=True), primary_key=True),
    Column("transaction_id", PGUUID(as_uuid=True)),
    Column("category_id", PGUUID(as_uuid=True)),
    Column("net_amount", Numeric(15, 2)),
    Column("gross_amount", Numeric(15, 2)),
)


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    # Login name, stored lowercase (^[a-z0-9][a-z0-9._-]{2,31}$).
    username: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    # Optional profile field; unique when present. Not used to log in.
    email: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True, index=True)
    # bcrypt hash of the user's login password
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    # name + date_of_birth are used to guess passwords on locked bank-statement PDFs,
    # NOT to infer the user's own login password.
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    date_of_birth: Mapped[date | None] = mapped_column(Date, nullable=True)
    default_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Embedded in the JWT as "ver"; bumping it ends every session of the user.
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # NULL until the user finishes or skips the first sign-in Set up page.
    setup_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Mail key pair (Phase 12). The public key seals incoming mail; the private key is wrapped by a key
    # derived from the login password and only ever unwrapped in the browser. See app/mail/crypto.py.
    mail_key_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    mail_public_key: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    mail_key_wrapped: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    mail_key_salt: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    mail_key_iterations: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Phase 20. Which version of the default categories and tags this user has been given (seed.DEFAULTS_VERSION).
    # Set once, never moved back: a default the user deleted or renamed after that is never added again.
    defaults_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # Set when the Budgets page first tried to make starter budgets for this user (done once, never again).
    budgets_auto_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Phase 21. The look the user chose (allowed values: ThemeName / ThemeMode in app/auth/schemas.py). NULL = never chose:
    # the app then shows Ledger in System mode. Stored here so the choice follows the user across devices.
    theme_name: Mapped[str | None] = mapped_column(String(16), nullable=True)
    theme_mode: Mapped[str | None] = mapped_column(String(8), nullable=True)

    @property
    def setup_completed(self) -> bool:
        return self.setup_completed_at is not None

    accounts: Mapped[list[Account]] = relationship(back_populates="user", cascade="all, delete-orphan")
    categories: Mapped[list[Category]] = relationship(back_populates="user", cascade="all, delete-orphan")
    tags: Mapped[list[Tag]] = relationship(back_populates="user", cascade="all, delete-orphan")
    transactions: Mapped[list[Transaction]] = relationship(back_populates="user", cascade="all, delete-orphan")
    budgets: Mapped[list[Budget]] = relationship(back_populates="user", cascade="all, delete-orphan")
    ai_tasks: Mapped[list[AITask]] = relationship(back_populates="user", cascade="all, delete-orphan")


class AccessRequest(Base):
    """A public request for an admin (Phase 23): "give me an account" or "I forgot my password". An admin handles it on
    the Users page. A reset request is stored only when it matched an account; ``identifier`` is what was typed."""

    __tablename__ = "access_requests"
    __table_args__ = (
        CheckConstraint("kind IN ('access', 'password_reset')", name="ck_access_requests_kind"),
        CheckConstraint("status IN ('pending', 'done', 'dismissed')", name="ck_access_requests_status"),
        # One pending request per person. The insert is ON CONFLICT DO NOTHING, so these also settle races.
        Index(
            "uq_access_requests_pending_email", "email", unique=True,
            postgresql_where=text("status = 'pending' AND kind = 'access'"),
        ),
        Index(
            "uq_access_requests_pending_user", "user_id", unique=True,
            postgresql_where=text("status = 'pending' AND kind = 'password_reset'"),
        ),
        Index("ix_access_requests_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    identifier: Mapped[str | None] = mapped_column(String(255), nullable=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending", server_default=text("'pending'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    handled_by: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class PasswordLink(Base):
    """A set-password link emailed to a user (Phase 24.1). Only the SHA-256 of the token is stored; the token itself
    travels in the URL fragment. Works once, until ``expires_at``."""

    __tablename__ = "password_links"
    __table_args__ = (
        CheckConstraint("purpose IN ('welcome', 'reset')", name="ck_password_links_purpose"),
        Index("ix_password_links_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    purpose: Mapped[str] = mapped_column(String(8), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class KnownDevice(Base):
    """A browser a user has signed in from (Phase 24.1), for the new sign-in alert. ``device_hash`` is the SHA-256 of
    the user id and the browser's random device id. ``alerted_at`` is when a new-device alert was sent for this row."""

    __tablename__ = "known_devices"
    __table_args__ = (UniqueConstraint("user_id", "device_hash", name="uq_known_devices_user_device"),)

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    device_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    user_agent: Mapped[str | None] = mapped_column(String(200), nullable=True)
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Passkey(Base):
    """A WebAuthn credential (Phase 24.2). ``prf_salt`` is the HKDF salt for the key that wraps the user's mail
    private key; ``mail_key_wrapped`` is that wrap (made in the browser from the authenticator's PRF output, which the
    server never sees) and ``mail_key_id`` the key it holds. Null: this passkey signs in but does not open the Inbox."""

    __tablename__ = "passkeys"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    credential_id: Mapped[bytes] = mapped_column(LargeBinary, unique=True, nullable=False)
    public_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sign_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    transports: Mapped[str | None] = mapped_column(String(100), nullable=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    prf_salt: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    mail_key_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    mail_key_wrapped: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)


class WebauthnChallenge(Base):
    """A challenge handed to a browser, kept for 5 minutes and used once. In the database, not in memory, so the
    request that verifies it may reach another worker than the one that made it. ``user_id`` is set for a
    registration; ``prf_salt`` is the salt that registration offered."""

    __tablename__ = "webauthn_challenges"
    __table_args__ = (CheckConstraint("kind IN ('register', 'login')", name="ck_webauthn_challenges_kind"),)

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    challenge: Mapped[bytes] = mapped_column(LargeBinary, unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    prf_salt: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        Index("ix_accounts_user_id", "user_id"),
        Index("ix_accounts_user_type", "user_id", "type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    type: Mapped[str] = mapped_column(
        Enum("bank", "credit_card", "wallet", "cash", "splits", "brokerage", "deposit", name="account_type"),
        nullable=False,
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    last_four_digits: Mapped[str | None] = mapped_column(String(4), nullable=True)
    # Broker client ID (Zerodha: AB1234), upper case; brokerage accounts only.
    client_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Other card numbers billed to this account (add-on cards); matches only, last_four_digits stays the main one.
    other_last_fours: Mapped[list[str]] = mapped_column(
        ARRAY(String(4)), nullable=False, default=list, server_default=text("'{}'")
    )
    bank_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    opening_balance: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    # Cash accounts: what the user keeps on hand; the month's "Cash spent, not itemised" line leaves this much.
    cash_kept: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0, server_default=text("0"))
    icon: Mapped[str | None] = mapped_column(String(50), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user: Mapped[User] = relationship(back_populates="accounts")


class Category(Base):
    __tablename__ = "categories"
    __table_args__ = (
        Index("ix_categories_user_id", "user_id"),
        Index("ix_categories_path", "path"),
        Index("ix_categories_parent_id", "parent_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("categories.id", ondelete="CASCADE"), nullable=True)
    # Materialized path: "expenses/essentials/groceries"
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    spending_limit: Mapped[float | None] = mapped_column(Numeric(15, 2), nullable=True)
    spending_limit_period: Mapped[str | None] = mapped_column(
        Enum("monthly", "weekly", "yearly", name="spending_limit_period"),
        nullable=True,
    )
    is_leaf: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    icon: Mapped[str | None] = mapped_column(String(16), nullable=True)  # one emoji
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user: Mapped[User] = relationship(back_populates="categories")
    parent: Mapped[Category | None] = relationship(remote_side=[id], back_populates="children")
    children: Mapped[list[Category]] = relationship(back_populates="parent")


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        Index("ix_transactions_user_id", "user_id"),
        Index("ix_transactions_date", "date"),
        Index("ix_transactions_user_date", "user_id", "date"),
        Index("ix_transactions_source_account_id", "source_account_id"),
        Index("ix_transactions_destination_account_id", "destination_account_id"),
        Index("ix_transactions_status", "status"),
        Index("ix_transactions_ai_task_id", "ai_task_id"),
        Index("ix_transactions_statement_import_id", "statement_import_id"),
        CheckConstraint("time_precision IN ('second', 'minute', 'day')", name="ck_transactions_time_precision"),
        CheckConstraint(
            "category_source IN ('history', 'rule', 'llm', 'llm_abstain', 'fallback', 'manual', 'receipt')",
            name="ck_transactions_category_source",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    total_amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    exchange_rate: Mapped[float] = mapped_column(Numeric(12, 6), nullable=False, default=1.0)
    type: Mapped[str] = mapped_column(
        Enum("expense", "income", "transfer", "casino_bet", name="transaction_type"),
        nullable=False,
    )
    source_account_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    destination_account_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        Enum("confirmed", "pending_review", "discarded", name="transaction_status"),
        nullable=False,
        default="confirmed",
    )
    ai_source: Mapped[str] = mapped_column(
        Enum("manual", "sms", "email", "receipt", "casino", "statement", name="ai_source"),
        nullable=False,
        default="manual",
    )
    ai_confidence: Mapped[float | None] = mapped_column(Numeric(3, 2), nullable=True)
    ai_task_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("ai_tasks.id", ondelete="SET NULL"), nullable=True)
    # The bank statement import that created this row (Review groups by it); NULL for everything else.
    statement_import_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("statement_imports.id", ondelete="SET NULL"), nullable=True
    )
    # How exact the time in ``date`` is: 'second' | 'minute' | 'day' (a day-only date is stored at noon IST), and where it
    # came from (sms_body, sms_received, mail_body, mail_date, mail_received, receipt_print, statement, manual); NULL = unknown.
    time_precision: Mapped[str] = mapped_column(String(6), nullable=False, default="day", server_default=text("'day'"))
    time_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Who chose the categories (Phase 22.13): history | rule | llm | llm_abstain | fallback | receipt | manual (the user
    # edited them); NULL = not recorded (older rows, transfers, rows restored from a snapshot).
    category_source: Mapped[str | None] = mapped_column(String(12), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Phase 19.1: set on a transfer made by pairing two legs (or one leg and a card), holding what undo needs; set on a
    # reward income made by a card payment ({"reward_of": id}); {"declined": true} once the user refused a pairing.
    pair_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    user: Mapped[User] = relationship(back_populates="transactions")
    components: Mapped[list[TransactionComponent]] = relationship(
        back_populates="transaction", cascade="all, delete-orphan"
    )
    transaction_tags: Mapped[list[TransactionTag]] = relationship(
        back_populates="transaction", cascade="all, delete-orphan"
    )
    splits: Mapped[list[Split]] = relationship(back_populates="transaction", cascade="all, delete-orphan")


class TransactionComponent(Base):
    __tablename__ = "transaction_components"
    __table_args__ = (
        Index("ix_transaction_components_transaction_id", "transaction_id"),
        Index("ix_transaction_components_category_id", "category_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("categories.id", ondelete="SET NULL"), nullable=True
    )
    amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)

    transaction: Mapped[Transaction] = relationship(back_populates="components")
    splits: Mapped[list[Split]] = relationship(back_populates="component")


class Tag(Base):
    __tablename__ = "tags"
    __table_args__ = (
        Index("ix_tags_user_id", "user_id"),
        UniqueConstraint("user_id", "name", name="uq_tags_user_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    color: Mapped[str] = mapped_column(String(7), nullable=False, default="#FF6B6B")
    icon: Mapped[str | None] = mapped_column(String(16), nullable=True)  # one emoji
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user: Mapped[User] = relationship(back_populates="tags")


class TransactionTag(Base):
    __tablename__ = "transaction_tags"

    transaction_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    tag_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True
    )

    transaction: Mapped[Transaction] = relationship(back_populates="transaction_tags")
    tag: Mapped[Tag] = relationship()


class Budget(Base):
    __tablename__ = "budgets"
    __table_args__ = (
        Index("ix_budgets_user_id", "user_id"),
        Index("ix_budgets_user_active", "user_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    period_type: Mapped[str] = mapped_column(
        Enum("daily", "weekly", "biweekly", "monthly", "quarterly", "half_yearly", "yearly", name="budget_period_type"),
        nullable=False,
    )
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    user: Mapped[User] = relationship(back_populates="budgets")
    budget_categories: Mapped[list[BudgetCategory]] = relationship(
        back_populates="budget", cascade="all, delete-orphan"
    )


class BudgetCategory(Base):
    __tablename__ = "budget_categories"

    budget_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("budgets.id", ondelete="CASCADE"), primary_key=True
    )
    category_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("categories.id", ondelete="CASCADE"), primary_key=True
    )

    budget: Mapped[Budget] = relationship(back_populates="budget_categories")
    category: Mapped[Category] = relationship()


class Split(Base):
    __tablename__ = "splits"
    __table_args__ = (
        Index("ix_splits_transaction_id", "transaction_id"),
        Index("ix_splits_component_id", "component_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False
    )
    component_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transaction_components.id", ondelete="CASCADE"), nullable=True
    )
    person_name: Mapped[str] = mapped_column(String(100), nullable=False)
    amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    type: Mapped[str] = mapped_column(Enum("owed_to_me", "i_owe", name="split_type"), nullable=False)
    is_settled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    settled_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    notes: Mapped[str | None] = mapped_column(String(255), nullable=True)

    transaction: Mapped[Transaction] = relationship(back_populates="splits")
    component: Mapped[TransactionComponent | None] = relationship(back_populates="splits")


def _default_task_model(context) -> str:
    return "ocr" if context.get_current_parameters().get("type") == "receipt" else "text"


class AITask(Base):
    __tablename__ = "ai_tasks"
    __table_args__ = (
        Index("ix_ai_tasks_user_id", "user_id"),
        Index("ix_ai_tasks_status", "status"),
        Index("ix_ai_tasks_queued", "status", "created_at"),
        Index("ix_ai_tasks_queue_order", "status", "priority", "created_at"),
        Index("ix_ai_tasks_model_waiting", "model", "queued_at", postgresql_where=text("status = 'queued'")),
        CheckConstraint("model IN ('text', 'ocr')", name="ck_ai_tasks_model"),
        Index("ix_ai_tasks_statement_import_id", "statement_import_id"),
        Index("ix_ai_tasks_mail_import_id", "mail_import_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    type: Mapped[str] = mapped_column(Enum("sms", "email", "receipt", "statement_page", name="ai_task_type"), nullable=False)
    # Claim order: lower first. 0 for live work, 1 for bulk (imported mail), so an import never delays a live SMS.
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    # The model the task needs next ('text' or 'ocr'): the worker keeps one loaded and claims for it first.
    # A receipt starts at 'ocr' and moves to 'text' once its text is read; everything else is 'text'.
    model: Mapped[str] = mapped_column(String(4), nullable=False, default=_default_task_model)
    # A receipt's text between the two stages. Private content: never logged, erased on completion or failure.
    ocr_text: Mapped[str | None] = deferred(mapped_column(Text, nullable=True))
    # When the task last began waiting for its current model. created_at keeps the queue order; this is the
    # "how long has it waited" clock, restarted when a receipt moves to the text model.
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    raw_input: Mapped[str | None] = mapped_column(Text, nullable=True)
    parsed_result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(
        Enum("queued", "processing", "completed", "failed", name="ai_task_status"),
        nullable=False,
        default="queued",
    )
    confidence: Mapped[float | None] = mapped_column(Numeric(3, 2), nullable=True)
    linked_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True
    )
    matched_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A statement_page task belongs to the bank statement import whose page it reads.
    statement_import_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("statement_imports.id", ondelete="CASCADE"), nullable=True
    )
    # The mail import that stored the message this task reads (and the receipts chained from it): the Processing batch.
    mail_import_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("mail_imports.id", ondelete="SET NULL"), nullable=True
    )

    user: Mapped[User] = relationship(back_populates="ai_tasks")


class Receipt(Base):
    __tablename__ = "receipts"
    __table_args__ = (
        Index("ix_receipts_ai_task_id", "ai_task_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    ai_task_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_tasks.id", ondelete="CASCADE"), nullable=False
    )
    # NULL once a locked receipt was discarded (its file is deleted).
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    file_type: Mapped[str] = mapped_column(Enum("pdf", "image", name="receipt_file_type"), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    ocr_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_password_protected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # password_used stored in plaintext — deliberately. It's derived from the user's
    # own name/DOB (used to guess bank-statement PDF passwords), not a real secret.
    password_used: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # True while a locked PDF waits for the user to type its password (Review > Needs a password).
    needs_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))


class CurrencyRate(Base):
    __tablename__ = "currency_rates"
    __table_args__ = (
        UniqueConstraint("base_currency", "target_currency", "fetched_at", name="uq_currency_base_target_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    target_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    rate: Mapped[float] = mapped_column(Numeric(12, 6), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CasinoSession(Base):
    __tablename__ = "casino_sessions"
    __table_args__ = (
        Index("ix_casino_sessions_user_id", "user_id"),
        Index("ix_casino_sessions_user_month", "user_id", "month"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    month: Mapped[date] = mapped_column(Date, nullable=False)
    leisure_cap_snapshot: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    winnings_cap: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    total_wagered: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    total_won_lost: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CasinoBet(Base):
    __tablename__ = "casino_bets"
    __table_args__ = (
        Index("ix_casino_bets_session_id", "session_id"),
        Index("ix_casino_bets_settled_transaction_id", "settled_transaction_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    session_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("casino_sessions.id", ondelete="CASCADE"), nullable=False
    )
    game: Mapped[str] = mapped_column(Enum("blackjack", "roulette", name="casino_game"), nullable=False)
    stake: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    outcome: Mapped[str | None] = mapped_column(Enum("win", "loss", "push", name="casino_outcome"), nullable=True)
    payout: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    settled_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Holding(Base):
    """What a brokerage account holds NOW (snapshot, not a trade history)."""

    __tablename__ = "holdings"
    __table_args__ = (
        UniqueConstraint("account_id", "isin", name="uq_holdings_account_isin"),
        Index("ix_holdings_user_id", "user_id"),
        Index("ix_holdings_isin", "isin"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    isin: Mapped[str] = mapped_column(String(12), nullable=False)
    symbol: Mapped[str | None] = mapped_column(String(100), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    asset_class: Mapped[str] = mapped_column(
        Enum("equity", "mutual_fund", "etf", "bond", "other", name="asset_class"), nullable=False
    )
    quantity: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    avg_cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    as_of: Mapped[date] = mapped_column(Date, nullable=False)
    import_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("holding_imports.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class HoldingImport(Base):
    __tablename__ = "holding_imports"
    __table_args__ = (Index("ix_holding_imports_user_id", "user_id"),)

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # Null only for a statement section that matched no account; applying needs one.
    account_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=True)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    as_of: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(
        Enum("pending_review", "applied", "discarded", "needs_password", name="holding_import_status"),
        nullable=False,
        default="pending_review",
    )
    rows: Mapped[list] = mapped_column(JSONB, nullable=False)
    warnings: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Email statements: the stored attachment (needs_password keeps it until unlocked) and context.
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    email_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    section_label: Mapped[str | None] = mapped_column(String(60), nullable=True)
    sender_domain: Mapped[str | None] = mapped_column(String(100), nullable=True)


_NIL_UUID = "'00000000-0000-0000-0000-000000000000'::uuid"


class HoldingTrade(Base):
    """One security's delivery trade read from an e-contract note (Phase 22.22). Holdings stay snapshots; an applied
    trade moves the holding until the next snapshot, which replaces the holdings and re-applies the later trades."""

    __tablename__ = "holding_trades"
    __table_args__ = (
        Index("ix_holding_trades_user_id", "user_id"),
        Index("ix_holding_trades_account_date", "account_id", "trade_date"),
        # A note mailed twice books once. An unassigned trade (no account yet) counts as one account of its own.
        Index(
            "uq_holding_trades_note",
            "user_id",
            text(f"coalesce(account_id, {_NIL_UUID})"),
            "contract_note_no",
            "symbol",
            "side",
            unique=True,
        ),
        CheckConstraint("side IN ('buy', 'sell')", name="ck_holding_trades_side"),
        CheckConstraint("status IN ('applied', 'held', 'undone', 'superseded')", name="ck_holding_trades_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    account_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=True)
    isin: Mapped[str | None] = mapped_column(String(12), nullable=True)
    symbol: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    side: Mapped[str] = mapped_column(String(4), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    prev_avg_cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)  # the holding's cost before this trade (undo)
    contract_note_no: Mapped[str] = mapped_column(String(60), nullable=False)
    client_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    task_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("ai_tasks.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(30), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StatementImport(Base):
    """A bank statement file (CSV or Excel) waiting to become transactions.

    The file's cells and the parsed rows are JSONB on this row, not a child table: an import holds at most
    5000 rows, is only ever read, re-parsed (a new mapping) or applied as a whole, and no row is queried on
    its own. One row, one transaction to lock for apply, and a mapping change is a single UPDATE.
    """

    __tablename__ = "statement_imports"
    __table_args__ = (
        Index("ix_statement_imports_user_id", "user_id"),
        Index("ix_statement_imports_batch_id", "batch_id"),
        UniqueConstraint("user_id", "account_id", "file_sha256", name="uq_statement_imports_user_account_sha"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_type: Mapped[str] = mapped_column(String(10), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        Enum("pending_review", "applied", "discarded", "needs_password", "processing", name="statement_import_status"),
        nullable=False,
        default="pending_review",
    )
    # Big JSONB, so deferred: list and summary queries do not drag them in. ``cells`` (the file as rows of
    # strings) is only needed while the import is pending and is emptied on apply and discard; a reopened import
    # is read again from the file the user uploads again.
    cells: Mapped[list] = deferred(mapped_column(JSONB, nullable=False))
    mapping: Mapped[dict] = mapped_column(JSONB, nullable=False)
    rows: Mapped[list] = deferred(mapped_column(JSONB, nullable=False, default=list))  # normalized rows, skipped ones included
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))  # rows that become transactions
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)  # counts, once applied
    # A PDF statement is kept (unprotected once opened) until the import is applied or discarded.
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Phase 22: the imports of one multi-file upload share a batch id (no batch table; all of them are one user's, one account's).
    batch_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    # sha256 of the normalised header row; the key a remembered column layout is found by. NULL: no header row known.
    layout_signature: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Where the mapping came from: detected from the file, saved (a remembered layout of this account), or user (edited).
    mapping_source: Mapped[str] = mapped_column(String(8), nullable=False, default="detected", server_default=text("'detected'"))


class StatementLayout(Base):
    """The columns a user last chose for one account and one header layout (Phase 22). Positions and the Dr/Cr
    setting only: no cell contents, no amounts. It only ever pre-fills a preview; nothing is added without a press."""

    __tablename__ = "statement_layouts"
    __table_args__ = (
        Index("ix_statement_layouts_user_id", "user_id"),
        UniqueConstraint("account_id", "signature", name="uq_statement_layouts_account_signature"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    signature: Mapped[str] = mapped_column(String(64), nullable=False)
    mapping: Mapped[dict] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class SecurityPrice(Base):
    """End-of-day public market price. Global (not per user)."""

    __tablename__ = "security_prices"

    isin: Mapped[str] = mapped_column(String(12), primary_key=True)
    price_date: Mapped[date] = mapped_column(Date, primary_key=True)
    close: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    source: Mapped[str] = mapped_column(String(10), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class JobRun(Base):
    """Last-run marker per named background job / rate limit key."""

    __tablename__ = "job_runs"

    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    last_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class UserSecret(Base):
    """A remembered document password (PAN or PDF password), Fernet-encrypted. Plaintext is never stored."""

    __tablename__ = "user_secrets"
    __table_args__ = (UniqueConstraint("user_id", "kind", "label", name="uq_user_secrets_user_kind_label"),)

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(Enum("pan", "pdf_password", name="user_secret_kind"), nullable=False)
    label: Mapped[str] = mapped_column(String(60), nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    hint: Mapped[str] = mapped_column(String(12), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MailAlias(Base):
    """A random forwarding address local part. A user has at most one active (not revoked) alias."""

    __tablename__ = "mail_aliases"
    __table_args__ = (
        Index(
            "uq_mail_aliases_active_user", "user_id", unique=True, postgresql_where=text("revoked_at IS NULL")
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    local_part: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class InboxMessage(Base):
    """One received mail, sealed to the user's public key. Sender, subject, body and attachment
    names exist only inside the sealed parts; the plaintext columns here are deliberately minimal."""

    __tablename__ = "inbox_messages"
    __table_args__ = (
        UniqueConstraint("user_id", "message_id_hash", name="uq_inbox_messages_user_message_id"),
        Index("ix_inbox_messages_user_received", "user_id", text("received_at DESC")),
    )

    # Also bound into the AAD of both sealed parts.
    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    alias_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("mail_aliases.id", ondelete="CASCADE"), nullable=False
    )
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    # The user's mail key at sealing time. A different users.mail_key_id means the message is locked.
    key_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(
        Enum("forwarding_confirmation", "mail", name="inbox_message_kind"), nullable=False, default="mail"
    )
    meta_sealed: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    raw_sealed: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # HMAC-SHA256 of the Message-ID header (keyed from SECRETS_KEY), only used to drop duplicates.
    message_id_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # TLS version negotiated by the sending server ("TLSv1.3"), "none" for plain SMTP, NULL when the
    # message did not arrive over SMTP (Cloudflare Worker) or predates this column. Plain metadata.
    transport_tls: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # How the message got here: "smtp", "cloudflare" or "import" (an exported mailbox). NULL on older rows.
    source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ai_task_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("ai_tasks.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        Enum("stored", "queued", "processed", "ignored", "failed", name="inbox_message_status"),
        nullable=False,
        default="stored",
    )


class MailImport(Base):
    """One import of old mail from an uploaded export (.mbox or .eml files). Counters and fixed reason
    texts only: no file names, no addresses, no content. The uploaded files live under
    DATA_DIR/mail-imports/{user}/{id}/ until the job ends."""

    __tablename__ = "mail_imports"
    __table_args__ = (Index("ix_mail_imports_user_created", "user_id", text("created_at DESC")),)

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # uploading, queued, running, done, failed, cancelled
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="queued")
    kind: Mapped[str] = mapped_column(String(4), nullable=False, default="mbox", server_default=text("'mbox'"))  # mbox, eml or zip
    file_sizes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))  # declared bytes per file
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    stored: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    duplicate: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    skipped_reasons: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    # Messages already handled (counters are flushed together with it), so a restart resumes here.
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TransactionEvidence(Base):
    """One source document that fed a transaction (Phase 18): an SMS, a mail, a statement row (a receipt in 18.2).

    ``link`` is 'primary' for the document that created the transaction and 'duplicate' for a copy that was
    recognised as the same and added to it. ``merge`` holds what undo needs for a duplicate (the transaction the
    copy would have been, or the one that was removed). Keys: ``rrn`` (bank text only, by regex) and
    ``content_hash`` (keyed HMAC of the normalised text). ``separated`` marks a copy the user pulled apart again:
    it no longer takes part in key matching. Never holds message text."""

    __tablename__ = "transaction_evidence"
    __table_args__ = (
        Index("ix_transaction_evidence_transaction", "transaction_id"),
        Index("ix_transaction_evidence_task", "task_id"),
        Index("ix_transaction_evidence_user_rrn", "user_id", "rrn", postgresql_where=text("rrn IS NOT NULL")),
        Index("ix_transaction_evidence_user_hash", "user_id", "content_hash", postgresql_where=text("content_hash IS NOT NULL")),
        Index("ix_transaction_evidence_user_amount", "user_id", "amount", "occurred_at"),
        # The backstop for two copies booked at once: one live primary per UPI key. A receipt's reference is read by
        # OCR and is only ever compared for equality: it never owns the key.
        Index(
            "uq_transaction_evidence_upi_key", "user_id", "rrn", "amount", "direction", unique=True,
            postgresql_where=text("rrn IS NOT NULL AND link = 'primary' AND NOT separated AND kind <> 'receipt'"),
        ),
        CheckConstraint("kind IN ('sms', 'email', 'receipt', 'statement_row')", name="ck_transaction_evidence_kind"),
        CheckConstraint("link IN ('primary', 'duplicate', 'transfer_leg')", name="ck_transaction_evidence_link"),
        CheckConstraint("direction IN ('debit', 'credit')", name="ck_transaction_evidence_direction"),
        CheckConstraint("time_precision IN ('second', 'minute', 'day')", name="ck_transaction_evidence_precision"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    transaction_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(14), nullable=False)
    link: Mapped[str] = mapped_column(String(16), nullable=False, default="primary", server_default=text("'primary'"))
    separated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    task_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("ai_tasks.id", ondelete="SET NULL"), nullable=True)
    statement_import_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("statement_imports.id", ondelete="SET NULL"), nullable=True
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    direction: Mapped[str] = mapped_column(String(6), nullable=False)
    account_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    last_four: Mapped[str | None] = mapped_column(String(4), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    time_precision: Mapped[str] = mapped_column(String(6), nullable=False, default="day")
    time_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # when the document arrived
    merchant: Mapped[str | None] = mapped_column(String(500), nullable=True)  # the counterparty text, for the Review card
    rrn: Mapped[str | None] = mapped_column(String(12), nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    file_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)  # receipts (18.2)
    method: Mapped[str | None] = mapped_column(String(7), nullable=True)  # receipts (18.2): card | upi | cash | unknown
    # Phase 19.1, from fixed text rules only: 'card' (a card-bill payment word), 'biller' (a generic bill-pay word:
    # BillDesk, BBPS) or 'received' (a card statement's payment-received wording); and a card last four the text names.
    pay_marker: Mapped[str | None] = mapped_column(String(8), nullable=True)
    named_last_four: Mapped[str | None] = mapped_column(String(4), nullable=True)
    # A possible duplicate (bank to bank): the other transaction and the reason, until the user decides.
    possible_of: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True)
    possible_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Phase 22.16: this document's account came only from a sender link (a wallet read: the mail carried no number).
    via_sender: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    merge: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class TransferSuggestion(Base):
    """A possible internal transfer waiting for the user's answer (Phase 19.1): ``tx_id`` and ``other_id`` may be the
    two legs of one move between the user's own accounts. ``other_id`` is NULL for "looks like a card bill payment,
    which card?". Deleted when answered, and with either transaction."""

    __tablename__ = "transfer_suggestions"
    __table_args__ = (
        Index("ix_transfer_suggestions_user", "user_id"),
        Index("ix_transfer_suggestions_other", "other_id"),
        Index("uq_transfer_suggestions_pair", "tx_id", "other_id", unique=True, postgresql_where=text("other_id IS NOT NULL")),
        Index("uq_transfer_suggestions_pick", "tx_id", unique=True, postgresql_where=text("other_id IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    tx_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False)
    other_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), nullable=True)
    rule: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str] = mapped_column(String(300), nullable=False)
    reward_amount: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class FixedDeposit(Base):
    """A fixed deposit (Phase 19.2): the terms read from an FD advice, and where it stands.

    ``status``: ``review`` (the advice failed a check, or could be a deposit already added: nothing is booked and no
    account exists yet), ``awaiting_source`` (read and checked, the deposit account exists, the bank debit that funded
    it is not known yet), ``open`` (funded), ``matured`` (the maturity credit was booked) or ``closed`` (the user
    closed it). Its money lives on its own ``deposit`` account: the balance comes from transfers, never from here.
    ``pair_snapshot`` on the funding and the maturity transaction holds what undo needs. ``review_fields`` is
    what the advice said (editable in Review); ``validated_by`` says who vouched for the amounts."""

    __tablename__ = "fixed_deposits"
    __table_args__ = (
        Index("ix_fixed_deposits_user", "user_id"),
        Index("uq_fixed_deposits_account", "account_id", unique=True, postgresql_where=text("account_id IS NOT NULL")),
        Index("ix_fixed_deposits_task", "advice_task_id"),
        CheckConstraint("status IN ('review', 'awaiting_source', 'open', 'matured', 'closed')", name="ck_fixed_deposits_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    account_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="review", server_default=text("'review'"))
    validated_by: Mapped[str | None] = mapped_column(String(8), nullable=True)  # advice | user
    review_reason: Mapped[str | None] = mapped_column(String(600), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR", server_default=text("'INR'"))
    bank_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    number_last4: Mapped[str | None] = mapped_column(String(4), nullable=True)
    number_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)  # keyed hash of the whole number, never the number
    principal: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    maturity_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    maturity_amount: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    rate: Mapped[Decimal | None] = mapped_column(Numeric(6, 3), nullable=True)
    period_text: Mapped[str | None] = mapped_column(String(60), nullable=True)
    maturity_instruction: Mapped[str | None] = mapped_column(String(120), nullable=True)
    renew: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Interest is paid out during the term (monthly, quarterly...): the maturity amount is the principal.
    interest_payout: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # A renewal advice (it moves no money, never a new deposit): ``renewal_of`` is the open deposit it renews, if known.
    is_renewal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    renewal_of: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("fixed_deposits.id", ondelete="SET NULL"), nullable=True)
    renewals: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # What undo of the last renewal or of a close needs: {"renew": {previous terms, interest_tx_id}, "closed": {"from": status}}.
    undo_state: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    source_account_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    funding_tx_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True)
    maturity_tx_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True)
    # A credit that looks like this deposit closing early or off its date: Review asks, nothing is booked.
    closure_tx_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True)
    advice_task_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("ai_tasks.id", ondelete="SET NULL"), nullable=True)
    source_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)  # the advice's file (or mail text), to recognise a copy
    review_fields: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class DuplicatePair(Base):
    """A pair of transactions the user decided are different purchases: never flagged as a possible duplicate again."""

    __tablename__ = "duplicate_pairs"
    __table_args__ = (
        UniqueConstraint("user_id", "tx_low", "tx_high", name="uq_duplicate_pairs"),
        CheckConstraint("tx_low < tx_high", name="ck_duplicate_pairs_order"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    tx_low: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False)
    tx_high: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class TrustedSender(Base):
    """What Paisa has learned about one sender of model-read messages (Phase 22.5). ``sender_hash`` is a keyed hash of the
    SMS sender ID or of the mail address; the address itself is never stored. ``label`` is what the user sees: the SMS
    sender ID, or the mail address's domain."""

    __tablename__ = "trusted_senders"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "sender_hash", name="uq_trusted_senders_sender"),
        CheckConstraint("kind IN ('sms', 'mail')", name="ck_trusted_senders_kind"),
        Index("ix_trusted_senders_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(4), nullable=False)
    sender_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    clean_approvals: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    trusted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    trusted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AccountSender(Base):
    """A sender whose messages belong to one account (Phase 22.16): the verified mail address (DKIM) or SMS sender ID of a
    wallet such as Amazon Pay. Keyed hash like ``TrustedSender``: the address is never stored; ``label`` is what the user
    sees (the SMS sender ID, or the mail address's domain). One sender links to one account only."""

    __tablename__ = "account_senders"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "sender_hash", name="uq_account_senders_sender"),
        UniqueConstraint("user_id", "group_hash", name="uq_account_senders_group"),
        CheckConstraint("kind IN ('sms', 'mail')", name="ck_account_senders_kind"),
        CheckConstraint("sender_hash IS NOT NULL OR group_hash IS NOT NULL", name="ck_account_senders_key"),
        Index("ix_account_senders_user_id", "user_id"),
        Index("ix_account_senders_account_id", "account_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(4), nullable=False)
    # The DKIM-verified key (22.16) or the SMS sender key; None for a link made from a Review group.
    sender_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The Review group key of a mail address (22.21): every read of that sender carries it, signed or imported.
    group_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
