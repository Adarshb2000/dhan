"""internal transfers and card bill payments

Adds the evidence link value 'transfer_leg' (a bank or card message that was paired with another account's message
as one transfer between the user's own accounts), the two fixed-text facts the pairing rules read from a message
(transaction_evidence.pay_marker, transaction_evidence.named_last_four), transactions.pair_snapshot (what undo
needs for a transfer made by pairing; also marks the reward income of a card payment and a refused pairing) and
transfer_suggestions (possible transfers waiting in Review).

"Not a transfer" answers reuse duplicate_pairs, which already holds pairs the user called different.

No category is added: the reward income of a card payment goes to the existing income leaf "Refunds & Cashback"
every user is seeded with (income/refunds-and-cashback).

No backfill. Messages stored before this version kept no text, so no old transaction is ever paired by itself; a
new message can still pair with an old transaction through a shared reference, an amount and a date.

Downgrade turns every 'transfer_leg' row into a plain 'duplicate' row without an undo snapshot (the transfers
themselves stay transfers) and drops the new columns and table. Pending suggestions are lost.

Revision ID: 0011
Revises: 0010
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0011'
down_revision: Union[str, None] = '0010'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column('transaction_evidence', 'link', type_=sa.String(length=16), existing_type=sa.String(length=9),
                    existing_nullable=False, existing_server_default=sa.text("'primary'"))
    op.drop_constraint('ck_transaction_evidence_link', 'transaction_evidence', type_='check')
    op.create_check_constraint('ck_transaction_evidence_link', 'transaction_evidence', "link IN ('primary', 'duplicate', 'transfer_leg')")
    op.add_column('transaction_evidence', sa.Column('pay_marker', sa.String(length=8), nullable=True))
    op.add_column('transaction_evidence', sa.Column('named_last_four', sa.String(length=4), nullable=True))
    op.add_column('transactions', sa.Column('pair_snapshot', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.create_table(
        'transfer_suggestions',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('tx_id', sa.UUID(), nullable=False),
        sa.Column('other_id', sa.UUID(), nullable=True),
        sa.Column('rule', sa.String(length=24), nullable=False),
        sa.Column('reason', sa.String(length=300), nullable=False),
        sa.Column('reward_amount', sa.Numeric(precision=15, scale=2), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['tx_id'], ['transactions.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['other_id'], ['transactions.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_transfer_suggestions_user', 'transfer_suggestions', ['user_id'])
    op.create_index('ix_transfer_suggestions_other', 'transfer_suggestions', ['other_id'])
    op.create_index('uq_transfer_suggestions_pair', 'transfer_suggestions', ['tx_id', 'other_id'], unique=True,
                    postgresql_where=sa.text('other_id IS NOT NULL'))
    op.create_index('uq_transfer_suggestions_pick', 'transfer_suggestions', ['tx_id'], unique=True,
                    postgresql_where=sa.text('other_id IS NULL'))


def downgrade() -> None:
    op.drop_table('transfer_suggestions')
    op.execute("UPDATE transaction_evidence SET link = 'duplicate', merge = NULL WHERE link = 'transfer_leg'")
    op.drop_column('transactions', 'pair_snapshot')
    op.drop_column('transaction_evidence', 'named_last_four')
    op.drop_column('transaction_evidence', 'pay_marker')
    op.drop_constraint('ck_transaction_evidence_link', 'transaction_evidence', type_='check')
    op.create_check_constraint('ck_transaction_evidence_link', 'transaction_evidence', "link IN ('primary', 'duplicate')")
    op.alter_column('transaction_evidence', 'link', type_=sa.String(length=9), existing_type=sa.String(length=16),
                    existing_nullable=False, existing_server_default=sa.text("'primary'"))
