"""Registration-time seeding: default category tree, default tags, Splits account.

Data source: docs/plan/00-architecture.md §Default Category Tree & Tags.
Materialized paths are lowercase-slugified: "Expenses" -> "expenses",
"Food & Dining" -> "food-and-dining".
"""

from datetime import datetime, timezone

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
    ("Family", "family"),  # Phase 20
]

# Bump when defaults are added. New users get everything and are stamped with this; existing users were stamped 0 by
# migration 0013, which added the Phase 20 additions once and set 1. Nothing ever re-adds a default after that.
DEFAULTS_VERSION = 1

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
    # Phase 20
    ("essentials", "Fuel", "fuel"),
    ("essentials", "Mobile & Internet", "mobile-and-internet"),
    ("essentials", "Household Help", "household-help"),
    ("essentials", "Society Maintenance", "society-maintenance"),
    ("food-and-dining", "Cafes & Coffee", "cafes-and-coffee"),
    ("food-and-dining", "Office Meals", "office-meals"),
    ("lifestyle", "Online Shopping", "online-shopping"),
    ("lifestyle", "Salon & Spa", "salon-and-spa"),
    ("travel", "Cabs & Auto", "cabs-and-auto"),
    ("travel", "Parking & Tolls", "parking-and-tolls"),
    ("financial", "Credit Card Fees", "credit-card-fees"),
    ("financial", "Interest Paid", "interest-paid"),
    ("family", "Kids & School", "kids-and-school"),
    ("family", "Parents", "parents"),
    ("family", "Gifts for Family", "gifts-for-family"),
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
    # Phase 20
    ("family", "#E91E63"),
    ("friends", "#3498DB"),
    ("office", "#7F8C8D"),
    ("festival", "#F39C12"),
    ("medical", "#C0392B"),
    ("online", "#1ABC9C"),
    ("cash", "#27AE60"),
    ("trip", "#00B894"),
    ("subscription", "#8E44AD"),
    ("weekend", "#FD79A8"),
]


async def seed_defaults(session: AsyncSession, user: User) -> None:
    """Create default category tree + tags + system Splits account for a user.

    Call inside the same transaction as user creation.
    """
    # --- Category tree ---
    user.defaults_version = DEFAULTS_VERSION
    # A new account has no spending to build budgets from: nothing to do on the first Budgets visit.
    user.budgets_auto_at = datetime.now(timezone.utc)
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
