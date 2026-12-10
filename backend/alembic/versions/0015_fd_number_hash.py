"""a keyed hash of a fixed deposit's whole number: fixed_deposits.number_hash

Only the last four digits were kept, so two deposits of two banks that end alike could not be told apart. The hash is an
HMAC of the whole printed number (never the number itself) and is only ever compared for equality. Nullable: deposits
added before this, by hand, or from an advice that masks the number have none, and are matched by bank plus last four.

Downgrade drops the column.

Revision ID: 0015
Revises: 0014
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0015'
down_revision: Union[str, None] = '0014'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('fixed_deposits', sa.Column('number_hash', sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column('fixed_deposits', 'number_hash')
