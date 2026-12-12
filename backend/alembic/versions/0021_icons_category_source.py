"""icons and the category source: categories.icon, tags.icon, transactions.category_source

Categories and tags may carry one emoji (the account icon column already exists). A transaction records who chose its
categories, so the detail page can say why.

Downgrade drops the columns.

Revision ID: 0021
Revises: 0020
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0021'
down_revision: Union[str, None] = '0020'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('categories', sa.Column('icon', sa.String(length=16), nullable=True))
    op.add_column('tags', sa.Column('icon', sa.String(length=16), nullable=True))
    op.add_column('transactions', sa.Column('category_source', sa.String(length=12), nullable=True))
    op.create_check_constraint(
        'ck_transactions_category_source',
        'transactions',
        "category_source IN ('history', 'rule', 'llm', 'llm_abstain', 'fallback', 'manual', 'receipt')",
    )


def downgrade() -> None:
    op.drop_constraint('ck_transactions_category_source', 'transactions', type_='check')
    op.drop_column('transactions', 'category_source')
    op.drop_column('tags', 'icon')
    op.drop_column('categories', 'icon')
