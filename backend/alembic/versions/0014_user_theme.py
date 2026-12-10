"""the look a user chose: users.theme_name and users.theme_mode

Both are nullable. NULL means the user never chose, and the app then shows Ledger in System mode. Existing users stay
NULL, so nothing changes for them on the server; the browser maps an old local "paisa_theme" choice to Classic once.

Downgrade drops the two columns.

Revision ID: 0014
Revises: 0013
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0014'
down_revision: Union[str, None] = '0013'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('theme_name', sa.String(length=16), nullable=True))
    op.add_column('users', sa.Column('theme_mode', sa.String(length=8), nullable=True))


def downgrade() -> None:
    op.drop_column('users', 'theme_mode')
    op.drop_column('users', 'theme_name')
