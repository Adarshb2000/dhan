"""inbox transport tls

Adds inbox_messages.transport_tls: the TLS version the sending server negotiated ('TLSv1.3'),
'none' for plain SMTP, NULL for mail that did not arrive over SMTP and for older rows.

Revision ID: 0004
Revises: 0003
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('inbox_messages', sa.Column('transport_tls', sa.String(length=16), nullable=True))


def downgrade() -> None:
    op.drop_column('inbox_messages', 'transport_tls')
