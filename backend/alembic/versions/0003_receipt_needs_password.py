"""receipt needs password

Adds receipts.needs_password and makes file_path nullable (a discarded locked receipt has no file): true while a locked receipt PDF waits for its password.
Receipts already stuck as pdf_locked are flagged so they show up in Review.

Revision ID: 0003
Revises: 0002
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('receipts', sa.Column('needs_password', sa.Boolean(), server_default=sa.text('false'), nullable=False))
    op.alter_column('receipts', 'file_path', existing_type=sa.String(length=500), nullable=True)
    op.execute(
        """
        UPDATE receipts SET needs_password = true
        WHERE file_type = 'pdf' AND file_path IS NOT NULL AND ai_task_id IN (
            SELECT id FROM ai_tasks
            WHERE type = 'receipt' AND status = 'completed'
              AND parsed_result->>'unlinked_reason' = 'pdf_locked'
              AND COALESCE((parsed_result->>'dismissed')::boolean, false) = false
        )
        """
    )


def downgrade() -> None:
    op.execute("UPDATE receipts SET file_path = '' WHERE file_path IS NULL")
    op.alter_column('receipts', 'file_path', existing_type=sa.String(length=500), nullable=False)
    op.drop_column('receipts', 'needs_password')
