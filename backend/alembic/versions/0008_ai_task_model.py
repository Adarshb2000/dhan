"""model-aware AI queue

Adds ai_tasks.model ('text' or 'ocr': the model the task needs next), ai_tasks.ocr_text (a receipt's text
between its two stages) and ai_tasks.queued_at (when the task began waiting for its current model), with the
index the overdue check uses.

Existing rows: a receipt that is queued or processing needs the OCR model (it restarts from its file);
everything else is 'text'. queued_at starts at created_at.

Revision ID: 0008
Revises: 0007
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0008'
down_revision: Union[str, None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('ai_tasks', sa.Column('model', sa.String(length=4), server_default=sa.text("'text'"), nullable=False))
    op.add_column('ai_tasks', sa.Column('ocr_text', sa.Text(), nullable=True))
    op.add_column('ai_tasks', sa.Column('queued_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False))
    op.execute("UPDATE ai_tasks SET model = 'ocr' WHERE type = 'receipt' AND status IN ('queued', 'processing')")
    op.execute(
        "UPDATE ai_tasks SET model = 'ocr' WHERE type = 'statement_page' AND raw_input IS NULL"
        " AND status IN ('queued', 'processing')"
    )  # a scanned page with no stored text needs the OCR model first
    op.execute("UPDATE ai_tasks SET queued_at = created_at")
    op.alter_column('ai_tasks', 'model', server_default=None)  # the application always sets it
    op.create_check_constraint('ck_ai_tasks_model', 'ai_tasks', "model IN ('text', 'ocr')")
    op.create_index('ix_ai_tasks_model_waiting', 'ai_tasks', ['model', 'queued_at'], postgresql_where=sa.text("status = 'queued'"))


def downgrade() -> None:
    op.drop_index('ix_ai_tasks_model_waiting', table_name='ai_tasks')
    op.drop_constraint('ck_ai_tasks_model', 'ai_tasks', type_='check')
    op.drop_column('ai_tasks', 'queued_at')
    op.drop_column('ai_tasks', 'ocr_text')
    op.drop_column('ai_tasks', 'model')
