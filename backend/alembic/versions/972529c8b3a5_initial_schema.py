"""initial schema

Revision ID: 972529c8b3a5
Revises:
Create Date: 2026-08-08 08:45:25.175767

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '972529c8b3a5'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- users (no FKs) ---
    op.create_table('users',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('email', sa.String(length=255), nullable=False),
    sa.Column('password_hash', sa.String(length=255), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('date_of_birth', sa.Date(), nullable=True),
    sa.Column('default_currency', sa.String(length=3), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_users_email'), 'users', ['email'], unique=True)

    # --- accounts -> users ---
    op.create_table('accounts',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('type', sa.Enum('bank', 'credit_card', 'wallet', 'cash', 'splits', name='account_type'), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('last_four_digits', sa.String(length=4), nullable=True),
    sa.Column('bank_name', sa.String(length=100), nullable=True),
    sa.Column('opening_balance', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('icon', sa.String(length=50), nullable=True),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_accounts_user_id', 'accounts', ['user_id'], unique=False)
    op.create_index('ix_accounts_user_type', 'accounts', ['user_id', 'type'], unique=False)

    # --- categories -> users, self-ref parent_id ---
    op.create_table('categories',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('parent_id', sa.UUID(), nullable=True),
    sa.Column('path', sa.String(length=500), nullable=False),
    sa.Column('level', sa.Integer(), nullable=False),
    sa.Column('sort_order', sa.Integer(), nullable=False),
    sa.Column('spending_limit', sa.Numeric(precision=15, scale=2), nullable=True),
    sa.Column('spending_limit_period', sa.Enum('monthly', 'weekly', 'yearly', name='spending_limit_period'), nullable=True),
    sa.Column('is_leaf', sa.Boolean(), nullable=False),
    sa.Column('is_default', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['parent_id'], ['categories.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_categories_parent_id', 'categories', ['parent_id'], unique=False)
    op.create_index('ix_categories_path', 'categories', ['path'], unique=False)
    op.create_index('ix_categories_user_id', 'categories', ['user_id'], unique=False)

    # --- tags -> users ---
    op.create_table('tags',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=False),
    sa.Column('name', sa.String(length=50), nullable=False),
    sa.Column('color', sa.String(length=7), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_id', 'name', name='uq_tags_user_name')
    )
    op.create_index('ix_tags_user_id', 'tags', ['user_id'], unique=False)

    # --- transactions -> users, accounts; ai_task_id FK added later (circular with ai_tasks) ---
    op.create_table('transactions',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=False),
    sa.Column('date', sa.DateTime(timezone=True), nullable=False),
    sa.Column('description', sa.String(length=500), nullable=False),
    sa.Column('total_amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('exchange_rate', sa.Numeric(precision=12, scale=6), nullable=False),
    sa.Column('type', sa.Enum('expense', 'income', 'transfer', 'casino_bet', name='transaction_type'), nullable=False),
    sa.Column('source_account_id', sa.UUID(), nullable=True),
    sa.Column('destination_account_id', sa.UUID(), nullable=True),
    sa.Column('status', sa.Enum('confirmed', 'pending_review', 'discarded', name='transaction_status'), nullable=False),
    sa.Column('ai_source', sa.Enum('manual', 'sms', 'email', 'receipt', 'casino', name='ai_source'), nullable=False),
    sa.Column('ai_confidence', sa.Numeric(precision=3, scale=2), nullable=True),
    sa.Column('ai_task_id', sa.UUID(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['destination_account_id'], ['accounts.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['source_account_id'], ['accounts.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_transactions_ai_task_id', 'transactions', ['ai_task_id'], unique=False)
    op.create_index('ix_transactions_date', 'transactions', ['date'], unique=False)
    op.create_index('ix_transactions_destination_account_id', 'transactions', ['destination_account_id'], unique=False)
    op.create_index('ix_transactions_source_account_id', 'transactions', ['source_account_id'], unique=False)
    op.create_index('ix_transactions_status', 'transactions', ['status'], unique=False)
    op.create_index('ix_transactions_user_date', 'transactions', ['user_id', 'date'], unique=False)
    op.create_index('ix_transactions_user_id', 'transactions', ['user_id'], unique=False)

    # --- transaction_components -> transactions, categories ---
    op.create_table('transaction_components',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('transaction_id', sa.UUID(), nullable=False),
    sa.Column('category_id', sa.UUID(), nullable=True),
    sa.Column('amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('description', sa.String(length=255), nullable=True),
    sa.ForeignKeyConstraint(['category_id'], ['categories.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['transaction_id'], ['transactions.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_transaction_components_category_id', 'transaction_components', ['category_id'], unique=False)
    op.create_index('ix_transaction_components_transaction_id', 'transaction_components', ['transaction_id'], unique=False)

    # --- transaction_tags -> transactions, tags ---
    op.create_table('transaction_tags',
    sa.Column('transaction_id', sa.UUID(), nullable=False),
    sa.Column('tag_id', sa.UUID(), nullable=False),
    sa.ForeignKeyConstraint(['tag_id'], ['tags.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['transaction_id'], ['transactions.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('transaction_id', 'tag_id')
    )

    # --- splits -> transactions, transaction_components ---
    op.create_table('splits',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('transaction_id', sa.UUID(), nullable=False),
    sa.Column('component_id', sa.UUID(), nullable=True),
    sa.Column('person_name', sa.String(length=100), nullable=False),
    sa.Column('amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('type', sa.Enum('owed_to_me', 'i_owe', name='split_type'), nullable=False),
    sa.Column('is_settled', sa.Boolean(), nullable=False),
    sa.Column('settled_date', sa.Date(), nullable=True),
    sa.Column('notes', sa.String(length=255), nullable=True),
    sa.ForeignKeyConstraint(['component_id'], ['transaction_components.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['transaction_id'], ['transactions.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_splits_component_id', 'splits', ['component_id'], unique=False)
    op.create_index('ix_splits_transaction_id', 'splits', ['transaction_id'], unique=False)

    # --- ai_tasks -> users, transactions ---
    op.create_table('ai_tasks',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=False),
    sa.Column('type', sa.Enum('sms', 'email', 'receipt', name='ai_task_type'), nullable=False),
    sa.Column('raw_input', sa.Text(), nullable=True),
    sa.Column('parsed_result', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('status', sa.Enum('queued', 'processing', 'completed', 'failed', name='ai_task_status'), nullable=False),
    sa.Column('confidence', sa.Numeric(precision=3, scale=2), nullable=True),
    sa.Column('linked_transaction_id', sa.UUID(), nullable=True),
    sa.Column('matched_transaction_id', sa.UUID(), nullable=True),
    sa.Column('error_message', sa.Text(), nullable=True),
    sa.Column('claimed_by', sa.String(length=100), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('processed_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['linked_transaction_id'], ['transactions.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['matched_transaction_id'], ['transactions.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_ai_tasks_queued', 'ai_tasks', ['status', 'created_at'], unique=False)
    op.create_index('ix_ai_tasks_status', 'ai_tasks', ['status'], unique=False)
    op.create_index('ix_ai_tasks_user_id', 'ai_tasks', ['user_id'], unique=False)

    # Circular FK transactions.ai_task_id -> ai_tasks, resolved after both tables exist.
    op.create_foreign_key(
        'fk_transactions_ai_task_id', 'transactions', 'ai_tasks',
        ['ai_task_id'], ['id'], ondelete='SET NULL',
    )

    # --- budgets -> users ---
    op.create_table('budgets',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('amount', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('period_type', sa.Enum('daily', 'weekly', 'biweekly', 'monthly', 'quarterly', 'half_yearly', 'yearly', name='budget_period_type'), nullable=False),
    sa.Column('start_date', sa.Date(), nullable=True),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_budgets_user_active', 'budgets', ['user_id', 'is_active'], unique=False)
    op.create_index('ix_budgets_user_id', 'budgets', ['user_id'], unique=False)

    # --- budget_categories -> budgets, categories ---
    op.create_table('budget_categories',
    sa.Column('budget_id', sa.UUID(), nullable=False),
    sa.Column('category_id', sa.UUID(), nullable=False),
    sa.ForeignKeyConstraint(['budget_id'], ['budgets.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['category_id'], ['categories.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('budget_id', 'category_id')
    )

    # --- receipts -> ai_tasks ---
    op.create_table('receipts',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('ai_task_id', sa.UUID(), nullable=False),
    sa.Column('file_path', sa.String(length=500), nullable=False),
    sa.Column('file_type', sa.Enum('pdf', 'image', name='receipt_file_type'), nullable=False),
    sa.Column('original_filename', sa.String(length=255), nullable=False),
    sa.Column('ocr_text', sa.Text(), nullable=True),
    sa.Column('is_password_protected', sa.Boolean(), nullable=False),
    sa.Column('password_used', sa.String(length=100), nullable=True),
    sa.ForeignKeyConstraint(['ai_task_id'], ['ai_tasks.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_receipts_ai_task_id', 'receipts', ['ai_task_id'], unique=False)

    # --- currency_rates (no FKs) ---
    op.create_table('currency_rates',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('base_currency', sa.String(length=3), nullable=False),
    sa.Column('target_currency', sa.String(length=3), nullable=False),
    sa.Column('rate', sa.Numeric(precision=12, scale=6), nullable=False),
    sa.Column('fetched_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('base_currency', 'target_currency', 'fetched_at', name='uq_currency_base_target_date')
    )

    # --- casino_sessions -> users ---
    op.create_table('casino_sessions',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=False),
    sa.Column('month', sa.Date(), nullable=False),
    sa.Column('leisure_cap_snapshot', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('winnings_cap', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('total_wagered', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('total_won_lost', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_casino_sessions_user_id', 'casino_sessions', ['user_id'], unique=False)
    op.create_index('ix_casino_sessions_user_month', 'casino_sessions', ['user_id', 'month'], unique=False)

    # --- casino_bets -> casino_sessions, transactions ---
    op.create_table('casino_bets',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('session_id', sa.UUID(), nullable=False),
    sa.Column('game', sa.Enum('blackjack', 'roulette', name='casino_game'), nullable=False),
    sa.Column('stake', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('outcome', sa.Enum('win', 'loss', 'push', name='casino_outcome'), nullable=True),
    sa.Column('payout', sa.Numeric(precision=15, scale=2), nullable=False),
    sa.Column('settled_transaction_id', sa.UUID(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['session_id'], ['casino_sessions.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['settled_transaction_id'], ['transactions.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_casino_bets_session_id', 'casino_bets', ['session_id'], unique=False)
    op.create_index('ix_casino_bets_settled_transaction_id', 'casino_bets', ['settled_transaction_id'], unique=False)

    # --- component_net_amounts view (Invariant 2: spend aggregation reads this) ---
    op.execute(
        """
        CREATE VIEW component_net_amounts AS
        SELECT
          tc.id AS component_id,
          tc.transaction_id,
          tc.category_id,
          tc.amount - COALESCE(s.owed_sum, 0) AS net_amount,
          tc.amount AS gross_amount
        FROM transaction_components tc
        LEFT JOIN (
          SELECT component_id, SUM(amount) AS owed_sum
          FROM splits
          WHERE type = 'owed_to_me'
          GROUP BY component_id
        ) s ON s.component_id = tc.id
        """
    )


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS component_net_amounts")

    op.drop_index('ix_casino_bets_settled_transaction_id', table_name='casino_bets')
    op.drop_index('ix_casino_bets_session_id', table_name='casino_bets')
    op.drop_table('casino_bets')
    op.drop_index('ix_casino_sessions_user_month', table_name='casino_sessions')
    op.drop_index('ix_casino_sessions_user_id', table_name='casino_sessions')
    op.drop_table('casino_sessions')
    op.drop_table('currency_rates')
    op.drop_index('ix_receipts_ai_task_id', table_name='receipts')
    op.drop_table('receipts')
    op.drop_table('budget_categories')
    op.drop_index('ix_budgets_user_id', table_name='budgets')
    op.drop_index('ix_budgets_user_active', table_name='budgets')
    op.drop_table('budgets')

    # Drop the circular FK before dropping ai_tasks.
    op.drop_constraint('fk_transactions_ai_task_id', 'transactions', type_='foreignkey')

    op.drop_index('ix_ai_tasks_user_id', table_name='ai_tasks')
    op.drop_index('ix_ai_tasks_status', table_name='ai_tasks')
    op.drop_index('ix_ai_tasks_queued', table_name='ai_tasks')
    op.drop_table('ai_tasks')

    op.drop_index('ix_splits_transaction_id', table_name='splits')
    op.drop_index('ix_splits_component_id', table_name='splits')
    op.drop_table('splits')
    op.drop_table('transaction_tags')
    op.drop_index('ix_transaction_components_transaction_id', table_name='transaction_components')
    op.drop_index('ix_transaction_components_category_id', table_name='transaction_components')
    op.drop_table('transaction_components')
    op.drop_index('ix_transactions_user_id', table_name='transactions')
    op.drop_index('ix_transactions_user_date', table_name='transactions')
    op.drop_index('ix_transactions_status', table_name='transactions')
    op.drop_index('ix_transactions_source_account_id', table_name='transactions')
    op.drop_index('ix_transactions_destination_account_id', table_name='transactions')
    op.drop_index('ix_transactions_date', table_name='transactions')
    op.drop_index('ix_transactions_ai_task_id', table_name='transactions')
    op.drop_table('transactions')
    op.drop_index('ix_tags_user_id', table_name='tags')
    op.drop_table('tags')
    op.drop_index('ix_categories_user_id', table_name='categories')
    op.drop_index('ix_categories_path', table_name='categories')
    op.drop_index('ix_categories_parent_id', table_name='categories')
    op.drop_table('categories')
    op.drop_index('ix_accounts_user_type', table_name='accounts')
    op.drop_index('ix_accounts_user_id', table_name='accounts')
    op.drop_table('accounts')
    op.drop_index(op.f('ix_users_email'), table_name='users')
    op.drop_table('users')

    # Postgres enum types are not dropped with their tables — clean them up.
    for enum_name in (
        'account_type',
        'transaction_type',
        'transaction_status',
        'ai_source',
        'ai_task_type',
        'ai_task_status',
        'receipt_file_type',
        'spending_limit_period',
        'budget_period_type',
        'split_type',
        'casino_game',
        'casino_outcome',
    ):
        op.execute(f'DROP TYPE IF EXISTS {enum_name}')
