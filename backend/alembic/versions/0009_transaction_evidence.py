"""time of day and evidence for duplicate detection

Adds transactions.time_precision ('second' | 'minute' | 'day', default 'day': every existing row is a bare date)
and transactions.time_source, the transaction_evidence table (one row per source document that fed a
transaction) and duplicate_pairs (pairs the user called different purchases).

Backfill: every existing, non-discarded SMS, email and statement transaction gets one primary evidence row
from what the database still holds (amount, direction, account, date, and the UPI reference found by regex in an
SMS body or a statement's notes). Mail text is erased or sealed, so mail rows carry no reference or hash; no row
carries a content hash (it is keyed from SECRETS_KEY, which a migration does not use). A reference already taken by
an earlier row is left off the later one, as the unique index allows one live primary per UPI key.

Revision ID: 0009
Revises: 0008
"""
import json
import re
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0009'
down_revision: Union[str, None] = '0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The same pattern the application reads bank text with (app.ai.parsing._RRN_LABELLED), copied so this
# migration never changes with the code.
_RRN = re.compile(
    r"(?:UPI[\s/:-]*(?:Ref(?:erence)?\.?[\s]*(?:No\.?|Number|ID)?|RRN)|\bRRN|\bRef(?:erence)?\.?\s*(?:No\.?|Number)?|Refno\.?"
    r"|\bUPI\s*:|UPI/(?:P2[MAP]|MOB|[A-Z0-9]{3,6})/)\s*[:#.-]?\s*(\d{12})(?![\d@A-Za-z])",
    re.IGNORECASE,
)
_MOBILE = re.compile(r"91[6-9]\d{9}")


def _rrn(text: str | None) -> str | None:
    flat = " ".join((text or "").split())
    for match in _RRN.finditer(flat):
        if _MOBILE.fullmatch(match.group(1)) and "P2A" in match.group(0).upper():
            continue  # a person-to-account payee slot holds a phone number
        return match.group(1)
    return None


