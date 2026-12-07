"""Registration-time seeding: default category tree, default tags, Splits account.

Data source: docs/plan/00-architecture.md §Default Category Tree & Tags.
Materialized paths are lowercase-slugified: "Expenses" -> "expenses",
"Food & Dining" -> "food-and-dining".
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.categories.kinds import INCOME_LEAVES, INCOME_ROOT_PATH
from app.models import Account, Category, Tag, User

# (name, slug) — level 1 parents under Expenses
DEFAULT_PARENTS = [
    ("Essentials", "essentials"),
    ("Food & Dining", "food-and-dining"),
    ("Lifestyle", "lifestyle"),
    ("Entertainment", "entertainment"),
    ("Education", "education"),
    ("Financial", "financial"),
    ("Investments", "investments"),
    ("Gifts & Donations", "gifts-and-donations"),
    ("Travel", "travel"),
    ("Miscellaneous", "miscellaneous"),
]

# (parent_slug, name, slug) — leaves
DEFAULT_LEAVES = [
    ("essentials", "Groceries", "groceries"),
    ("essentials", "Rent / Housing", "rent-housing"),
    ("essentials", "Utilities", "utilities"),
    ("essentials", "Transportation", "transportation"),
    ("essentials", "Healthcare", "healthcare"),
    ("food-and-dining", "Dining Out", "dining-out"),
    ("food-and-dining", "Order In / Delivery", "order-in-delivery"),
    ("food-and-dining", "Snacks & Beverages", "snacks-and-beverages"),
    ("food-and-dining", "Alcohol", "alcohol"),
    ("lifestyle", "Clothing & Accessories", "clothing-and-accessories"),
    ("lifestyle", "Personal Care", "personal-care"),
    ("lifestyle", "Fitness & Sports", "fitness-and-sports"),
    ("lifestyle", "Subscriptions", "subscriptions"),
    ("entertainment", "Movies & Shows", "movies-and-shows"),
    ("entertainment", "Gaming", "gaming"),
    ("entertainment", "Books & Media", "books-and-media"),
    ("entertainment", "Events & Concerts", "events-and-concerts"),
    ("education", "Courses & Certifications", "courses-and-certifications"),
    ("education", "Books & Materials", "books-and-materials"),
    ("education", "Tuition", "tuition"),
    ("financial", "Taxes", "taxes"),
    ("financial", "Insurance", "insurance"),
    ("financial", "EMI / Loan Payments", "emi-loan-payments"),
    ("financial", "Bank Charges & Fees", "bank-charges-and-fees"),
    ("investments", "Stocks & Mutual Funds", "stocks-and-mutual-funds"),
    ("investments", "Fixed Deposits", "fixed-deposits"),
    ("investments", "Crypto", "crypto"),
    ("investments", "Retirement / Pension", "retirement-pension"),
    ("gifts-and-donations", "Gifts Given", "gifts-given"),
    ("gifts-and-donations", "Charity / Donations", "charity-donations"),
    ("travel", "Flights", "flights"),
    ("travel", "Hotels & Stay", "hotels-and-stay"),
    ("travel", "Local Transport", "local-transport"),
    ("travel", "Activities & Sightseeing", "activities-and-sightseeing"),
    ("miscellaneous", "Home Improvement", "home-improvement"),
    ("miscellaneous", "Electronics & Gadgets", "electronics-and-gadgets"),
    ("miscellaneous", "Pet Care", "pet-care"),
    ("miscellaneous", "Other", "other"),
]

# (name, hex color)
DEFAULT_TAGS = [
    ("vacation", "#4ECDC4"),
    ("work", "#45B7D1"),
    ("birthday", "#F7DC6F"),
    ("emergency", "#E74C3C"),
    ("recurring", "#9B59B6"),
    ("reimbursable", "#2ECC71"),
    ("impulse", "#E67E22"),
]


async def seed_defaults(session: AsyncSession, user: User) -> None:
    """Create default category tree + tags + system Splits account for a user.

    Call inside the same transaction as user creation.
    """
    # --- Category tree ---
    root = Category(
        user_id=user.id,
        name="Expenses",
        parent_id=None,
        path="expenses",
        level=0,
        sort_order=0,
        is_leaf=False,
        is_default=True,
    )
    session.add(root)
    await session.flush()  # get root.id

    parents: dict[str, Category] = {}
    for order, (name, slug) in enumerate(DEFAULT_PARENTS):
        cat = Category(
            user_id=user.id,
            name=name,
            parent_id=root.id,
            path=f"expenses/{slug}",
            level=1,
            sort_order=order,
            is_leaf=False,
            is_default=True,
        )
        session.add(cat)
        parents[slug] = cat
    await session.flush()  # get parent ids

    for parent_slug, name, slug in DEFAULT_LEAVES:
        session.add(
            Category(
                user_id=user.id,
                name=name,
                parent_id=parents[parent_slug].id,
                path=f"expenses/{parent_slug}/{slug}",
                level=2,
                sort_order=0,
                is_leaf=True,
                is_default=True,
            )
        )

    # --- Income tree (K1) ---
    income_root = Category(
        user_id=user.id,
        name="Income",
        parent_id=None,
        path=INCOME_ROOT_PATH,
        level=0,
        sort_order=1,
        is_leaf=False,
        is_default=True,
    )
    session.add(income_root)
    await session.flush()
    for order, (name, slug) in enumerate(INCOME_LEAVES):
        session.add(
            Category(
                user_id=user.id,
                name=name,
                parent_id=income_root.id,
                path=f"{INCOME_ROOT_PATH}/{slug}",
                level=1,
                sort_order=order,
                is_leaf=True,
                is_default=True,
            )
        )

    # --- Tags ---
    for name, color in DEFAULT_TAGS:
        session.add(Tag(user_id=user.id, name=name, color=color))

    # --- System Splits account ---
    session.add(
        Account(
            user_id=user.id,
            name="Splits",
            type="splits",
            currency=user.default_currency,
            opening_balance=0,
            is_active=True,
        )
    )
