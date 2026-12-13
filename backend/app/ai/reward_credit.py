"""A reward or gift-card credit is money in, never a spend (Phase 22.17). Text rules only, no model.

An Amazon Pay mail "Thank you for using Amazon Pay ICICI Bank Credit Card. We have added reward points ... to your Amazon
Pay balance 'Gifts and Credits'. Received ... Amazon Pay eGift Card Rs 3,895.00" has no number, and the opening line can
lead a model to read it as a card spend. A body matches only when it has a credit phrase AND no phrase that says money was
spent. "Thank you for using" alone does not veto: only real spend wording does, so a spend that merely mentions rewards
("Rs 450 spent ... earn 5 reward points") stays a spend and a statement that lists points earned stays a statement.
Generic words such as "purchases" or "transaction" veto only next to an amount, since a promo footer uses them too.
"""

import re

from app.ai.transfers import REWARD_PATH

_FLAGS = re.IGNORECASE | re.DOTALL

_CREDIT = re.compile(
    r"\b(?:reward|bonus)\s+points?\b.{0,100}?\b(?:added|credited)\b"
    r"|\b(?:added|credited)\b.{0,60}?\b(?:reward|bonus)\s+points?\b"
    r"|\bcash\s?back\b.{0,60}?\b(?:credited|added)\b"
    r"|\b(?:credited|added)\b.{0,60}?\bcash\s?back\b"
    r"|\b(?:reward|gift|points?|credits?)\b.{0,100}?\b(?:added|credited)\b.{0,80}?\bto\s+your\b.{0,50}?\b(?:balance|wallet)\b",
    _FLAGS,
)
_GIFT = re.compile(r"\be[\s-]?gift\b|\bgift\s+cards?\b", _FLAGS)
_RECEIVED = re.compile(r"\breceived\b", _FLAGS)
# The veto has three parts, so a long promo footer ("get rewarded on all your purchases", "View Statement", "every
# transaction gives you 2%") does not hide a real reward credit, while a real spend or statement still does:
# 1. words that only a spend uses, anywhere in the text;
_SPEND_ANY = re.compile(
    r"\b(?:spent|debited|deducted|withdrawn|txn)\b|\btransaction\s+of\b|\border\s+(?:total|id|no)\b",
    _FLAGS,
)
# 2. generic spend words that a promo also uses, only next to an amount (as 22.11 does for card notices);
_SPEND_NEAR = re.compile(
    r"\b(?:paid|purchase[ds]?|charged|transferred|sent|transaction|payment)\b|\bused\s+(?:at|for|on)\b",
    _FLAGS,
)
_AMOUNT = re.compile(r"(?:\brs\.?|\binr|\u20b9)\s*[\d,]+", _FLAGS)
_NEAR = 40
# 3. a card statement or a promise of money later, anywhere. Bare "statement" is not here: a reward mail has a
# "View Statement" link.
_NOT_YET = re.compile(
    r"\bstatement\s+(?:date|period|for|of\s+account)\b|\b(?:card|account|e[\s-]?)\s*statement\b"
    r"|\b(?:total|minimum|min\.?)\s+(?:amount\s+|amt\.?\s+)?due\b|\bwill\s+be\s+(?:credited|added)\b|\bcredit\s+limit\b",
    _FLAGS,
)

CATEGORY_PATH = REWARD_PATH  # "income/refunds-and-cashback"
SOURCE = "rule"
FLAG = "reward_credit"  # set on a read's stored result, so a Review re-check books it the same way


def is_reward_credit(text: str) -> bool:
    if not text:
        return False
    head = text[:20_000]
    credit = bool(_CREDIT.search(head)) or bool(_GIFT.search(head) and _RECEIVED.search(head))
    return credit and not _spent(head)


def _spent(head: str) -> bool:
    if _SPEND_ANY.search(head) or _NOT_YET.search(head):
        return True
    return any(_SPEND_NEAR.search(head[max(0, m.start() - _NEAR) : m.end() + _NEAR]) for m in _AMOUNT.finditer(head))
