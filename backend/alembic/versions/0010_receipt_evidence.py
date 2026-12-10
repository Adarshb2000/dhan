"""receipts as evidence for duplicate detection

Adds transaction_evidence.method (a receipt's payment line: card | upi | cash | unknown) and narrows the UPI-key
unique index to bank documents: a receipt's reference is read by OCR, is only ever compared for equality, and
must never own the key.

Backfill, where the database still holds the data:
- every non-discarded transaction made from a receipt gets one primary evidence row (amount, account, the
  stored date at day precision: the printed time was never kept; the card last four from the account);
- every receipt that merged into a bank transaction gets one 'duplicate' evidence row on that transaction;
- both carry the SHA-256 of the stored file when the file is still on disk (a missing file is skipped; no row
  is lost for it).
No row carries a method or a reference: those were never stored. A row whose amount is not a valid positive
amount is skipped, never guessed.

Downgrade deletes every receipt evidence row. That includes the undo snapshots of receipt "Same" merges (a
dropped receipt copy can no longer be separated again) and the evidence that links a merged receipt to its bank
transaction; the merge itself, held on the task, is unaffected. The upgrade rebuilds only what the backfill can.

Revision ID: 0010
Revises: 0009
"""
import hashlib
import json
import os
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, time, timedelta, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0010'
down_revision: Union[str, None] = '0009'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MAX_HASHED_BYTES = 64 * 1024 * 1024
IST = timezone(timedelta(hours=5, minutes=30))
OLD_PREDICATE = "rrn IS NOT NULL AND link = 'primary' AND NOT separated"
NEW_PREDICATE = OLD_PREDICATE + " AND kind <> 'receipt'"


def _sha(path: str | None) -> str | None:
    if not path:
        return None
    try:
        if os.path.getsize(path) > MAX_HASHED_BYTES:
            return None
        digest = hashlib.sha256()
        with open(path, 'rb') as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b''):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def upgrade() -> None:
    op.add_column('transaction_evidence', sa.Column('method', sa.String(length=7), nullable=True))
    op.drop_index('uq_transaction_evidence_upi_key', table_name='transaction_evidence')
    op.create_index(
        'uq_transaction_evidence_upi_key', 'transaction_evidence', ['user_id', 'rrn', 'amount', 'direction'], unique=True,
        postgresql_where=sa.text(NEW_PREDICATE),
    )
    _backfill()


def _backfill() -> None:
    conn = op.get_bind()
    insert = sa.text(
        "INSERT INTO transaction_evidence (id, user_id, transaction_id, kind, link, task_id, amount, currency, direction,"
        " account_id, last_four, occurred_at, time_precision, time_source, merchant, file_sha256, merge)"
        " VALUES (gen_random_uuid(), :user_id, :transaction_id, 'receipt', :link, :task_id, :amount, :currency, 'debit',"
        " :account_id, :last_four, :occurred_at, 'day', 'receipt_print', :merchant, :file_sha256, CAST(:merge AS jsonb))"
    )
    already = {r[0] for r in conn.execute(sa.text("SELECT task_id FROM transaction_evidence WHERE kind = 'receipt' AND task_id IS NOT NULL"))}
    batch: list[dict] = []

    def add(row: dict) -> None:
        batch.append(row)
        if len(batch) >= 500:
            conn.execute(insert, list(batch))
            batch.clear()

    # 1. Transactions made from a receipt.
    owns = conn.execute(sa.text(
        "SELECT t.id, t.user_id, t.ai_task_id, t.total_amount, t.currency, t.source_account_id, t.date, t.description,"
        " a.last_four_digits, r.file_path"
        " FROM transactions t LEFT JOIN accounts a ON a.id = t.source_account_id"
        " LEFT JOIN receipts r ON r.ai_task_id = t.ai_task_id"
        " WHERE t.ai_source = 'receipt' AND t.status <> 'discarded' AND t.type = 'expense' AND t.source_account_id IS NOT NULL"
        " ORDER BY t.created_at, t.id"
    )).mappings().all()
    for r in owns:
        if r['ai_task_id'] is not None:  # a receipt transaction whose task is gone still gets its row
            if r['ai_task_id'] in already:
                continue
            already.add(r['ai_task_id'])
        add(dict(
            user_id=r['user_id'], transaction_id=r['id'], link='primary', task_id=r['ai_task_id'], amount=r['total_amount'],
            currency=r['currency'], account_id=r['source_account_id'], last_four=r['last_four_digits'], occurred_at=r['date'],
            merchant=(r['description'] or None) and r['description'][:500], file_sha256=_sha(r['file_path']), merge=None,
        ))

    # 2. Receipts merged into a bank transaction.
    merged = conn.execute(sa.text(
        "SELECT k.id AS task_id, k.user_id, k.matched_transaction_id AS tx_id, k.parsed_result, t.currency, t.source_account_id,"
        " a.last_four_digits, r.file_path"
        " FROM ai_tasks k JOIN transactions t ON t.id = k.matched_transaction_id"
        " LEFT JOIN accounts a ON a.id = t.source_account_id LEFT JOIN receipts r ON r.ai_task_id = k.id"
        " WHERE k.type = 'receipt' AND k.status = 'completed' AND t.status <> 'discarded'"
        " AND k.parsed_result -> 'merge' ->> 'merged' = 'true' AND t.type = 'expense'"
        " ORDER BY k.created_at, k.id"
    )).mappings().all()
    for r in merged:
        if r['task_id'] in already:
            continue
        parsed = r['parsed_result']
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
        if not isinstance(parsed, dict):
            continue
        try:
            amount = Decimal(str(parsed['total_amount'])).quantize(Decimal('0.01'))
            day = date.fromisoformat(str(parsed.get('date') or parsed.get('date_assumed')))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue
        if not amount.is_finite() or amount <= 0 or amount >= Decimal('1e13'):
            continue
        already.add(r['task_id'])
        add(dict(
            user_id=r['user_id'], transaction_id=r['tx_id'], link='duplicate', task_id=r['task_id'], amount=amount,
            currency=r['currency'], account_id=r['source_account_id'], last_four=r['last_four_digits'],
            occurred_at=datetime.combine(day, time(12), tzinfo=IST), merchant=(parsed.get('store_name') or None) and str(parsed['store_name'])[:500],
            file_sha256=_sha(r['file_path']), merge=json.dumps({'receipt_merge': True}),
        ))
    if batch:
        conn.execute(insert, batch)


def downgrade() -> None:
    op.execute("DELETE FROM transaction_evidence WHERE kind = 'receipt'")
    op.drop_index('uq_transaction_evidence_upi_key', table_name='transaction_evidence')
    op.create_index(
        'uq_transaction_evidence_upi_key', 'transaction_evidence', ['user_id', 'rrn', 'amount', 'direction'], unique=True,
        postgresql_where=sa.text(OLD_PREDICATE),
    )
    op.drop_column('transaction_evidence', 'method')
