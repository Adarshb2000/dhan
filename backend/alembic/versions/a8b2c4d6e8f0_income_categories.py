"""income categories (data only)

Self-contained on purpose: the SQL and constants are frozen here so later edits to
app code can never change what this revision does.

Revision ID: a8b2c4d6e8f0
Revises: 972529c8b3a5
"""

from alembic import op
from sqlalchemy import text
from sqlalchemy.engine import Connection

revision = "a8b2c4d6e8f0"
down_revision = "972529c8b3a5"
branch_labels = None
depends_on = None

INCOME_LEAVES = [
    ("Salary", "salary"),
    ("Interest", "interest"),
    ("Refunds & Cashback", "refunds-and-cashback"),
    ("Other Income", "other-income"),
]


def ensure_income_tree(conn: Connection) -> None:
    """For every user: create the income root and any missing leaf (skipped by path), then
    re-point income transactions' components on ``expenses/miscellaneous/other`` to
    ``income/other-income``. Idempotent. A user's own ``income`` root is respected; a
    root that is a leaf holding transactions is left alone."""
    conn.execute(
        text(
            """
            INSERT INTO categories (id, user_id, name, parent_id, path, level, sort_order, is_leaf, is_default)
            SELECT gen_random_uuid(), u.id, 'Income', NULL, 'income', 0,
                   COALESCE((SELECT MAX(c.sort_order) + 1 FROM categories c
                             WHERE c.user_id = u.id AND c.parent_id IS NULL), 0),
                   false, true
            FROM users u
            WHERE NOT EXISTS (SELECT 1 FROM categories c WHERE c.user_id = u.id AND c.path = 'income')
            """
        )
    )
    for order, (name, slug) in enumerate(INCOME_LEAVES):
        conn.execute(
            text(
                """
                INSERT INTO categories (id, user_id, name, parent_id, path, level, sort_order, is_leaf, is_default)
                SELECT gen_random_uuid(), r.user_id, CAST(:name AS varchar), r.id, CAST(:path AS varchar), 1,
                       CAST(:sort_order AS integer), true, true
                FROM categories r
                WHERE r.path = 'income'
                  AND NOT EXISTS (SELECT 1 FROM categories c WHERE c.user_id = r.user_id AND c.path = :path)
                  AND NOT (r.is_leaf AND EXISTS (
                        SELECT 1 FROM transaction_components tc WHERE tc.category_id = r.id))
                """
            ),
            {"name": name, "path": f"income/{slug}", "sort_order": order},
        )
    conn.execute(
        text(
            """
            UPDATE categories r SET is_leaf = false
            WHERE r.path = 'income' AND r.is_leaf
              AND EXISTS (SELECT 1 FROM categories c WHERE c.parent_id = r.id)
            """
        )
    )
    conn.execute(
        text(
            """
            UPDATE transaction_components tc SET category_id = oi.id
            FROM transactions t, categories ex, categories oi
            WHERE tc.transaction_id = t.id AND t.type = 'income'
              AND tc.category_id = ex.id AND ex.path = 'expenses/miscellaneous/other'
              AND ex.user_id = t.user_id
              AND oi.user_id = t.user_id AND oi.path = 'income/other-income' AND oi.is_leaf
            """
        )
    )


def remove_income_tree(conn: Connection) -> None:
    """Reverse of :func:`ensure_income_tree`. There is no marker column, so the re-pointing is
    undone for every income-transaction component now on ``income/other-income`` (the
    same set the upgrade touched, plus any the user later put there). Seeded
    (``is_default``) income categories are then deleted only when unreferenced."""
    conn.execute(
        text(
            """
            UPDATE transaction_components tc SET category_id = ex.id
            FROM transactions t, categories oi, categories ex
            WHERE tc.transaction_id = t.id AND t.type = 'income'
              AND tc.category_id = oi.id AND oi.path = 'income/other-income'
              AND oi.user_id = t.user_id
              AND ex.user_id = t.user_id AND ex.path = 'expenses/miscellaneous/other'
            """
        )
    )
    conn.execute(
        text(
            """
            DELETE FROM categories c
            WHERE c.is_default AND c.path LIKE 'income/%' AND c.level = 1
              AND NOT EXISTS (SELECT 1 FROM transaction_components tc WHERE tc.category_id = c.id)
            """
        )
    )
    conn.execute(
        text(
            """
            DELETE FROM categories r
            WHERE r.is_default AND r.path = 'income' AND r.parent_id IS NULL
              AND NOT EXISTS (SELECT 1 FROM categories c WHERE c.parent_id = r.id)
              AND NOT EXISTS (SELECT 1 FROM transaction_components tc WHERE tc.category_id = r.id)
            """
        )
    )
    # A user's own (non-default) `income` root that has no children left is a leaf again.
    conn.execute(
        text(
            """
            UPDATE categories r SET is_leaf = true
            WHERE r.path = 'income' AND r.parent_id IS NULL AND NOT r.is_default AND NOT r.is_leaf
              AND NOT EXISTS (SELECT 1 FROM categories c WHERE c.parent_id = r.id)
            """
        )
    )


def upgrade() -> None:
    ensure_income_tree(op.get_bind())


def downgrade() -> None:
    remove_income_tree(op.get_bind())
