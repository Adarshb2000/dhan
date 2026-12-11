"""bulk statement upload: statement_imports.batch_id, layout_signature, mapping_source; statement_layouts

A batch is the imports that share a batch_id (no batch table; one user, one account). layout_signature is the sha256
of the normalised header row and keys a remembered column layout. statement_layouts holds, per account and header
layout, the column positions the user last used (positions and the Dr/Cr setting only: no cell contents).

Downgrade drops the table and the three columns.

Revision ID: 0016
Revises: 0015
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0016'
down_revision: Union[str, None] = '0015'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('statement_imports', sa.Column('batch_id', sa.UUID(), nullable=True))
    op.add_column('statement_imports', sa.Column('layout_signature', sa.String(length=64), nullable=True))
    op.add_column(
        'statement_imports',
        sa.Column('mapping_source', sa.String(length=8), server_default=sa.text("'detected'"), nullable=False),
    )
    op.create_index('ix_statement_imports_batch_id', 'statement_imports', ['batch_id'])
    op.create_table(
        'statement_layouts',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('account_id', sa.UUID(), nullable=False),
        sa.Column('signature', sa.String(length=64), nullable=False),
        sa.Column('mapping', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('account_id', 'signature', name='uq_statement_layouts_account_signature'),
    )
    op.create_index('ix_statement_layouts_user_id', 'statement_layouts', ['user_id'])


def downgrade() -> None:
    op.drop_index('ix_statement_layouts_user_id', table_name='statement_layouts')
    op.drop_table('statement_layouts')
    op.drop_index('ix_statement_imports_batch_id', table_name='statement_imports')
    op.drop_column('statement_imports', 'mapping_source')
    op.drop_column('statement_imports', 'layout_signature')
    op.drop_column('statement_imports', 'batch_id')
