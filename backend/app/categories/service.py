"""Category business logic (NEXT_TASK.md §B). No FastAPI types."""

import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.categories.kinds import category_kind
from app.categories.schemas import CategoryCreate, CategoryMove, CategoryUpdate
from app.models import BudgetCategory, Category, Transaction, TransactionComponent, component_net_amounts
from app.timeutil import day_start

_ZERO = Decimal("0.00")
_VALID_PERIODS = {"monthly", "weekly", "yearly"}


class CategoryError(Exception):
    """Raised for category failures; router maps to HTTP responses."""


class CategoryNotFound(CategoryError):
    """Category does not exist or belongs to another user (mapped to 404)."""


class CategoryConflict(CategoryError):
    """Operation would violate a tree invariant (mapped to 409)."""


class CategoryValidationError(CategoryError):
    """Bad field values (mapped to 422)."""


def _slugify(name: str) -> str:
    """Materialized-path slug: lowercase, `&` -> "and", `/` -> "-", any other
    non-alphanumeric run -> "-", collapse repeats, strip edge dashes.

    Reproduces the seeder's slugs: "Food & Dining" -> food-and-dining,
    "Rent / Housing" -> rent-housing (NEXT_TASK.md §B4).
    """
    slug = name.lower().replace("&", "and").replace("/", "-")
    return re.sub(r"[^a-z0-9]+", "-", slug).strip("-")


def _unique_slug(slug: str, existing: list[str]) -> str:
    """Sibling slug collision -> append -2, -3, ... (NEXT_TASK.md §B4)."""
    if slug not in existing:
        return slug
    suffix = 2
    while f"{slug}-{suffix}" in existing:
        suffix += 1
    return f"{slug}-{suffix}"


def _validate_limit(limit: Decimal | None, period: str | None) -> None:
    """§B6: spending_limit and spending_limit_period travel together; both
    absent is fine (no limit), a limit must be positive."""
    if (limit is None) != (period is None):
        raise CategoryValidationError(
            "spending_limit and spending_limit_period must be set together"
        )
    if limit is not None:
        if period not in _VALID_PERIODS:
            raise CategoryValidationError(
                f"spending_limit_period must be one of {sorted(_VALID_PERIODS)}"
            )
        if limit <= 0:
            raise CategoryValidationError("spending_limit must be positive")


async def list_categories(session: AsyncSession, user_id: uuid.UUID) -> list[Category]:
    """The caller's category tree flattened, ordered by materialized path.

    Path ordering puts the root ("expenses") first and every node before
    its descendants; tests assert `paths == sorted(paths)`.
    """
    stmt = select(Category).where(Category.user_id == user_id).order_by(Category.path)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def _owned_category(
    session: AsyncSession, user_id: uuid.UUID, category_id: uuid.UUID
) -> Category:
    stmt = select(Category).where(Category.id == category_id, Category.user_id == user_id)
    category = (await session.execute(stmt)).scalar_one_or_none()
    if category is None:
        raise CategoryNotFound("Category not found")
    return category


async def _sibling_paths(
    session: AsyncSession, user_id: uuid.UUID, parent_id: uuid.UUID | None
) -> list[str]:
    """Materialized paths of a category's siblings.

    The `parent_id IS NULL` branch must still be scoped by `user_id` — root
    categories are per-user, and without the filter this would return every
    user's root categories (PROJECT_STATE.md §4: scope by user on every query).
    """
    stmt = select(Category.path).where(
        Category.user_id == user_id,
        Category.parent_id.is_(None) if parent_id is None else Category.parent_id == parent_id,
    )
    return list((await session.execute(stmt)).scalars().all())


def _sibling_slugs(paths: list[str], parent_id: uuid.UUID | None) -> list[str]:
    if parent_id is None:
        return paths
    return [path.rsplit("/", 1)[-1] for path in paths]


