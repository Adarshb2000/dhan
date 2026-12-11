"""cash kept on hand: accounts.cash_kept

A cash account may carry the amount the user keeps on hand. The monthly "Cash spent, not itemised" line is the cash
balance at month end minus this amount (never below 0).

Downgrade drops the column.

Revision ID: 0020
Revises: 0019
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0020'
down_revision: Union[str, None] = '0019'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'accounts',
        sa.Column('cash_kept', sa.Numeric(precision=15, scale=2), server_default=sa.text('0'), nullable=False),
    )


def downgrade() -> None:
    op.drop_column('accounts', 'cash_kept')
