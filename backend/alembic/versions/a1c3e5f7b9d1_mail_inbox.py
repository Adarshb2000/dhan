"""mail: per-user key columns, mail_aliases, inbox_messages

Revision ID: a1c3e5f7b9d1
Revises: f5a7b9c1d3e4
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "a1c3e5f7b9d1"
down_revision = "f5a7b9c1d3e4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("mail_key_id", sa.UUID(), nullable=True))
    op.add_column("users", sa.Column("mail_public_key", sa.LargeBinary(), nullable=True))
    op.add_column("users", sa.Column("mail_key_wrapped", sa.LargeBinary(), nullable=True))
    op.add_column("users", sa.Column("mail_key_salt", sa.LargeBinary(), nullable=True))
    op.add_column("users", sa.Column("mail_key_iterations", sa.Integer(), nullable=True))

    op.create_table(
        "mail_aliases",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("local_part", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("local_part"),
    )
    op.create_index(
        "uq_mail_aliases_active_user",
        "mail_aliases",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )

    kind = postgresql.ENUM("forwarding_confirmation", "mail", name="inbox_message_kind", create_type=False)
    status = postgresql.ENUM("stored", "queued", "processed", "ignored", "failed", name="inbox_message_status", create_type=False)
    kind.create(op.get_bind(), checkfirst=True)
    status.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "inbox_messages",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("alias_id", sa.UUID(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("key_id", sa.UUID(), nullable=False),
        sa.Column("kind", kind, nullable=False),
        sa.Column("meta_sealed", sa.LargeBinary(), nullable=False),
        sa.Column("raw_sealed", sa.LargeBinary(), nullable=False),
        sa.Column("message_id_hash", sa.String(length=64), nullable=True),
        sa.Column("ai_task_id", sa.UUID(), nullable=True),
        sa.Column("status", status, nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["alias_id"], ["mail_aliases.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["ai_task_id"], ["ai_tasks.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "message_id_hash", name="uq_inbox_messages_user_message_id"),
    )
    op.create_index(
        "ix_inbox_messages_user_received", "inbox_messages", ["user_id", sa.text("received_at DESC")]
    )


def downgrade() -> None:
    op.drop_index("ix_inbox_messages_user_received", table_name="inbox_messages")
    op.drop_table("inbox_messages")
    op.drop_index("uq_mail_aliases_active_user", table_name="mail_aliases")
    op.drop_table("mail_aliases")
    op.execute("DROP TYPE IF EXISTS inbox_message_status")
    op.execute("DROP TYPE IF EXISTS inbox_message_kind")
    op.drop_column("users", "mail_key_iterations")
    op.drop_column("users", "mail_key_salt")
    op.drop_column("users", "mail_key_wrapped")
    op.drop_column("users", "mail_public_key")
    op.drop_column("users", "mail_key_id")
