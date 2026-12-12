"""tasks know their mail import: ai_tasks.mail_import_id

The Processing page groups the work of one mail import into a batch. A task stored by an import (and the receipts
chained from its mail) carries the import's id; live mail, SMS and uploads stay null and group by day. Tasks stored
before this migration stay null.

Downgrade drops the column.

Revision ID: 0022
Revises: 0021
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0022'
down_revision: Union[str, None] = '0021'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('ai_tasks', sa.Column('mail_import_id', postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key('fk_ai_tasks_mail_import_id', 'ai_tasks', 'mail_imports', ['mail_import_id'], ['id'], ondelete='SET NULL')
    op.create_index('ix_ai_tasks_mail_import_id', 'ai_tasks', ['mail_import_id'])


def downgrade() -> None:
    op.drop_index('ix_ai_tasks_mail_import_id', table_name='ai_tasks')
    op.drop_constraint('fk_ai_tasks_mail_import_id', 'ai_tasks', type_='foreignkey')
    op.drop_column('ai_tasks', 'mail_import_id')
