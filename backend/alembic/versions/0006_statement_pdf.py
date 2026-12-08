"""PDF bank statements

Adds the ai_task_type value 'statement_page' (one task reads one statement page with the local model),
the statement_import_status values 'needs_password' and 'processing', statement_imports.file_path (the
stored PDF while the import is not finished) and ai_tasks.statement_import_id (the import a page task
belongs to).

The enum values are added in an autocommit block, as 0005 did: ALTER TYPE ... ADD VALUE cannot run
inside a transaction block on older Postgres. Downgrade leaves the values in place (Postgres cannot drop
one without rebuilding the type); they are harmless, and downgrade to base drops the types.

Revision ID: 0006
Revises: 0005
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0006'
down_revision: Union[str, None] = '0005'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE ai_task_type ADD VALUE IF NOT EXISTS 'statement_page'")
        op.execute("ALTER TYPE statement_import_status ADD VALUE IF NOT EXISTS 'needs_password'")
        op.execute("ALTER TYPE statement_import_status ADD VALUE IF NOT EXISTS 'processing'")

    op.add_column('statement_imports', sa.Column('file_path', sa.String(length=500), nullable=True))
    op.add_column('ai_tasks', sa.Column('statement_import_id', sa.UUID(), nullable=True))
    op.create_foreign_key(
        'fk_ai_tasks_statement_import_id', 'ai_tasks', 'statement_imports', ['statement_import_id'], ['id'], ondelete='CASCADE'
    )
    op.create_index('ix_ai_tasks_statement_import_id', 'ai_tasks', ['statement_import_id'])


def downgrade() -> None:
    # Page tasks go, and imports still waiting on a page or a password are discarded (nothing can finish them
    # without the new columns and values). Their stored PDFs cannot be deleted from a migration: they stay
    # under DATA_DIR/receipts until removed by hand.
    op.execute("DELETE FROM ai_tasks WHERE type = 'statement_page'")
    op.execute("UPDATE statement_imports SET status = 'discarded' WHERE status IN ('processing', 'needs_password')")
    op.drop_index('ix_ai_tasks_statement_import_id', table_name='ai_tasks')
    op.drop_constraint('fk_ai_tasks_statement_import_id', 'ai_tasks', type_='foreignkey')
    op.drop_column('ai_tasks', 'statement_import_id')
    op.drop_column('statement_imports', 'file_path')
    # The enum values added in upgrade() stay: Postgres cannot drop one, and downgrading to base removes the types.
