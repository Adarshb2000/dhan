"""Transaction business logic — CRUD, validation, filtering. No FastAPI types.

Split fields are Phase 4 — absent here on purpose. No balance is ever
written or returned from this module (Invariant 1); the accounts module
computes balances from these rows on read.
"""

import uuid
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.accounts import cash
from app.models import (
    Account,
    Category,
    Split,
    Tag,
    Transaction,
    TransactionComponent,
    TransactionTag,
    component_net_amounts,
)
from app.categories.kinds import category_kind, required_kind
from app.currency.service import RateUnavailable, get_rate
from app.transactions.filters import TransactionFilters, apply_filters, apply_sort
from app.transactions.schemas import ComponentCreate, TransactionCreate, TransactionUpdate
from app.trusted import service as trusted

ZERO = Decimal("0.00")


class TransactionError(Exception):
    """Raised for transaction failures; router maps to HTTP responses."""


class TransactionNotFound(TransactionError):
    """Transaction does not exist or belongs to another user (mapped to 404)."""


class TransactionConflict(TransactionError):
    """The change would corrupt split bookkeeping (mapped to 409)."""


class TransactionValidationError(TransactionError):
    """R3/R4 currency violations and unresolvable exchange rates (mapped to 422).

    Kept distinct from TransactionError so the router can answer 422 for
    these while every other rule keeps answering 400.
    """


def _validate_legs(
    tx_type: str,
    source_account_id: uuid.UUID | None,
    destination_account_id: uuid.UUID | None,
    components: list[ComponentCreate] | None,
) -> None:
    """Account-leg semantics: expense → source; income → destination;
    transfer → both, differing, and component-free."""
    if tx_type == "expense":
        if source_account_id is None:
            raise TransactionError("An expense requires a source account")
        if destination_account_id is not None:
            raise TransactionError("An expense cannot have a destination account")
    elif tx_type == "income":
        if destination_account_id is None:
            raise TransactionError("An income requires a destination account")
        if source_account_id is not None:
            raise TransactionError("An income cannot have a source account")
    else:  # transfer
        if source_account_id is None or destination_account_id is None:
            raise TransactionError("A transfer requires both a source and a destination account")
        if source_account_id == destination_account_id:
            raise TransactionError("Transfer accounts must differ")
        if components:
            raise TransactionError("Transfers cannot have components")
        return

    if not components:
        raise TransactionError(f"A {tx_type} requires at least one component")


def _check_component_sum(total_amount: Decimal, components: list[ComponentCreate] | None) -> None:
    """Components must sum to the total exactly (2dp — no rounding)."""
    actual = sum((c.amount for c in (components or [])), ZERO)
    if actual != total_amount:
        raise TransactionError(f"Components sum to {actual}, expected {total_amount}")


async def _validate_categories(
    session: AsyncSession,
    user_id: uuid.UUID,
    components: list[ComponentCreate] | None,
    tx_type: str,
) -> None:
    """Components must reference the caller's own leaf categories, of the kind the
    transaction type needs (expense -> expense tree, income -> income tree)."""
    if not components:
        return
    category_ids = {c.category_id for c in components}
    result = await session.execute(
        select(Category).where(Category.id.in_(category_ids), Category.user_id == user_id)
    )
    found = {c.id: c for c in result.scalars().all()}
    for c in components:
        category = found.get(c.category_id)
        if category is None:
            raise TransactionError("Category not found or belongs to another user")
        if not category.is_leaf:
            raise TransactionError(f"Category '{category.name}' is not a leaf category")
        wanted = required_kind(tx_type)
        if wanted is not None and category_kind(category.path) != wanted:
            raise TransactionValidationError(
                f"Category '{category.name}' is an {category_kind(category.path)} category and "
                f"cannot be used on an {tx_type} transaction"
            )


