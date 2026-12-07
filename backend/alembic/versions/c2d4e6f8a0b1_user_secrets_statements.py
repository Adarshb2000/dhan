"""user_secrets; holding_imports gains needs_password, file_path, email_subject, section_label, sender_domain, nullable account

Revision ID: c2d4e6f8a0b1
Revises: b9c1d3e5f7a2
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c2d4e6f8a0b1"
down_revision = "b9c1d3e5f7a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ALTER TYPE ... ADD VALUE cannot run inside a transaction block.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE holding_import_status ADD VALUE IF NOT EXISTS 'needs_password'")

    kind = postgresql.ENUM("pan", "pdf_password", name="user_secret_kind", create_type=False)
    kind.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "user_secrets",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("kind", kind, nullable=False),
        sa.Column("label", sa.String(length=60), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("hint", sa.String(length=12), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "kind", "label", name="uq_user_secrets_user_kind_label"),
    )

    op.alter_column("holding_imports", "account_id", existing_type=sa.UUID(), nullable=True)
    op.add_column("holding_imports", sa.Column("file_path", sa.String(length=500), nullable=True))
    op.add_column("holding_imports", sa.Column("email_subject", sa.String(length=255), nullable=True))
    op.add_column("holding_imports", sa.Column("section_label", sa.String(length=60), nullable=True))
    op.add_column("holding_imports", sa.Column("sender_domain", sa.String(length=100), nullable=True))


def downgrade() -> None:
    op.execute("DELETE FROM holding_imports WHERE account_id IS NULL OR status = 'needs_password'")
    op.drop_column("holding_imports", "sender_domain")
    op.drop_column("holding_imports", "section_label")
    op.drop_column("holding_imports", "email_subject")
    op.drop_column("holding_imports", "file_path")
    op.alter_column("holding_imports", "account_id", existing_type=sa.UUID(), nullable=False)
    op.drop_table("user_secrets")
    op.execute("DROP TYPE IF EXISTS user_secret_kind")
    # NOTE: PostgreSQL cannot drop a value from an enum. 'needs_password' stays in
    # holding_import_status; that part of the downgrade is a deliberate no-op.
