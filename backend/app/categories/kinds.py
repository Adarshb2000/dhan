"""Category kinds and the income tree (Phase 8.2).

A category's kind is its path root: ``income`` or anything else (expense).
"""
INCOME_ROOT_PATH = "income"
INCOME_FALLBACK_PATH = "income/other-income"
EXPENSE_FALLBACK_PATH = "expenses/miscellaneous/other"

# (name, slug) leaves under the Income root
INCOME_LEAVES = [
    ("Salary", "salary"),
    ("Interest", "interest"),
    ("Refunds & Cashback", "refunds-and-cashback"),
    ("Other Income", "other-income"),
    ("Dividends", "dividends"),  # kept last so Dividends sorts after the other income leaves
]


def category_kind(path: str) -> str:
    """``income`` for the income root and its subtree; every other root is expense."""
    return "income" if path == INCOME_ROOT_PATH or path.startswith(INCOME_ROOT_PATH + "/") else "expense"


def required_kind(tx_type: str) -> str | None:
    """Category kind a transaction type's components must have (None: no components)."""
    return {"expense": "expense", "income": "income"}.get(tx_type)