async def _validate_accounts(
    session: AsyncSession,
    user_id: uuid.UUID,
    source_account_id: uuid.UUID | None,
    destination_account_id: uuid.UUID | None,
    *,
    no_splits_for: frozenset[uuid.UUID] = frozenset(),
) -> dict[uuid.UUID, Account]:
    """Leg accounts must belong to the caller and be active.

    ``no_splits_for`` names the legs a user is choosing (all of them on create,
    only changed ones on update): the system Splits account is never a
    user-chosen leg (422). Only ``splits.service.settle`` books against it.

    Returns the found accounts keyed by id so callers can enforce R4
    (currency follows the leg account) without a second query.
    """
    account_ids = [aid for aid in (source_account_id, destination_account_id) if aid is not None]
    if not account_ids:
        return {}
    result = await session.execute(
        select(Account).where(Account.id.in_(account_ids), Account.user_id == user_id)
    )
    found = {a.id: a for a in result.scalars().all()}
    for account_id in account_ids:
        account = found.get(account_id)
        if account is None:
            raise TransactionError("Account not found or belongs to another user")
        if not account.is_active:
            raise TransactionError("Account is not active")
        if account.type == "splits" and account_id in no_splits_for:
            raise TransactionValidationError(
                "The Splits account cannot be used as a transaction account; "
                "it is managed through splits and settlements"
            )
    return found


def _check_leg_currency(
    tx_type: str,
    currency: str,
    accounts: dict[uuid.UUID, Account],
    source_account_id: uuid.UUID | None,
    destination_account_id: uuid.UUID | None,
) -> None:
    """R3/R4 — a transaction's currency follows its account.

    expense → source account's currency; income → destination's; transfer →
    both. A transfer between different-currency accounts is a 422 (R3): the
    schema has no per-leg amount and exchange_rate means "to the user's
    default currency", not "between the legs", so the balance query would
    silently mix currencies. Message names both currencies (§15).
    """
    if tx_type == "expense":
        account = accounts.get(source_account_id)
        if account is not None and account.currency != currency:
            raise TransactionValidationError(
                f"Expense currency {currency} does not match source account "
                f"currency {account.currency} — the currency follows the account (R4)"
            )
    elif tx_type == "income":
        account = accounts.get(destination_account_id)
        if account is not None and account.currency != currency:
            raise TransactionValidationError(
                f"Income currency {currency} does not match destination account "
                f"currency {account.currency} — the currency follows the account (R4)"
            )
    else:  # transfer
        source = accounts.get(source_account_id)
        destination = accounts.get(destination_account_id)
        if source is None or destination is None:
            return  # leg presence is enforced by _validate_legs
        if source.currency != destination.currency:
            raise TransactionValidationError(
                f"Cross-currency transfer between {source.currency} and {destination.currency} "
                "is not supported — record the two legs as separate transactions (R3)"
            )
        if currency != source.currency:
            raise TransactionValidationError(
                f"Transfer currency {currency} does not match account currency "
                f"{source.currency} — the currency follows the account (R4)"
            )


async def _resolve_exchange_rate(
    session: AsyncSession,
    currency: str,
    default_currency: str,
    supplied: Decimal | None,
) -> Decimal:
    """§16 — exchange_rate resolved once, at write time.

    An explicit value is used verbatim. Otherwise the default currency is
    1.0 and any other currency resolves through the rate table; a missing
    rate is a 422 asking for an explicit exchange_rate — never a silent
    1.0 (booking 1.0 for a non-default currency corrupts balances).
    """
    if supplied is not None:
        return supplied
    if currency == default_currency:
        return Decimal("1.0")
    try:
        return await get_rate(session, currency, default_currency)
    except RateUnavailable as exc:
        raise TransactionValidationError(
            f"No rate available for {currency} → {default_currency}; supply an explicit exchange_rate"
        ) from exc


async def _validate_tags(
    session: AsyncSession, user_id: uuid.UUID, tag_ids: list[uuid.UUID] | None
) -> None:
    """Every tag must belong to the caller."""
    if not tag_ids:
        return
    result = await session.execute(
        select(Tag.id).where(Tag.id.in_(tag_ids), Tag.user_id == user_id)
    )
    found = {row[0] for row in result}
    missing = [tag_id for tag_id in tag_ids if tag_id not in found]
    if missing:
        raise TransactionError("Tag does not belong to you")


def _refuse_system_line(tx: Transaction) -> None:
    if cash.is_rollup(tx):
        raise TransactionConflict(f"This line is {cash.SYSTEM_NOTE} and cannot be changed")


