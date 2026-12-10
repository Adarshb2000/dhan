"""fixed deposits

Adds the account type 'deposit' (one account per fixed deposit; its balance comes from transfers, as for every
account) and the fixed_deposits table: the terms read from an FD advice (principal, dates, maturity amount, rate,
period, number's last four, the maturity instruction), the state of the deposit (review, awaiting_source, open,
matured, closed) and the links to its funding and maturity transactions.

No new evidence kind: an advice is receipt evidence (kind 'receipt', method 'deposit'), see app/ai/deposits.py.

No backfill. A fixed deposit advice that was booked as a receipt expense before this version is fixed by "Process
again" in Processing, which makes the deposit and sets the wrong receipt expense aside (discarded, restorable).

Downgrade: a 'deposit' account becomes a 'bank' account (its transactions are kept as they are, so nothing is
lost), the type value is removed again and fixed_deposits is dropped.

Revision ID: 0012
Revises: 0011
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0012'
down_revision: Union[str, None] = '0011'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # A new enum value cannot be used in the transaction that adds it: add it on its own.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE account_type ADD VALUE IF NOT EXISTS 'deposit'")
    op.create_table(
        'fixed_deposits',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('account_id', sa.UUID(), nullable=True),
        sa.Column('status', sa.String(length=16), server_default=sa.text("'review'"), nullable=False),
        sa.Column('validated_by', sa.String(length=8), nullable=True),
        sa.Column('review_reason', sa.String(length=600), nullable=True),
        sa.Column('currency', sa.String(length=3), server_default=sa.text("'INR'"), nullable=False),
        sa.Column('bank_name', sa.String(length=100), nullable=True),
        sa.Column('number_last4', sa.String(length=4), nullable=True),
        sa.Column('principal', sa.Numeric(precision=15, scale=2), nullable=True),
        sa.Column('start_date', sa.Date(), nullable=True),
        sa.Column('maturity_date', sa.Date(), nullable=True),
        sa.Column('maturity_amount', sa.Numeric(precision=15, scale=2), nullable=True),
        sa.Column('rate', sa.Numeric(precision=6, scale=3), nullable=True),
        sa.Column('period_text', sa.String(length=60), nullable=True),
        sa.Column('maturity_instruction', sa.String(length=120), nullable=True),
        sa.Column('renew', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('interest_payout', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('is_renewal', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('renewal_of', sa.UUID(), nullable=True),
        sa.Column('renewals', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('undo_state', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('source_account_id', sa.UUID(), nullable=True),
        sa.Column('funding_tx_id', sa.UUID(), nullable=True),
        sa.Column('maturity_tx_id', sa.UUID(), nullable=True),
        sa.Column('closure_tx_id', sa.UUID(), nullable=True),
        sa.Column('advice_task_id', sa.UUID(), nullable=True),
        sa.Column('source_hash', sa.String(length=64), nullable=True),
        sa.Column('review_fields', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['source_account_id'], ['accounts.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['funding_tx_id'], ['transactions.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['maturity_tx_id'], ['transactions.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['closure_tx_id'], ['transactions.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['advice_task_id'], ['ai_tasks.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['renewal_of'], ['fixed_deposits.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.CheckConstraint("status IN ('review', 'awaiting_source', 'open', 'matured', 'closed')", name='ck_fixed_deposits_status'),
    )
    op.create_index('ix_fixed_deposits_user', 'fixed_deposits', ['user_id'])
    op.create_index('ix_fixed_deposits_task', 'fixed_deposits', ['advice_task_id'])
    op.create_index('uq_fixed_deposits_account', 'fixed_deposits', ['account_id'], unique=True,
                    postgresql_where=sa.text('account_id IS NOT NULL'))


def downgrade() -> None:
    op.drop_table('fixed_deposits')
    op.execute("UPDATE accounts SET type = 'bank' WHERE type = 'deposit'")
    op.execute("ALTER TYPE account_type RENAME TO account_type_old")
    op.execute("CREATE TYPE account_type AS ENUM ('bank', 'credit_card', 'wallet', 'cash', 'splits', 'brokerage')")
    op.execute("ALTER TABLE accounts ALTER COLUMN type TYPE account_type USING type::text::account_type")
    op.execute("DROP TYPE account_type_old")
