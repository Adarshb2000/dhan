"""holding_trades: delivery trades read from e-contract notes

22.22: a contract note (PDF) keeps the holdings of a brokerage account current between snapshots. One row per security
per note (buys and sells of the same day already netted). The unique index makes a note mailed twice book once; an
unassigned trade (no account yet) shares one nil-account slot.

Revision ID: 0025
Revises: 0024
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0025'
down_revision: Union[str, None] = '0024'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'holding_trades',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('account_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('accounts.id', ondelete='CASCADE'), nullable=True),
        sa.Column('isin', sa.String(length=12), nullable=True),
        sa.Column('symbol', sa.String(length=100), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('trade_date', sa.Date(), nullable=False),
        sa.Column('side', sa.String(length=4), nullable=False),
        sa.Column('quantity', sa.Numeric(20, 6), nullable=False),
        sa.Column('price', sa.Numeric(18, 4), nullable=False),
        sa.Column('prev_avg_cost', sa.Numeric(18, 4), nullable=True),
        sa.Column('contract_note_no', sa.String(length=60), nullable=False),
        sa.Column('client_code', sa.String(length=40), nullable=True),
        sa.Column('task_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('ai_tasks.id', ondelete='SET NULL'), nullable=True),
        sa.Column('status', sa.String(length=12), nullable=False),
        sa.Column('reason', sa.String(length=30), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("side IN ('buy', 'sell')", name='ck_holding_trades_side'),
        sa.CheckConstraint("status IN ('applied', 'held', 'undone', 'superseded')", name='ck_holding_trades_status'),
    )
    op.create_index('ix_holding_trades_user_id', 'holding_trades', ['user_id'])
    op.create_index('ix_holding_trades_account_date', 'holding_trades', ['account_id', 'trade_date'])
    op.create_index(
        'uq_holding_trades_note',
        'holding_trades',
        ['user_id', sa.text("coalesce(account_id, '00000000-0000-0000-0000-000000000000'::uuid)"), 'contract_note_no', 'symbol', 'side'],
        unique=True,
    )


def downgrade() -> None:
    op.drop_table('holding_trades')
