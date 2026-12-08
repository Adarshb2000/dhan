"""users: username login, admin flag, forced password change, token version, disable; email optional

Self-contained: SQL and the username helper are frozen here (they intentionally
duplicate app.auth.usernames so later app changes cannot alter this migration).

Revision ID: f5a7b9c1d3e4
Revises: e4f6a8b0c2d3
"""

import re

from alembic import op
import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.engine import Connection

revision = "f5a7b9c1d3e4"
down_revision = "e4f6a8b0c2d3"
branch_labels = None
depends_on = None

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")


def slugify_username(email: str) -> str:
    """Email local part reduced to the username pattern (padded to 3+ chars with '-user')."""
    local = email.split("@", 1)[0].lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", local).strip("-._")
    if not slug:
        slug = "user"
    if len(slug) < 3:
        slug = slug + "-user"
    return slug[:32]


def assign_usernames(emails: list[str]) -> list[str]:
    """One username per email, in order; collisions get -2, -3... suffixes (staying within 32 chars)."""
    taken: set[str] = set()
    result = []
    for email in emails:
        base = slugify_username(email)
        candidate, n = base, 1
        while candidate in taken:
            n += 1
            suffix = f"-{n}"
            candidate = base[: 32 - len(suffix)] + suffix
        taken.add(candidate)
        result.append(candidate)
    return result


def backfill(conn: Connection) -> None:
    rows = conn.execute(text("SELECT id, email FROM users ORDER BY created_at, id")).all()
    names = assign_usernames([r.email for r in rows])
    for row, name in zip(rows, names):
        conn.execute(text("UPDATE users SET username = :u WHERE id = :id"), {"u": name, "id": row.id})
    if rows:
        conn.execute(text("UPDATE users SET is_admin = true WHERE id = :id"), {"id": rows[0].id})


def upgrade() -> None:
    op.add_column("users", sa.Column("username", sa.String(length=32), nullable=True))
    op.add_column("users", sa.Column("is_admin", sa.Boolean(), server_default=sa.text("false"), nullable=False))
    op.add_column(
        "users", sa.Column("must_change_password", sa.Boolean(), server_default=sa.text("false"), nullable=False)
    )
    op.add_column("users", sa.Column("token_version", sa.Integer(), server_default=sa.text("0"), nullable=False))
    op.add_column("users", sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True))

    backfill(op.get_bind())

    op.alter_column("users", "username", existing_type=sa.String(length=32), nullable=False)
    op.create_index("ix_users_username", "users", ["username"], unique=True)
    op.alter_column("users", "email", existing_type=sa.String(length=255), nullable=True)


def downgrade() -> None:
    # Fails if any user has a NULL email (created by an admin without one):
    # give them an email or delete them first.
    op.alter_column("users", "email", existing_type=sa.String(length=255), nullable=False)
    op.drop_index("ix_users_username", table_name="users")
    op.drop_column("users", "disabled_at")
    op.drop_column("users", "token_version")
    op.drop_column("users", "must_change_password")
    op.drop_column("users", "is_admin")
    op.drop_column("users", "username")
