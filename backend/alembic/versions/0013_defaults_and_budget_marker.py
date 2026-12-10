"""more default categories and tags, and the markers that keep them one-time

Adds users.defaults_version (which version of the default categories and tags the user was given) and
users.budgets_auto_at (when starter budgets were first tried). Then gives every existing user the Phase 20
defaults ONCE and stamps them with version 1.

What a user already has is never touched, and nothing a user removed comes back:
- a category is added only when no category with that path exists for the user (a renamed category keeps its
  path, so it blocks its default; a deleted Phase 1-19 default is not one of the additions);
- a leaf is added only under a parent that exists (a deleted group is not recreated for it) and that is not itself
  a leaf (a group whose leaves were all deleted became a leaf and may hold spend; a user-made leaf "Family" too); the new group
  "Family" is created because no user ever had it;
- a tag is added only when the user has no tag with that name, case-insensitively.
The stamp is set in the same transaction, so a later run of this step, or a deleted Phase 20 default, never
re-adds anything. Users created after this version are seeded with everything and stamped by the application.

The category and tag lists are copied here on purpose: a migration must not change when app/auth/seed.py does.

Downgrade drops the two columns. Categories and tags that were added stay (they are the user's now).

Revision ID: 0013
Revises: 0011
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0013'
down_revision: Union[str, None] = '0012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

VERSION = 1
GROUPS = [("Family", "family")]
LEAVES = [
    ("essentials", "Fuel", "fuel"),
    ("essentials", "Mobile & Internet", "mobile-and-internet"),
    ("essentials", "Household Help", "household-help"),
    ("essentials", "Society Maintenance", "society-maintenance"),
    ("food-and-dining", "Cafes & Coffee", "cafes-and-coffee"),
    ("food-and-dining", "Office Meals", "office-meals"),
    ("lifestyle", "Online Shopping", "online-shopping"),
    ("lifestyle", "Salon & Spa", "salon-and-spa"),
    ("travel", "Cabs & Auto", "cabs-and-auto"),
    ("travel", "Parking & Tolls", "parking-and-tolls"),
    ("financial", "Credit Card Fees", "credit-card-fees"),
    ("financial", "Interest Paid", "interest-paid"),
    ("family", "Kids & School", "kids-and-school"),
    ("family", "Parents", "parents"),
    ("family", "Gifts for Family", "gifts-for-family"),
]
TAGS = [
    ("family", "#E91E63"), ("friends", "#3498DB"), ("office", "#7F8C8D"), ("festival", "#F39C12"),
    ("medical", "#C0392B"), ("online", "#1ABC9C"), ("cash", "#27AE60"), ("trip", "#00B894"),
    ("subscription", "#8E44AD"), ("weekend", "#FD79A8"),
]


def apply_defaults(conn) -> int:
    """Give each user stamped below VERSION the additions above, then stamp them. Returns users updated."""
    users = [r[0] for r in conn.execute(sa.text("SELECT id FROM users WHERE defaults_version < :v"), {"v": VERSION})]
    for user_id in users:
        rows = conn.execute(sa.text("SELECT id, path, sort_order, level, is_leaf FROM categories WHERE user_id = :u"), {"u": user_id}).all()
        by_path = {r.path: r.id for r in rows}
        leaf_paths = {r.path for r in rows if r.is_leaf}  # a leaf holds spend: it never gets children
        root = by_path.get("expenses")
        if root is not None:
            order = max((r.sort_order for r in rows if r.level == 1 and r.path.startswith("expenses/")), default=-1) + 1
            for name, slug in GROUPS:
                path = f"expenses/{slug}"
                if path in by_path:
                    continue
                new_id = uuid.uuid4()
                conn.execute(sa.text(
                    "INSERT INTO categories (id, user_id, name, parent_id, path, level, sort_order, is_leaf, is_default)"
                    " VALUES (:id, :u, :n, :p, :path, 1, :o, false, true)"
                ), {"id": new_id, "u": user_id, "n": name, "p": root, "path": path, "o": order})
                by_path[path] = new_id
                order += 1
            for parent_slug, name, slug in LEAVES:
                parent = by_path.get(f"expenses/{parent_slug}")
                path = f"expenses/{parent_slug}/{slug}"
                if parent is None or path in by_path or f"expenses/{parent_slug}" in leaf_paths:
                    continue
                new_id = uuid.uuid4()
                conn.execute(sa.text(
                    "INSERT INTO categories (id, user_id, name, parent_id, path, level, sort_order, is_leaf, is_default)"
                    " VALUES (:id, :u, :n, :p, :path, 2, 0, true, true)"
                ), {"id": new_id, "u": user_id, "n": name, "p": parent, "path": path})
                by_path[path] = new_id
        have = {r[0].lower() for r in conn.execute(sa.text("SELECT name FROM tags WHERE user_id = :u"), {"u": user_id})}
        for name, color in TAGS:
            if name.lower() in have:
                continue
            conn.execute(sa.text("INSERT INTO tags (id, user_id, name, color) VALUES (:id, :u, :n, :c)"),
                         {"id": uuid.uuid4(), "u": user_id, "n": name, "c": color})
        conn.execute(sa.text("UPDATE users SET defaults_version = :v WHERE id = :u"), {"v": VERSION, "u": user_id})
    return len(users)


def upgrade() -> None:
    op.add_column('users', sa.Column('defaults_version', sa.Integer(), server_default=sa.text('0'), nullable=False))
    op.add_column('users', sa.Column('budgets_auto_at', sa.DateTime(timezone=True), nullable=True))
    apply_defaults(op.get_bind())


def downgrade() -> None:
    op.drop_column('users', 'budgets_auto_at')
    op.drop_column('users', 'defaults_version')
