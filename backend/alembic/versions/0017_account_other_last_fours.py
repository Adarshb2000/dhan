"""other card numbers on one account: accounts.other_last_fours

An account keeps its main last four (last_four_digits) and may list other last fours (an add-on card, a debit card
whose number differs from the account's). A message naming any of them is that account.

Downgrade drops the column.

Revision ID: 0017
Revises: 0015
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0017'
down_revision: Union[str, None] = '0016'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'accounts',
        sa.Column('other_last_fours', postgresql.ARRAY(sa.String(length=4)), server_default=sa.text("'{}'"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column('accounts', 'other_last_fours')
