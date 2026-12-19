"""access_requests: public requests for an account or a new password

23.2: a visitor asks for an account, or a user who forgot the password asks for a new one; an admin handles it on the
Users page. The partial unique indexes allow one pending request per email (access) and per account (password_reset).

Revision ID: 0026
Revises: 0025
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0026'
down_revision: Union[str, None] = '0025'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'access_requests',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('kind', sa.String(length=16), nullable=False),
        sa.Column('email', sa.String(length=255), nullable=True),
        sa.Column('name', sa.String(length=100), nullable=True),
        sa.Column('message', sa.String(length=500), nullable=True),
        sa.Column('identifier', sa.String(length=255), nullable=True),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=True),
        sa.Column('status', sa.String(length=12), server_default=sa.text("'pending'"), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('handled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('handled_by', postgresql.UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.CheckConstraint("kind IN ('access', 'password_reset')", name='ck_access_requests_kind'),
        sa.CheckConstraint("status IN ('pending', 'done', 'dismissed')", name='ck_access_requests_status'),
    )
    op.create_index('ix_access_requests_user_id', 'access_requests', ['user_id'])
    op.create_index(
        'uq_access_requests_pending_email', 'access_requests', ['email'], unique=True,
        postgresql_where=sa.text("status = 'pending' AND kind = 'access'"),
    )
    op.create_index(
        'uq_access_requests_pending_user', 'access_requests', ['user_id'], unique=True,
        postgresql_where=sa.text("status = 'pending' AND kind = 'password_reset'"),
    )


def downgrade() -> None:
    op.drop_table('access_requests')
