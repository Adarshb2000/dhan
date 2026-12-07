"""mask secret hints by kind; place default dividends after its siblings (data only)

Self-contained: SQL frozen here.

Revision ID: e4f6a8b0c2d3
Revises: d3e5f7a9b1c2
"""

from alembic import op
from sqlalchemy import text
from sqlalchemy.engine import Connection

revision = "e4f6a8b0c2d3"
down_revision = "d3e5f7a9b1c2"
branch_labels = None
depends_on = None


def fix_data(conn: Connection) -> None:
    """Hints: a PAN keeps only its last character, a PDF password nothing. Dividends: sort_order
    one past the largest of its siblings. Idempotent."""
    conn.execute(
        text(
            """
            UPDATE user_secrets
            SET hint = CASE WHEN kind = 'pan' THEN U&'\\2022\\2022\\2022\\2022' || RIGHT(hint, 1)
                            ELSE U&'\\2022\\2022\\2022\\2022' END
            """
        )
    )
    conn.execute(
        text(
            """
            UPDATE categories d
            SET sort_order = COALESCE(
                (SELECT MAX(s.sort_order) + 1 FROM categories s WHERE s.parent_id = d.parent_id AND s.id <> d.id), 0)
            WHERE d.path = 'income/dividends' AND d.is_default
            """
        )
    )


def upgrade() -> None:
    fix_data(op.get_bind())


def downgrade() -> None:
    pass  # masking cannot be reversed; the sort order change is harmless