async def get_owned(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> Transaction:
    """Fetch a transaction owned by user_id; other users' rows raise 404."""
    result = await session.execute(
        select(Transaction).where(Transaction.id == tx_id, Transaction.user_id == user_id)
    )
    tx = result.scalar_one_or_none()
    if tx is None:
        raise TransactionNotFound("Transaction not found")
    return tx


async def create_transaction(
    session: AsyncSession,
    user_id: uuid.UUID,
    data: TransactionCreate,
    default_currency: str,
    *,
    status: str = "confirmed",
    ai_source: str = "manual",
    ai_confidence: Decimal | float | None = None,
    ai_task_id: uuid.UUID | None = None,
    time_precision: str = "day",
    time_source: str | None = None,
    category_source: str | None = None,
    commit: bool = True,
) -> Transaction:
    """Create a transaction + its components + tag links in one DB transaction.

    The keyword-only provenance parameters are for in-process callers (the AI
    worker); they are deliberately NOT part of TransactionCreate, so the public
    API cannot set them. ``commit=False`` flushes only, letting the caller
    commit the transaction atomically with its own bookkeeping.
    """
    _validate_legs(data.type, data.source_account_id, data.destination_account_id, data.components)
    if data.type != "transfer":
        _check_component_sum(data.total_amount, data.components)
    await _validate_categories(session, user_id, data.components, data.type)
    accounts = await _validate_accounts(
        session,
        user_id,
        data.source_account_id,
        data.destination_account_id,
        no_splits_for=frozenset(
            a for a in (data.source_account_id, data.destination_account_id) if a is not None
        ),
    )
    _check_leg_currency(
        data.type, data.currency, accounts, data.source_account_id, data.destination_account_id
    )
    await _validate_tags(session, user_id, data.tag_ids)
    exchange_rate = await _resolve_exchange_rate(
        session, data.currency, default_currency, data.exchange_rate
    )

    tx = Transaction(
        user_id=user_id,
        date=data.date,
        description=data.description,
        total_amount=data.total_amount,
        currency=data.currency,
        exchange_rate=exchange_rate,
        type=data.type,
        source_account_id=data.source_account_id,
        destination_account_id=data.destination_account_id,
        notes=data.notes,
        status=status,
        ai_source=ai_source,
        ai_confidence=ai_confidence,
        ai_task_id=ai_task_id,
        time_precision=time_precision,
        time_source=time_source or ("manual" if ai_source == "manual" else None),
        category_source=category_source or ("manual" if ai_source == "manual" and data.components else None),
    )
    session.add(tx)
    await session.flush()  # get tx.id for the children
    for component in data.components:
        session.add(
            TransactionComponent(
                transaction_id=tx.id,
                category_id=component.category_id,
                amount=component.amount,
                description=component.description,
            )
        )
    for tag_id in data.tag_ids:
        session.add(TransactionTag(transaction_id=tx.id, tag_id=tag_id))
    await session.flush()
    await cash.recompute_for_legs(session, user_id, tx.source_account_id, tx.destination_account_id)
    if commit:
        await session.commit()
    else:
        await session.flush()
    await session.refresh(tx)
    return tx


async def _split_count(session: AsyncSession, tx_id: uuid.UUID) -> int:
    return (
        await session.execute(
            select(func.count()).select_from(Split).where(Split.transaction_id == tx_id)
        )
    ).scalar_one()


async def _settled_split_count(session: AsyncSession, tx_id: uuid.UUID) -> int:
    return (
        await session.execute(
            select(func.count())
            .select_from(Split)
            .where(Split.transaction_id == tx_id, Split.is_settled.is_(True))
        )
    ).scalar_one()


async def _guard_split_locks(session: AsyncSession, tx: Transaction, updates: dict) -> None:
    """Splits pin a transaction's shape; compare EFFECTIVE values so resending
    an unchanged value is not a change.

    - any split: components and type are frozen (replacing components orphans
      splits.component_id and flips net back to gross; Invariant 2).
    - any SETTLED split: the transaction is ledger-locked — its amounts and
      legs back a settlement transfer, so total/currency/rate/type/legs/
      components cannot move. Descriptive fields (description, date, notes,
      tags) stay editable.
    """
    if await _split_count(session, tx.id) == 0:
        return

    def changed(field: str) -> bool:
        return field in updates and updates[field] != getattr(tx, field)

    components_changed = False
    if "components" in updates:
        existing = sorted(
            (str(r.category_id), r.amount, r.description or "")
            for r in await _components_for(session, tx.id)
        )
        incoming = sorted(
            (str(c["category_id"]), c["amount"], c.get("description") or "")
            for c in (updates["components"] or [])
        )
        components_changed = existing != incoming
        if not components_changed:
            # Equal: drop it so the replace block never deletes/re-inserts the
            # rows (which would orphan splits.component_id and revert net to gross).
            del updates["components"]
    if components_changed or changed("type"):
        raise TransactionConflict(
            "Transaction has splits — remove its splits before changing its line items or type"
        )

    if await _settled_split_count(session, tx.id) and (
        any(
            changed(f)
            for f in (
                "total_amount",
                "currency",
                "exchange_rate",
                "source_account_id",
                "destination_account_id",
            )
        )
    ):
        raise TransactionConflict("Transaction has a settled split; its amounts are locked")


async def _components_for(session: AsyncSession, tx_id: uuid.UUID) -> list[TransactionComponent]:
    result = await session.execute(
        select(TransactionComponent)
        .where(TransactionComponent.transaction_id == tx_id)
        .order_by(TransactionComponent.amount.desc())
    )
    return list(result.scalars().all())


async def _tag_links_for(session: AsyncSession, tx_id: uuid.UUID) -> list[TransactionTag]:
    result = await session.execute(
        select(TransactionTag).where(TransactionTag.transaction_id == tx_id)
    )
    return list(result.scalars().all())


async def update_transaction(
    session: AsyncSession,
    user_id: uuid.UUID,
    tx_id: uuid.UUID,
    data: TransactionUpdate,
    default_currency: str,
    *,
    commit: bool = True,
) -> Transaction:
    """Update a transaction. Components/tags are replaced only when supplied
    (a supplied empty list clears them); the merged final state is validated
    with the same rules as create. ``commit=False`` only flushes, so a caller
    (the Phase 7 review edit) can commit it atomically with its own change."""
    tx = await get_owned(session, user_id, tx_id)
    _refuse_system_line(tx)
    legs_before = (tx.source_account_id, tx.destination_account_id)
    updates = data.model_dump(exclude_unset=True)
    # An explicit null exchange_rate means "not supplied" (the column is NOT NULL).
    if updates.get("exchange_rate", 0) is None:
        del updates["exchange_rate"]
    if not updates:
        return tx

    # May drop an unchanged "components" from updates (see the guard), so it
    # must run before components_supplied is computed.
    await _guard_split_locks(session, tx, updates)
    components_supplied = "components" in updates
    if components_supplied:
        # model_dump() flattens nested models to dicts — rebuild them.
        new_components = [ComponentCreate(**c) for c in (updates["components"] or [])]
    else:
        rows = await _components_for(session, tx.id)
        new_components = [
            ComponentCreate(category_id=r.category_id, amount=r.amount, description=r.description)
            for r in rows
        ]

    effective_type = updates.get("type", tx.type)
    effective_currency = updates.get("currency", tx.currency)
    legs_changed = any(k in updates for k in ("type", "source_account_id", "destination_account_id"))
    currency_changed = "currency" in updates and updates["currency"] != tx.currency
    if legs_changed or components_supplied:
        _validate_legs(
            effective_type,
            updates.get("source_account_id", tx.source_account_id),
            updates.get("destination_account_id", tx.destination_account_id),
            new_components,
        )
    if (components_supplied or "total_amount" in updates) and effective_type != "transfer":
        _check_component_sum(updates.get("total_amount", tx.total_amount), new_components)
    if components_supplied or effective_type != tx.type:
        await _validate_categories(session, user_id, new_components, effective_type)
    if legs_changed or currency_changed:
        # R4 applies to the merged final state, not just the supplied fields.
        accounts = await _validate_accounts(
            session,
            user_id,
            updates.get("source_account_id", tx.source_account_id),
            updates.get("destination_account_id", tx.destination_account_id),
            # A changed leg, or (when the type changes) any leg: re-typing a
            # settlement transfer must not smuggle its Splits leg into a new shape.
            no_splits_for=frozenset(
                effective
                for field in ("source_account_id", "destination_account_id")
                if (effective := updates.get(field, getattr(tx, field))) is not None
                and (effective != getattr(tx, field) or ("type" in updates and updates["type"] != tx.type))
            ),
        )
        _check_leg_currency(
            effective_type,
            effective_currency,
            accounts,
            updates.get("source_account_id", tx.source_account_id),
            updates.get("destination_account_id", tx.destination_account_id),
        )
    if "tag_ids" in updates:
        await _validate_tags(session, user_id, updates["tag_ids"])

    # §16 — exchange_rate: explicit wins verbatim; a currency change
    # re-resolves once; otherwise the historical rate is FROZEN — an update
    # that does not change currency must never re-resolve it.
    if "exchange_rate" in updates:
        exchange_rate = updates["exchange_rate"]
    elif currency_changed:
        exchange_rate = await _resolve_exchange_rate(
            session, effective_currency, default_currency, None
        )
    else:
        exchange_rate = tx.exchange_rate

    if "date" in updates and updates["date"] != tx.date:
        tx.time_precision, tx.time_source = "day", "manual"  # the user chose this date: its time is no longer the bank's
    for field, value in updates.items():
        if field in ("components", "tag_ids"):
            continue
        setattr(tx, field, value)
    tx.exchange_rate = exchange_rate
    await trusted.revoke_for_tx(session, tx)  # a change to a transaction a trusted sender added ends that trust
    tx.updated_at = func.now()  # components / tags live in other tables: bump explicitly so "edited" is detectable

    if components_supplied:
        old_rows = await _components_for(session, tx.id)
        if effective_type == "transfer":
            tx.category_source = None  # a transfer has no category
        elif sorted(str(r.category_id) for r in old_rows) != sorted(str(c.category_id) for c in new_components):
            tx.category_source = "manual"  # the user chose these categories (a new amount alone keeps who chose them)
        for row in old_rows:
            await session.delete(row)
        for component in new_components:
            session.add(
                TransactionComponent(
                    transaction_id=tx.id,
                    category_id=component.category_id,
                    amount=component.amount,
                    description=component.description,
                )
            )
    if "tag_ids" in updates:
        for row in await _tag_links_for(session, tx.id):
            await session.delete(row)
        for tag_id in updates["tag_ids"] or []:
            session.add(TransactionTag(transaction_id=tx.id, tag_id=tag_id))

    await session.flush()
    await cash.recompute_for_legs(session, user_id, *legs_before, tx.source_account_id, tx.destination_account_id)
    if commit:
        await session.commit()
    else:
        await session.flush()
    await session.refresh(tx)
    return tx


async def delete_transaction(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> None:
    """Hard delete — components, tag links and splits cascade."""
    from app.ai import duplicates as dup, purchase  # noqa: PLC0415 - they import models this service is used beside

    await dup.lock_user(session, user_id)  # it lets go of other documents: the same lock order as every Review action
    tx = await get_owned(session, user_id, tx_id)
    _refuse_system_line(tx)
    legs = (tx.source_account_id, tx.destination_account_id)
    # A settled split's settlement transfer would outlive the cascade and
    # leave the Splits balance permanently off — refuse (R2).
    if await _settled_split_count(session, tx.id):
        raise TransactionConflict("Transaction has settled splits and cannot be deleted")
    reward_id = (tx.pair_snapshot or {}).get("reward_tx_id")  # a card payment's small reward income goes with its transfer
    await trusted.revoke_for_tx(session, tx)
    if tx.status == "pending_review":
        await trusted.record_dirty(session, tx)  # a model read thrown away unseen counts as a rejection
    await purchase.let_go(session, tx)  # the other mails and receipts of this purchase are not lost with it (22.27)
    await session.delete(tx)
    if reward_id:
        reward = await session.get(Transaction, uuid.UUID(reward_id))
        if reward is not None and reward.user_id == user_id:
            await session.delete(reward)
    await session.flush()
    await cash.recompute_for_legs(session, user_id, *legs)
    await session.commit()


async def add_tags_to_transaction(
    session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID, tag_ids: list[uuid.UUID]
) -> Transaction:
    """Attach tags to a transaction, merging into the existing set.

    Idempotent: ids already linked are skipped (NEXT_TASK.md §D17). Tags
    and the transaction must belong to the caller — a foreign tag or a
    foreign transaction both surface as 404.
    """
    tx = await get_owned(session, user_id, tx_id)
    await trusted.revoke_for_tx(session, tx)
    if tag_ids:
        tag_stmt = select(Tag.id).where(Tag.user_id == user_id, Tag.id.in_(tag_ids))
        owned = set((await session.execute(tag_stmt)).scalars().all())
        if len(owned) != len(set(tag_ids)):
            raise TransactionNotFound("Tag not found")
        link_stmt = select(TransactionTag.tag_id).where(
            TransactionTag.transaction_id == tx_id
        )
        existing = set((await session.execute(link_stmt)).scalars().all())
        for tag_id in set(tag_ids) - existing:
            session.add(TransactionTag(transaction_id=tx_id, tag_id=tag_id))
    await session.commit()
    return tx


async def remove_tag_from_transaction(
    session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID, tag_id: uuid.UUID
) -> None:
    """Detach a tag; 404 when the link (or the transaction) doesn't exist."""
    tx = await get_owned(session, user_id, tx_id)
    await trusted.revoke_for_tx(session, tx)
    link_stmt = select(TransactionTag).where(
        TransactionTag.transaction_id == tx_id, TransactionTag.tag_id == tag_id
    )
    link = (await session.execute(link_stmt)).scalar_one_or_none()
    if link is None:
        raise TransactionNotFound("Tag link not found")
    await session.delete(link)
    await session.commit()


async def list_transactions(
    session: AsyncSession, user_id: uuid.UUID, filters: TransactionFilters
) -> tuple[list[Transaction], int]:
    """Paginated list with filters; returns (items, total)."""
    stmt = select(Transaction).where(Transaction.user_id == user_id)

    category_path = None
    if filters.category_id is not None:
        result = await session.execute(
            select(Category).where(
                Category.id == filters.category_id, Category.user_id == user_id
            )
        )
        category = result.scalar_one_or_none()
        if category is None:
            return [], 0
        category_path = category.path

    stmt = apply_filters(stmt, filters, category_path=category_path)
    total = (
        await session.execute(select(func.count()).select_from(stmt.subquery()))
    ).scalar_one()

    stmt = (
        apply_sort(stmt, filters)
        .offset((filters.page - 1) * filters.per_page)
        .limit(filters.per_page)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all()), total


async def primary_categories(
    session: AsyncSession, tx_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[str, str | None]]:
    """The primary (largest) component's (category name, icon) per transaction — the
    flat category_name shown on list rows. DISTINCT ON avoids an extra query
    per transaction."""
    if not tx_ids:
        return {}
    component = aliased(TransactionComponent)
    category = aliased(Category)
    stmt = (
        select(component.transaction_id, category.name, category.icon)
        .join(category, category.id == component.category_id)
        .where(component.transaction_id.in_(tx_ids))
        .distinct(component.transaction_id)
        .order_by(component.transaction_id, component.amount.desc())
    )
    result = await session.execute(stmt)
    return {tx_id: (name, icon) for tx_id, name, icon in result}


async def primary_category_names(
    session: AsyncSession, tx_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    return {tx_id: name for tx_id, (name, _) in (await primary_categories(session, tx_ids)).items()}


async def account_names(
    session: AsyncSession, account_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    if not account_ids:
        return {}
    result = await session.execute(
        select(Account.id, Account.name).where(Account.id.in_(set(account_ids)))
    )
    return {account_id: name for account_id, name in result}


async def components_with_categories(session: AsyncSession, tx_id: uuid.UUID) -> list[dict]:
    """Detail-view components (amount desc) joined with category name/path."""
    component = aliased(TransactionComponent)
    category = aliased(Category)
    stmt = (
        select(component, category.name, category.path, category.icon)
        .outerjoin(category, category.id == component.category_id)
        .where(component.transaction_id == tx_id)
        .order_by(component.amount.desc(), component.id)
    )
    result = await session.execute(stmt)
    return [
        {"component": comp, "category_name": name, "category_path": path, "category_icon": icon}
        for comp, name, path, icon in result
    ]


async def tags_for_transaction(session: AsyncSession, tx_id: uuid.UUID) -> list[Tag]:
    link = aliased(TransactionTag)
    stmt = (
        select(Tag)
        .join(link, link.tag_id == Tag.id)
        .where(link.transaction_id == tx_id)
        .order_by(Tag.name)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def net_amounts_for_transaction(
    session: AsyncSession, tx_id: uuid.UUID
) -> dict[uuid.UUID, Decimal]:
    """Per-component net from the component_net_amounts view (Invariant 2) —
    one query. Net never comes from arithmetic over splits."""
    result = await session.execute(
        select(component_net_amounts.c.component_id, component_net_amounts.c.net_amount)
        .where(component_net_amounts.c.transaction_id == tx_id)
    )
    return {row.component_id: row.net_amount for row in result}


async def splits_for_transaction(session: AsyncSession, tx_id: uuid.UUID) -> list[Split]:
    """The transaction's splits, for the detail response (§14)."""
    result = await session.execute(
        select(Split).where(Split.transaction_id == tx_id).order_by(Split.person_name, Split.id)
    )
    return list(result.scalars().all())
