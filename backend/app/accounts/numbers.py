"""The card and account numbers (last 4) one account answers to.

An account has a main last 4 (shown on the card) and may list other last 4s: an add-on card, or a debit card whose
number differs from the account's. A message, receipt, statement marker or card payment naming any of them is that
account. Every comparison of an account's number with a number read from text goes through here.
"""

from sqlalchemy import ColumnElement, String, any_, cast, or_

from app.models import Account

MAX_OTHER_LAST_FOURS = 8


def last_fours(account: Account) -> tuple[str, ...]:
    """Every last 4 of the account, the main one first."""
    return tuple(([account.last_four_digits] if account.last_four_digits else []) + list(account.other_last_fours or []))


def combine(main: str | None, others: list[str] | None) -> tuple[str, ...]:
    """The same as ``last_fours`` for values already read from columns (a query row)."""
    return tuple(([main] if main else []) + list(others or []))


def has_last_four(account: Account, value: str | None) -> bool:
    return bool(value) and value in last_fours(account)


def matches_last_four(value: str) -> ColumnElement[bool]:
    """SQL: the account's main number is ``value`` or ``value`` is one of its other numbers."""
    return or_(Account.last_four_digits == value, cast(value, String(4)) == any_(Account.other_last_fours))
