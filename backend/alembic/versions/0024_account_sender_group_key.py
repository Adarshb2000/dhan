"""account senders keyed by the Review group hash as well

22.21: a link made from a Review sender group (or from a typed address) is looked up by the group key, which every read of
that sender carries, signed or imported. ``sender_hash`` (the DKIM-verified key of 22.16) becomes optional: a link made from a
group only knows the group key. Existing links keep their ``sender_hash`` and have no ``group_hash`` until the owner adds the
address again on the account page.

Downgrade drops links that have no ``sender_hash``, then the column.

Revision ID: 0024
Revises: 0023
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0024'
down_revision: Union[str, None] = '0023'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('account_senders', sa.Column('group_hash', sa.String(length=64), nullable=True))
    op.alter_column('account_senders', 'sender_hash', existing_type=sa.String(length=64), nullable=True)
    op.create_unique_constraint('uq_account_senders_group', 'account_senders', ['user_id', 'group_hash'])
    op.create_check_constraint(
        'ck_account_senders_key', 'account_senders', 'sender_hash IS NOT NULL OR group_hash IS NOT NULL'
    )


def downgrade() -> None:
    op.drop_constraint('ck_account_senders_key', 'account_senders', type_='check')
    op.drop_constraint('uq_account_senders_group', 'account_senders', type_='unique')
    op.execute('DELETE FROM account_senders WHERE sender_hash IS NULL')
    op.alter_column('account_senders', 'sender_hash', existing_type=sa.String(length=64), nullable=False)
    op.drop_column('account_senders', 'group_hash')
