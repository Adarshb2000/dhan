"""income/dividends category (data only)

Self-contained on purpose: the SQL and constants are frozen here so later edits to
app code can never change what this revision does.

Revision ID: d3e5f7a9b1c2
Revises: c2d4e6f8a0b1
"""

from alembic import op
from sqlalchemy import text
from sqlalchemy.engine import Connection

revision = "d3e5f7a9b1c2"
down_revision = "c2d4e6f8a0b1"
branch_labels = None
depends_on = None


def ensure_dividends(conn: Connection) -> None:
    """For every user that has an ``income`` root which is not a leaf: add the default
    ``income/dividends`` leaf unless a category with that path already exists. Idempotent."""
    conn.execute(
        text(
            """
            INSERT INTO categories (id, user_id, name, parent_id, path, level, sort_order, is_leaf, is_default)
            SELECT gen_random_uuid(), r.user_id, 'Dividends', r.id, 'income/dividends', 1,
                   COALESCE((SELECT MAX(c.sort_order) + 1 FROM categories c WHERE c.parent_id = r.id), 0), true, true
            FROM categories r
            WHERE r.path = 'income' AND NOT r.is_leaf
              AND NOT EXISTS (SELECT 1 FROM categories c WHERE c.user_id = r.user_id AND c.path = 'income/dividends')
            """
        )
    )


def remove_dividends(conn: Connection) -> None:
    """Delete the seeded leaf where no transaction component uses it."""
    conn.execute(
        text(
            """
            DELETE FROM categories c
            WHERE c.is_default AND c.path = 'income/dividends'
              AND NOT EXISTS (SELECT 1 FROM transaction_components tc WHERE tc.category_id = c.id)
            """
        )
    )


def upgrade() -> None:
    ensure_dividends(op.get_bind())


def downgrade() -> None:
    remove_dividends(op.get_bind())
