"""accounts linked to senders: account_senders, transaction_evidence.via_sender

A wallet's mails and texts carry no account number. account_senders links a DKIM-verified mail sender or an SMS sender ID
(keyed hash, like trusted_senders; never the address) to one account. transaction_evidence.via_sender marks a document whose
account came only from such a link, so a card or bank debit of the same payment is recognised as a possible duplicate (the
``linked_twin`` rule). Rows before this migration are not marked.

Downgrade drops the table and the column.

Revision ID: 0023
Revises: 0022
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0023'
down_revision: Union[str, None] = '0022'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'account_senders',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('account_id', sa.UUID(), nullable=False),
        sa.Column('kind', sa.String(length=4), nullable=False),
        sa.Column('sender_hash', sa.String(length=64), nullable=False),
        sa.Column('label', sa.String(length=100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("kind IN ('sms', 'mail')", name='ck_account_senders_kind'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id', 'kind', 'sender_hash', name='uq_account_senders_sender'),
    )
    op.create_index('ix_account_senders_user_id', 'account_senders', ['user_id'])
    op.create_index('ix_account_senders_account_id', 'account_senders', ['account_id'])
    op.add_column('transaction_evidence', sa.Column('via_sender', sa.Boolean(), server_default=sa.text('false'), nullable=False))


def downgrade() -> None:
    op.drop_column('transaction_evidence', 'via_sender')
    op.drop_index('ix_account_senders_account_id', table_name='account_senders')
    op.drop_index('ix_account_senders_user_id', table_name='account_senders')
    op.drop_table('account_senders')
