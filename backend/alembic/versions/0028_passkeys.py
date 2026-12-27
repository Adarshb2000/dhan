"""passkeys and webauthn_challenges: sign in with a passkey, optionally open the Inbox with it

24.2: a passkey is a WebAuthn credential. Its row holds the public key, a counter, and optionally the user's mail
private key wrapped in the browser by the authenticator's PRF output (the server never sees that output). Challenges
live in the database for 5 minutes so any worker can verify what another handed out.

Revision ID: 0028
Revises: 0027
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0028'
down_revision: Union[str, None] = '0027'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'passkeys',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('credential_id', sa.LargeBinary(), nullable=False, unique=True),
        sa.Column('public_key', sa.LargeBinary(), nullable=False),
        sa.Column('sign_count', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
        sa.Column('transports', sa.String(length=100), nullable=True),
        sa.Column('name', sa.String(length=60), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('prf_salt', sa.LargeBinary(), nullable=True),
        sa.Column('mail_key_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('mail_key_wrapped', sa.LargeBinary(), nullable=True),
    )
    op.create_index('ix_passkeys_user_id', 'passkeys', ['user_id'])
    op.create_table(
        'webauthn_challenges',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('challenge', sa.LargeBinary(), nullable=False, unique=True),
        sa.Column('kind', sa.String(length=8), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=True),
        sa.Column('prf_salt', sa.LargeBinary(), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('register', 'login')", name='ck_webauthn_challenges_kind'),
    )
    op.create_index('ix_webauthn_challenges_expires_at', 'webauthn_challenges', ['expires_at'])


def downgrade() -> None:
    op.drop_table('webauthn_challenges')
    op.drop_table('passkeys')
