"""broker client ID on accounts: accounts.client_id

A brokerage account may carry the broker's client ID (for example Zerodha's AB1234). A holdings statement or
file that names the same client ID is matched to that account.

Downgrade drops the column.

Revision ID: 0019
Revises: 0018
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0019'
down_revision: Union[str, None] = '0018'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('accounts', sa.Column('client_id', sa.String(length=16), nullable=True))


def downgrade() -> None:
    op.drop_column('accounts', 'client_id')