async def _has_components(session: AsyncSession, category_id: uuid.UUID) -> bool:
    stmt = (
        select(TransactionComponent.id)
        .where(TransactionComponent.category_id == category_id)
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def _subtree_blocking_path(
    session: AsyncSession, user_id: uuid.UUID, path: str
) -> str | None:
    """First category in the subtree (path prefix match) that has spend."""
    stmt = (
        select(Category.path)
        .join(TransactionComponent, TransactionComponent.category_id == Category.id)
        .where(
            Category.user_id == user_id,
            or_(Category.path == path, Category.path.like(path + "/%")),
        )
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def _sibling_categories(
    session: AsyncSession,
    user_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    exclude_id: uuid.UUID | None = None,
) -> list[Category]:
    """Sibling group of a category, dense sort_order 0..n-1.

    Scoped by `user_id` in every branch — including `parent_id IS NULL`,
    where an unscoped query would match every user's root categories and
    the caller would then rewrite their sort_order (cross-tenant corruption).
    """
    stmt = select(Category).where(
        Category.user_id == user_id,
        Category.parent_id.is_(None) if parent_id is None else Category.parent_id == parent_id,
    )
    if exclude_id is not None:
        stmt = stmt.where(Category.id != exclude_id)
    stmt = stmt.order_by(Category.sort_order, Category.path)
    return list((await session.execute(stmt)).scalars().all())


async def _renormalize_siblings(
    session: AsyncSession, user_id: uuid.UUID, parent_id: uuid.UUID | None
) -> None:
    """Dense sort_order 0..n-1 across a sibling group (NEXT_TASK.md §B7)."""
    siblings = await _sibling_categories(session, user_id, parent_id)
    for index, sibling in enumerate(siblings):
        if sibling.sort_order != index:
            sibling.sort_order = index


async def _place_at_sort_order(
    session: AsyncSession, user_id: uuid.UUID, category: Category, index: int
) -> None:
    """Insert-at-index among siblings, then re-normalize the group to dense
    0..n-1. This is what the frontend drag-and-drop calls (NEXT_TASK.md §B7)."""
    siblings = await _sibling_categories(
        session, user_id, category.parent_id, exclude_id=category.id
    )
    index = max(0, min(index, len(siblings)))
    siblings.insert(index, category)
    for position, sibling in enumerate(siblings):
        if sibling.sort_order != position:
            sibling.sort_order = position


async def create_category(
    session: AsyncSession, user_id: uuid.UUID, data: CategoryCreate
) -> Category:
    parent = None
    if data.parent_id is not None:
        parent = await _owned_category(session, user_id, data.parent_id)
        if await _has_components(session, parent.id):
            raise CategoryConflict(
                f"'{parent.path}' holds spend — it must stay a leaf or aggregation double-counts"
            )
    _validate_limit(data.spending_limit, data.spending_limit_period)

    paths = await _sibling_paths(session, user_id, data.parent_id)
    slug = _unique_slug(_slugify(data.name), _sibling_slugs(paths, data.parent_id))
    category = Category(
        user_id=user_id,
        name=data.name,
        parent_id=data.parent_id,
        path=f"{parent.path}/{slug}" if parent is not None else slug,
        level=parent.level + 1 if parent is not None else 0,
        sort_order=len(paths),
        spending_limit=data.spending_limit,
        spending_limit_period=data.spending_limit_period,
        is_leaf=True,
        is_default=False,
        icon=data.icon,
    )
    if parent is not None:
        parent.is_leaf = False
    session.add(category)
    await session.flush()
    if data.sort_order is not None:
        await _place_at_sort_order(session, user_id, category, data.sort_order)
        await session.flush()
    await session.commit()
    return category


async def update_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    category_id: uuid.UUID,
    data: CategoryUpdate,
) -> Category:
    category = await _owned_category(session, user_id, category_id)
    updates = data.model_dump(exclude_unset=True)

    if "name" in updates:
        category.name = updates["name"]
        # §B7: paths are stable identifiers — renaming never rewrites the
        # materialized path, or every rename would churn the whole subtree.

    if "spending_limit" in updates:
        limit = updates["spending_limit"]
        if limit is None:
            # Clearing the limit (explicit null) also clears its period (§B7).
            category.spending_limit = None
            category.spending_limit_period = None
        else:
            _validate_limit(
                limit, updates.get("spending_limit_period", category.spending_limit_period)
            )
            category.spending_limit = limit
            if "spending_limit_period" in updates:
                category.spending_limit_period = updates["spending_limit_period"]
    elif "spending_limit_period" in updates:
        _validate_limit(category.spending_limit, updates["spending_limit_period"])
        category.spending_limit_period = updates["spending_limit_period"]

    if "icon" in updates:
        category.icon = updates["icon"]

    if "sort_order" in updates:
        await _place_at_sort_order(session, user_id, category, updates["sort_order"])

    await session.flush()
    await session.commit()
    return category


async def move_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    category_id: uuid.UUID,
    data: CategoryMove,
) -> Category:
    category = await _owned_category(session, user_id, category_id)

    new_parent = None
    if data.parent_id is not None:
        new_parent = await _owned_category(session, user_id, data.parent_id)
        if new_parent.path == category.path or new_parent.path.startswith(category.path + "/"):
            raise CategoryConflict("Cannot move a category under itself or its own descendant")
        if await _has_components(session, new_parent.id):
            raise CategoryConflict(
                f"'{new_parent.path}' holds spend — it must stay a leaf or aggregation double-counts"
            )

    old_parent_id = category.parent_id
    old_path = category.path
    if data.parent_id == old_parent_id:
        new_path = old_path  # same parent (a reorder): the path is a stable identifier, never re-slugged
    else:
        new_paths = await _sibling_paths(session, user_id, data.parent_id)
        slug = _unique_slug(_slugify(category.name), _sibling_slugs(new_paths, data.parent_id))
        new_path = f"{new_parent.path}/{slug}" if new_parent is not None else slug
    new_level = new_parent.level + 1 if new_parent is not None else 0
    depth_delta = new_level - category.level

    # K3: crossing between the income and expense trees is only allowed while no
    # transaction references the node or its subtree.
    if category_kind(new_path) != category_kind(old_path):
        blocking = await _subtree_blocking_path(session, user_id, old_path)
        if blocking is None:
            blocking = (
                await session.execute(
                    select(Category.path)
                    .join(BudgetCategory, BudgetCategory.category_id == Category.id)
                    .where(
                        Category.user_id == user_id,
                        or_(Category.path == old_path, Category.path.like(old_path + "/%")),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
        if blocking is not None:
            raise CategoryValidationError(
                f"Cannot move '{blocking}' between the income and expense trees — transactions or budgets use it"
            )

    # Rewrite path + level for the node AND its whole subtree in one UPDATE:
    # match old_path or any descendant prefix, swap the old prefix for the new
    # one, shift level by the depth delta. A per-descendant loop is a
    # rejection (NEXT_TASK.md §B8).
    await session.execute(
        update(Category)
        .where(
            Category.user_id == user_id,
            or_(Category.path == old_path, Category.path.like(old_path + "/%")),
        )
        .values(
            path=func.concat(new_path, func.substring(Category.path, len(old_path) + 1)),
            level=Category.level + depth_delta,
        )
    )
    await session.flush()
    await session.refresh(category)
    # The node's own FK repoints to the new parent; descendants keep theirs.
    category.parent_id = data.parent_id

    # is_leaf flips: the new parent can no longer be a leaf; the old parent
    # becomes a leaf again if it has no children left.
    if new_parent is not None:
        new_parent.is_leaf = False
    if old_parent_id is not None and old_parent_id != category.parent_id:
        old_parent = await _owned_category(session, user_id, old_parent_id)
        if not await _sibling_categories(session, user_id, old_parent_id):
            old_parent.is_leaf = True

    if data.sort_order is not None:
        await _place_at_sort_order(session, user_id, category, data.sort_order)
    else:
        await _renormalize_siblings(session, user_id, data.parent_id)
    await session.flush()
    await session.commit()
    return category


async def delete_category(
    session: AsyncSession, user_id: uuid.UUID, category_id: uuid.UUID
) -> None:
    category = await _owned_category(session, user_id, category_id)
    if category.parent_id is None:
        raise CategoryConflict("Cannot delete the root category")

    blocking = await _subtree_blocking_path(session, user_id, category.path)
    if blocking is not None:
        raise CategoryConflict(f"Cannot delete '{blocking}' — it holds spend")

    parent_id = category.parent_id
    await session.delete(category)
    await session.flush()

    # Subtree went via the FK ondelete=CASCADE; restore the parent's leaf
    # state and keep the sibling group's sort_order dense.
    if parent_id is not None:
        old_parent = await _owned_category(session, user_id, parent_id)
        if not await _sibling_categories(session, user_id, parent_id):
            old_parent.is_leaf = True
        await _renormalize_siblings(session, user_id, parent_id)
        await session.flush()
    await session.commit()


def _converted_net():
    """Per-component net spend in the user's default currency.

    Each component is converted with its transaction's frozen write-time
    rate and rounded to 2 dp *per component* (same per-row rounding rule as
    the Splits ledger, §6a). Same-currency rows have rate 1 and are unchanged.
    """
    return func.round(component_net_amounts.c.net_amount * Transaction.exchange_rate, 2)


MAX_QUERY_DATE = date.max - timedelta(days=1)


def check_date_bounds(*days: date | None) -> None:
    """Dates later than date.max - 1 day overflow the inclusive-end
    arithmetic (`to + 1 day`); callers map this to a 422."""
    if any(d is not None and d > MAX_QUERY_DATE for d in days):
        raise CategoryValidationError(f"dates must not be later than {MAX_QUERY_DATE.isoformat()}")


def _day_start(day: date) -> datetime:
    return day_start(day)


def _net_spend_stmt(
    columns: list,
    user_id: uuid.UUID,
    date_from: date | None,
    date_to: date | None,
):
    """Shared base for every spend aggregation: view joined to transactions,
    scoped to the user, confirmed expenses, inclusive date range (the upper
    bound is the exclusive start of the next day, like
    app/transactions/filters.py)."""
    stmt = (
        select(*columns)
        .select_from(component_net_amounts)
        .join(Transaction, Transaction.id == component_net_amounts.c.transaction_id)
        .where(
            Transaction.user_id == user_id,
            Transaction.status == "confirmed",
            Transaction.type == "expense",
        )
    )
    if date_from is not None:
        stmt = stmt.where(Transaction.date >= _day_start(date_from))
    if date_to is not None:
        stmt = stmt.where(Transaction.date < _day_start(date_to + timedelta(days=1)))
    return stmt


async def aggregate_net_by_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[uuid.UUID, Decimal]:
    """Net spend per leaf category (NEXT_TASK.md §6a, §10).

    The single source of truth for "how much was spent": it reads
    component_net_amounts (Invariant 2), never transaction_components.
    Budgets and the dashboard call this; no other module writes its own
    spend SQL. Amounts are in the user's default currency (see
    `_converted_net`). Dates are inclusive on both ends.
    """
    stmt = _net_spend_stmt(
        [
            component_net_amounts.c.category_id,
            func.coalesce(func.sum(_converted_net()), _ZERO),
        ],
        user_id,
        date_from,
        date_to,
    ).group_by(component_net_amounts.c.category_id)
    result = await session.execute(stmt)
    return {
        category_id: Decimal(str(amount))
        for category_id, amount in result
        if category_id is not None
    }


async def aggregate_net_by_month(
    session: AsyncSession,
    user_id: uuid.UUID,
    date_from: date,
    date_to: date,
) -> dict[date, Decimal]:
    """Net spend per calendar month (India), keyed by the month's first day.

    Same view, filters and rate rule as aggregate_net_by_category; one query.
    Months with no spend are absent — the caller zero-fills.
    """
    month = func.date_trunc("month", func.timezone("Asia/Kolkata", Transaction.date))
    stmt = _net_spend_stmt(
        [month.label("month"), func.coalesce(func.sum(_converted_net()), _ZERO)],
        user_id,
        date_from,
        date_to,
    ).group_by(month)
    result = await session.execute(stmt)
    return {m.date(): Decimal(str(amount)) for m, amount in result}


async def aggregate_net_by_merchant(
    session: AsyncSession,
    user_id: uuid.UUID,
    date_from: date | None,
    date_to: date | None,
    limit: int,
) -> list[dict]:
    """Top merchants: confirmed expenses grouped by normalised description
    (trimmed, case-folded), ordered by transaction count then net total.
    Same view and rate rule as the other aggregations; one query."""
    key = func.lower(func.trim(Transaction.description))
    count = func.count(func.distinct(Transaction.id))
    total = func.coalesce(func.sum(_converted_net()), _ZERO)
    stmt = (
        _net_spend_stmt(
            [
                key.label("merchant"),
                func.min(func.trim(Transaction.description)).label("name"),
                count.label("count"),
                total.label("total"),
            ],
            user_id,
            date_from,
            date_to,
        )
        .group_by(key)
        .order_by(count.desc(), total.desc(), key)
        .limit(limit)
    )
    result = await session.execute(stmt)
    return [
        {"merchant": row.merchant, "name": row.name, "count": row.count, "total": Decimal(str(row.total))}
        for row in result
    ]


def category_node(category: Category) -> dict:
    return {
        "id": category.id,
        "name": category.name,
        "parent_id": category.parent_id,
        "path": category.path,
        "level": category.level,
        "sort_order": category.sort_order,
        "spending_limit": category.spending_limit,
        "spending_limit_period": category.spending_limit_period,
        "is_leaf": category.is_leaf,
        "is_default": category.is_default,
        "icon": category.icon,
        "children": [],
    }


def build_tree(categories: list[Category]) -> list[dict]:
    """Assemble a nested tree from a path-ordered flat list.

    Single pass over the flat list: nodes attach to their parent by id,
    then siblings are sorted by (sort_order, name). Shared by the plain
    tree (B5) and the aggregated tree (B10).
    """
    nodes = [category_node(category) for category in categories]
    by_id = {node["id"]: node for node in nodes}
    roots: list[dict] = []
    for node in nodes:
        parent = by_id.get(node["parent_id"])
        if parent is None:
            roots.append(node)
        else:
            parent["children"].append(node)
    for node in nodes:
        node["children"].sort(key=lambda child: (child["sort_order"], child["name"]))
    roots.sort(key=lambda node: (node["sort_order"], node["name"]))
    return roots


def limit_band(percent_used: float) -> str:
    """NEXT_TASK.md §10: <70% ok, 70–100% warning, >100% over."""
    if percent_used < 70:
        return "ok"
    if percent_used <= 100:
        return "warning"
    return "over"


def aggregate_tree(
    categories: list[Category], totals: dict[uuid.UUID, Decimal]
) -> list[dict]:
    """Annotate the category tree with spent / limit figures.

    One aggregation query for the whole tree (aggregate_net_by_category),
    then a pure Python rollup: parent spent = sum of descendant leaves.
    Nodes are processed level-descending, which guarantees children are
    computed before their parent (level strictly increases down the tree).
    """
    tree = build_tree(categories)
    nodes: list[dict] = []

    def collect(items: list[dict]) -> None:
        for node in items:
            nodes.append(node)
            collect(node["children"])

    collect(tree)
    for node in sorted(nodes, key=lambda n: n["level"], reverse=True):
        if node["children"]:
            node["spent"] = sum(
                (child["spent"] for child in node["children"]), _ZERO
            )
        else:
            node["spent"] = totals.get(node["id"], _ZERO)

        limit = node["spending_limit"]
        if limit is None:
            node["limit_used_pct"] = None
            node["limit_status"] = "none"
        else:
            percent_used = round(float(node["spent"] / limit * 100), 2)
            node["limit_used_pct"] = percent_used
            node["limit_status"] = limit_band(percent_used)
    return tree
