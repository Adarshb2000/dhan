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

from app.models import (
    Account,
    Category,
    Tag,
    Transaction,
    TransactionComponent,
    TransactionTag,
)
from app.transactions.filters import TransactionFilters, apply_filters, apply_sort
from app.transactions.schemas import ComponentCreate, TransactionCreate, TransactionUpdate

ZERO = Decimal("0.00")


class TransactionError(Exception):
    """Raised for transaction failures; router maps to HTTP responses."""


class TransactionNotFound(TransactionError):
    """Transaction does not exist or belongs to another user (mapped to 404)."""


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
    session: AsyncSession, user_id: uuid.UUID, components: list[ComponentCreate] | None
) -> None:
    """Components must reference the caller's own leaf categories."""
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


async def _validate_accounts(
    session: AsyncSession,
    user_id: uuid.UUID,
    source_account_id: uuid.UUID | None,
    destination_account_id: uuid.UUID | None,
) -> None:
    """Leg accounts must belong to the caller and be active."""
    account_ids = [aid for aid in (source_account_id, destination_account_id) if aid is not None]
    if not account_ids:
        return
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
    session: AsyncSession, user_id: uuid.UUID, data: TransactionCreate
) -> Transaction:
    """Create a transaction + its components + tag links in one DB transaction."""
    _validate_legs(data.type, data.source_account_id, data.destination_account_id, data.components)
    if data.type != "transfer":
        _check_component_sum(data.total_amount, data.components)
    await _validate_categories(session, user_id, data.components)
    await _validate_accounts(session, user_id, data.source_account_id, data.destination_account_id)
    await _validate_tags(session, user_id, data.tag_ids)

    tx = Transaction(
        user_id=user_id,
        date=data.date,
        description=data.description,
        total_amount=data.total_amount,
        currency=data.currency,
        type=data.type,
        source_account_id=data.source_account_id,
        destination_account_id=data.destination_account_id,
        notes=data.notes,
        status="confirmed",
        ai_source="manual",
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
    await session.commit()
    await session.refresh(tx)
    return tx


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
    session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID, data: TransactionUpdate
) -> Transaction:
    """Update a transaction. Components/tags are replaced only when supplied
    (a supplied empty list clears them); the merged final state is validated
    with the same rules as create."""
    tx = await get_owned(session, user_id, tx_id)
    updates = data.model_dump(exclude_unset=True)
    if not updates:
        return tx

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
    legs_changed = any(k in updates for k in ("type", "source_account_id", "destination_account_id"))
    if legs_changed or components_supplied:
        _validate_legs(
            effective_type,
            updates.get("source_account_id", tx.source_account_id),
            updates.get("destination_account_id", tx.destination_account_id),
            new_components,
        )
    if (components_supplied or "total_amount" in updates) and effective_type != "transfer":
        _check_component_sum(updates.get("total_amount", tx.total_amount), new_components)
    if components_supplied:
        await _validate_categories(session, user_id, new_components)
    if legs_changed:
        await _validate_accounts(
            session,
            user_id,
            updates.get("source_account_id", tx.source_account_id),
            updates.get("destination_account_id", tx.destination_account_id),
        )
    if "tag_ids" in updates:
        await _validate_tags(session, user_id, updates["tag_ids"])

    for field, value in updates.items():
        if field in ("components", "tag_ids"):
            continue
        setattr(tx, field, value)

    if components_supplied:
        for row in await _components_for(session, tx.id):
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

    await session.commit()
    await session.refresh(tx)
    return tx


async def delete_transaction(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> None:
    """Hard delete — components, tag links and splits cascade."""
    tx = await get_owned(session, user_id, tx_id)
    await session.delete(tx)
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


async def primary_category_names(
    session: AsyncSession, tx_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """The primary (largest) component's category name per transaction — the
    flat category_name shown on list rows. DISTINCT ON avoids an extra query
    per transaction."""
    if not tx_ids:
        return {}
    component = aliased(TransactionComponent)
    category = aliased(Category)
    stmt = (
        select(component.transaction_id, category.name)
        .join(category, category.id == component.category_id)
        .where(component.transaction_id.in_(tx_ids))
        .distinct(component.transaction_id)
        .order_by(component.transaction_id, component.amount.desc())
    )
    result = await session.execute(stmt)
    return {tx_id: name for tx_id, name in result}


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
        select(component, category.name, category.path)
        .outerjoin(category, category.id == component.category_id)
        .where(component.transaction_id == tx_id)
        .order_by(component.amount.desc(), component.id)
    )
    result = await session.execute(stmt)
    return [
        {"component": comp, "category_name": name, "category_path": path}
        for comp, name, path in result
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
