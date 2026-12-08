"""mail imports

Adds ai_tasks.priority (0 live work, 1 imported mail; claim order) and the mail_imports table (one row per import of old mail from an uploaded export; counters only) and
inbox_messages.source ('smtp', 'cloudflare' or 'import'; NULL on older rows).

Revision ID: 0007
Revises: 0006
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0007'
down_revision: Union[str, None] = '0006'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('ai_tasks', sa.Column('priority', sa.SmallInteger(), server_default=sa.text('0'), nullable=False))
    op.create_index('ix_ai_tasks_queue_order', 'ai_tasks', ['status', 'priority', 'created_at'])
    op.add_column('inbox_messages', sa.Column('source', sa.String(length=16), nullable=True))
    op.create_table(
        'mail_imports',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('kind', sa.String(length=4), server_default=sa.text("'mbox'"), nullable=False),
        sa.Column('file_sizes', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column('total', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('stored', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('duplicate', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('skipped', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('skipped_reasons', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column('position', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('error', sa.String(length=200), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_mail_imports_user_created', 'mail_imports', ['user_id', sa.text('created_at DESC')])


def downgrade() -> None:
    # Uploaded files of unfinished imports stay under DATA_DIR/mail-imports until removed by hand.
    op.drop_index('ix_mail_imports_user_created', table_name='mail_imports')
    op.drop_table('mail_imports')
    op.drop_column('inbox_messages', 'source')
    op.drop_index('ix_ai_tasks_queue_order', table_name='ai_tasks')
    op.drop_column('ai_tasks', 'priority')