def upgrade() -> None:
    op.add_column('transactions', sa.Column('time_precision', sa.String(length=6), server_default=sa.text("'day'"), nullable=False))
    op.add_column('transactions', sa.Column('time_source', sa.String(length=16), nullable=True))
    op.create_check_constraint('ck_transactions_time_precision', 'transactions', "time_precision IN ('second', 'minute', 'day')")
    op.execute("UPDATE transactions SET time_source = 'statement' WHERE ai_source = 'statement'")
    op.execute("UPDATE transactions SET time_source = 'manual' WHERE ai_source = 'manual'")

    op.create_table(
        'transaction_evidence',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('transaction_id', sa.UUID(), nullable=False),
        sa.Column('kind', sa.String(length=14), nullable=False),
        sa.Column('link', sa.String(length=9), server_default=sa.text("'primary'"), nullable=False),
        sa.Column('separated', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('task_id', sa.UUID(), nullable=True),
        sa.Column('statement_import_id', sa.UUID(), nullable=True),
        sa.Column('amount', sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('direction', sa.String(length=6), nullable=False),
        sa.Column('account_id', sa.UUID(), nullable=True),
        sa.Column('last_four', sa.String(length=4), nullable=True),
        sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('time_precision', sa.String(length=6), nullable=False),
        sa.Column('time_source', sa.String(length=16), nullable=True),
        sa.Column('received_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('merchant', sa.String(length=500), nullable=True),
        sa.Column('rrn', sa.String(length=12), nullable=True),
        sa.Column('content_hash', sa.String(length=64), nullable=True),
        sa.Column('file_sha256', sa.String(length=64), nullable=True),
        sa.Column('possible_of', sa.UUID(), nullable=True),
        sa.Column('possible_reason', sa.String(length=300), nullable=True),
        sa.Column('merge', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['transaction_id'], ['transactions.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['task_id'], ['ai_tasks.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['statement_import_id'], ['statement_imports.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['account_id'], ['accounts.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['possible_of'], ['transactions.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.CheckConstraint("kind IN ('sms', 'email', 'receipt', 'statement_row')", name='ck_transaction_evidence_kind'),
        sa.CheckConstraint("link IN ('primary', 'duplicate')", name='ck_transaction_evidence_link'),
        sa.CheckConstraint("direction IN ('debit', 'credit')", name='ck_transaction_evidence_direction'),
        sa.CheckConstraint("time_precision IN ('second', 'minute', 'day')", name='ck_transaction_evidence_precision'),
    )
    op.create_index('ix_transaction_evidence_transaction', 'transaction_evidence', ['transaction_id'])
    op.create_index('ix_transaction_evidence_task', 'transaction_evidence', ['task_id'])
    op.create_index('ix_transaction_evidence_user_rrn', 'transaction_evidence', ['user_id', 'rrn'], postgresql_where=sa.text('rrn IS NOT NULL'))
    op.create_index('ix_transaction_evidence_user_hash', 'transaction_evidence', ['user_id', 'content_hash'], postgresql_where=sa.text('content_hash IS NOT NULL'))
    op.create_index('ix_transaction_evidence_user_amount', 'transaction_evidence', ['user_id', 'amount', 'occurred_at'])
    op.create_index(
        'uq_transaction_evidence_upi_key', 'transaction_evidence', ['user_id', 'rrn', 'amount', 'direction'], unique=True,
        postgresql_where=sa.text("rrn IS NOT NULL AND link = 'primary' AND NOT separated"),
    )
    op.create_table(
        'duplicate_pairs',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('tx_low', sa.UUID(), nullable=False),
        sa.Column('tx_high', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['tx_low'], ['transactions.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['tx_high'], ['transactions.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id', 'tx_low', 'tx_high', name='uq_duplicate_pairs'),
        sa.CheckConstraint('tx_low < tx_high', name='ck_duplicate_pairs_order'),
    )
    _backfill()


def _backfill() -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text(
        "SELECT t.id, t.user_id, t.ai_source, t.type, t.total_amount, t.currency, t.date, t.source_account_id,"
        " t.destination_account_id, t.ai_task_id, t.statement_import_id, t.notes, t.description,"
        " a.type AS task_type, a.raw_input, a.parsed_result ->> 'account_id' AS bank_account"
        " FROM transactions t LEFT JOIN ai_tasks a ON a.id = t.ai_task_id"
        " WHERE t.ai_source IN ('sms', 'email', 'statement') AND t.status <> 'discarded'"
        " ORDER BY t.created_at, t.id"
    )).mappings().all()
    if not rows:
        return
    last_fours = {
        r[0]: r[1] for r in conn.execute(sa.text("SELECT id, last_four_digits FROM accounts WHERE last_four_digits IS NOT NULL"))
    }
    seen: set[tuple] = set()
    batch: list[dict] = []
    insert = sa.text(
        "INSERT INTO transaction_evidence (id, user_id, transaction_id, kind, link, task_id, statement_import_id, amount, currency,"
        " direction, account_id, last_four, occurred_at, time_precision, merchant, rrn)"
        " VALUES (gen_random_uuid(), :user_id, :transaction_id, :kind, 'primary', :task_id, :statement_import_id, :amount, :currency,"
        " :direction, :account_id, :last_four, :occurred_at, 'day', :merchant, :rrn)"
    )
    for r in rows:
        if r["type"] == "expense":
            direction, account = "debit", r["source_account_id"]
        elif r["type"] == "income":
            direction, account = "credit", r["destination_account_id"]
        elif r["bank_account"] and str(r["source_account_id"]) == r["bank_account"]:
            direction, account = "debit", r["source_account_id"]
        elif r["bank_account"] and str(r["destination_account_id"]) == r["bank_account"]:
            direction, account = "credit", r["destination_account_id"]
        else:
            continue
        if account is None:
            continue
        kind = {"sms": "sms", "email": "email", "statement": "statement_row"}[r["ai_source"]]
        text = None
        if kind == "statement_row":
            text = r["notes"]
        elif kind == "sms" and r["raw_input"] and not r["raw_input"].startswith("enc:"):
            try:
                text = json.loads(r["raw_input"]).get("body")
            except (ValueError, AttributeError):
                text = None
        rrn = _rrn(text)
        key = (r["user_id"], rrn, r["total_amount"], direction)
        if rrn is not None:
            if key in seen:
                rrn = None
            else:
                seen.add(key)
        batch.append(
            dict(
                user_id=r["user_id"], transaction_id=r["id"], kind=kind, task_id=r["ai_task_id"],
                statement_import_id=r["statement_import_id"], amount=r["total_amount"], currency=r["currency"],
                direction=direction, account_id=account, last_four=last_fours.get(account), occurred_at=r["date"],
                merchant=(r["description"] or None) and r["description"][:500], rrn=rrn,
            )
        )
        if len(batch) >= 500:
            conn.execute(insert, batch)
            batch = []
    if batch:
        conn.execute(insert, batch)


def downgrade() -> None:
    op.drop_table('duplicate_pairs')
    op.drop_index('uq_transaction_evidence_upi_key', table_name='transaction_evidence')
    op.drop_index('ix_transaction_evidence_user_amount', table_name='transaction_evidence')
    op.drop_index('ix_transaction_evidence_user_hash', table_name='transaction_evidence')
    op.drop_index('ix_transaction_evidence_user_rrn', table_name='transaction_evidence')
    op.drop_index('ix_transaction_evidence_task', table_name='transaction_evidence')
    op.drop_index('ix_transaction_evidence_transaction', table_name='transaction_evidence')
    op.drop_table('transaction_evidence')
    op.drop_constraint('ck_transactions_time_precision', 'transactions', type_='check')
    op.drop_column('transactions', 'time_source')
    op.drop_column('transactions', 'time_precision')
