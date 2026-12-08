"""statement imports

Adds statement_imports (an uploaded bank statement: its cells, mapping and parsed rows as JSONB),
the ai_source value 'statement', and transactions.statement_import_id (Review groups by it).

The enum value is added in an autocommit block: ALTER TYPE ... ADD VALUE cannot run inside a
transaction block on older Postgres. Downgrade leaves the value in place (Postgres cannot drop one
without rebuilding the type); it is harmless, and downgrade to base drops the whole type.

Revision ID: 0005
Revises: 0004
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0005'
down_revision: Union[str, None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE ai_source ADD VALUE IF NOT EXISTS 'statement'")

    op.create_table(
        'statement_imports',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('account_id', sa.UUID(), nullable=False),
        sa.Column('filename', sa.String(length=255), nullable=False),
        sa.Column('file_type', sa.String(length=10), nullable=False),
        sa.Column('file_sha256', sa.String(length=64), nullable=False),
        sa.Column('status', sa.Enum('pending_review', 'applied', 'discarded', name='statement_import_status'), nullable=False),
        sa.Column('cells', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('mapping', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('rows', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('row_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('result', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('applied_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id', 'account_id', 'file_sha256', name='uq_statement_imports_user_account_sha'),
    )
    op.create_index('ix_statement_imports_user_id', 'statement_imports', ['user_id'])

    op.add_column('transactions', sa.Column('statement_import_id', sa.UUID(), nullable=True))
    op.create_foreign_key(
        'fk_transactions_statement_import_id', 'transactions', 'statement_imports', ['statement_import_id'], ['id'], ondelete='SET NULL'
    )
    op.create_index('ix_transactions_statement_import_id', 'transactions', ['statement_import_id'])


def downgrade() -> None:
    op.drop_index('ix_transactions_statement_import_id', table_name='transactions')
    op.drop_constraint('fk_transactions_statement_import_id', 'transactions', type_='foreignkey')
    op.drop_column('transactions', 'statement_import_id')
    op.drop_index('ix_statement_imports_user_id', table_name='statement_imports')
    op.drop_table('statement_imports')
    op.execute('DROP TYPE statement_import_status')
    # The 'statement' value of ai_source stays: Postgres cannot drop one enum value, and
    # downgrading to base removes the type. Rows using it (if any) are not touched.
