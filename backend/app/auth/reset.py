"""Reset data (Phase 20.2): clear one user's data and keep the account, so they can start over.

Deleted: transactions (with their components, tags links and splits), transaction evidence, transfer suggestions,
remembered duplicate pairs, AI tasks (with their receipts), Review items, statement imports, mail import jobs,
Inbox messages, remembered statement columns, holdings and holding imports, budgets, casino sessions, fixed deposits and the deposit accounts
made for them.
Also deleted: what was learned about senders (trusted senders).
Kept: the user, sessions and credentials, accounts (opening balances are kept as entered; balances are computed),
categories, tags (there is no table of taught merchant rules: what a merchant maps to is learned from the
transactions, which go), the mail address, mail keys and settings, saved PDF passwords and PAN, the Splits system account.

Other users: every table below has a ``user_id`` and is filtered by it, or hangs off a row that has one through a
cascading foreign key (transaction_components, transaction_tags, splits, receipts, budget_categories,
casino_bets). Nothing here references another user's row. A split is just a person's name on the user's own
transaction, so there is no split shared between users to protect. Global tables (currency_rates, security_prices,
job_runs) are never touched.

Order of work: the user's duplicate lock first (the worker and every API write take it before they write), then
every delete in ONE transaction, then, after the commit, the files. A worker that holds one of the user's tasks
re-checks its row under the same lock (duplicates.lock_task) and writes nothing when the row is gone.
"""

import asyncio
import logging
import uuid
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.service import _remove_paths
from app.ai import duplicates as dup
from app.config import settings
from app.models import (
    Account,
    AITask,
    Budget,
    CasinoSession,
    DuplicatePair,
    FixedDeposit,
    Holding,
    HoldingImport,
    HoldingTrade,
    InboxMessage,
    MailImport,
    Receipt,
    StatementImport,
    StatementLayout,
    Transaction,
    TransactionEvidence,
    TransferSuggestion,
    TrustedSender,
    User,
)

logger = logging.getLogger(__name__)

# Everything a reset deletes, in the order it is deleted. Each model has a ``user_id`` column; children that have
# none (components, splits, receipts, ...) go with their parent by ON DELETE CASCADE. Add a new per-user data table
# HERE (Phase 19.2: the fixed-deposit details table, and the deposit accounts made from FD advices).
RESET_MODELS: tuple[type, ...] = (
    FixedDeposit,
    TransactionEvidence,
    TransferSuggestion,
    DuplicatePair,
    FixedDeposit,
    CasinoSession,
    Transaction,
    InboxMessage,
    AITask,
    StatementImport,
    StatementLayout,
    MailImport,
    Holding,
    HoldingImport,
    HoldingTrade,
    Budget,
    TrustedSender,
)


def _with_open_copy(path: Path) -> list[Path]:
    """A stored PDF and the unprotected copy made when it was opened."""
    return [path, path.with_name(path.stem + "-open.pdf")]


async def _files_of(session: AsyncSession, user_id: uuid.UUID) -> list[Path]:
    """Everything on disk that belongs to rows about to be deleted, listed BEFORE the delete."""
    data = Path(settings.data_dir)
    paths: list[Path] = []
    task_ids = (await session.execute(select(AITask.id).where(AITask.user_id == user_id))).scalars().all()
    paths += [data / "receipts" / str(t) for t in task_ids]  # forwarded mail attachments live in one folder per task
    stored = []
    stored += (
        await session.execute(
            select(Receipt.file_path).join(AITask, AITask.id == Receipt.ai_task_id).where(AITask.user_id == user_id)
        )
    ).scalars().all()
    stored += (
        await session.execute(select(StatementImport.file_path).where(StatementImport.user_id == user_id))
    ).scalars().all()
    stored += (await session.execute(select(HoldingImport.file_path).where(HoldingImport.user_id == user_id))).scalars().all()
    for value in stored:
        if value:
            paths += _with_open_copy(Path(value))
    for import_id in (await session.execute(select(MailImport.id).where(MailImport.user_id == user_id))).scalars().all():
        paths.append(data / "mail-imports" / str(user_id) / str(import_id))
    return paths


async def reset_data(session: AsyncSession, user: User) -> dict[str, int]:
    """Delete the user's data (see the module docstring). Commits, then removes the files (best effort).
    Returns how many rows each model lost, by table name."""
    user_id = user.id
    await dup.lock_user(session, user_id)  # first: before any row lock, like every other writer
    # Statement paths lock an import row first and then its page tasks and transactions; reset deletes tasks and
    # transactions before the imports. Locking the imports up front (waiting for any such path to finish) puts reset
    # in the same order, so the two can never wait for each other.
    await session.execute(
        select(StatementImport.id).where(StatementImport.user_id == user_id).order_by(StatementImport.id).with_for_update()
    )
    files = await _files_of(session, user_id)
    # A deposit account exists only for its fixed deposit: it goes with it. A deposit account the user made by hand
    # (no fixed_deposits row) is an account like any other and is kept.
    deposit_accounts = list(
        (
            await session.execute(
                select(FixedDeposit.account_id).where(FixedDeposit.user_id == user_id, FixedDeposit.account_id.is_not(None))
            )
        ).scalars().all()
    )
    counts: dict[str, int] = {}
    for model in RESET_MODELS:
        result = await session.execute(delete(model).where(model.user_id == user_id))
        counts[model.__tablename__] = result.rowcount or 0
    if deposit_accounts:  # after the transactions that pointed at them
        result = await session.execute(
            delete(Account).where(Account.user_id == user_id, Account.type == "deposit", Account.id.in_(deposit_accounts))
        )
        counts["deposit_accounts"] = result.rowcount or 0
    await session.commit()
    try:
        await asyncio.to_thread(_remove_paths, files)
    except Exception as exc:  # noqa: BLE001 — the data is already gone; leftover files are harmless
        logger.warning("reset: could not remove some files (%s)", exc.__class__.__name__)
    logger.info("reset: user %s cleared %d rows", user_id, sum(counts.values()))
    return counts

