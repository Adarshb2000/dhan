"""trusted senders: the table trusted_senders

One row per user and sender of model-read messages. sender_hash is a keyed hash of the SMS sender ID or of the mail
address (never the address); label is the SMS sender ID or the mail domain. clean_approvals counts approvals with no
edit; trusted is set once the count reaches the limit.

Downgrade drops the table.

Revision ID: 0018
Revises: 0017
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0018'
down_revision: Union[str, None] = '0017'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'trusted_senders',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('kind', sa.String(length=4), nullable=False),
        sa.Column('sender_hash', sa.String(length=64), nullable=False),
        sa.Column('label', sa.String(length=100), nullable=False),
        sa.Column('clean_approvals', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('trusted', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('trusted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("kind IN ('sms', 'mail')", name='ck_trusted_senders_kind'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id', 'kind', 'sender_hash', name='uq_trusted_senders_sender'),
    )
    op.create_index('ix_trusted_senders_user_id', 'trusted_senders', ['user_id'])


def downgrade() -> None:
    op.drop_index('ix_trusted_senders_user_id', table_name='trusted_senders')
    op.drop_table('trusted_senders')
