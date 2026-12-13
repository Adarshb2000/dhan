"""An upcoming-debit notice is not a spend (Phase 22.15). Text rules only, no model.

A bank mail or SMS such as "There is an upcoming E-mandate (Auto payment) of INR 299.00 for Youtube. Amount will be
debited from your HDFC Bank Debit Card ending 4699 on 14/12/2026" tells the owner about money that has NOT moved.
The model read it as a spend; when the real debit arrived, Review showed a duplicate pair.

A body matches only when it has a future-tense debit phrase AND, once those phrases are taken out, no word that says
money moved ("debited", "spent", "sent", "processed", "debit of", "txn", "transaction of", "paid", "thank you for", ...).
A real debit that merely mentions the next one ("Rs 299 debited ... next will be debited on ...") therefore stays a spend.
"""

import re

from app.ai import card_statement

REASON = "upcoming_debit_notice"  # unlinked_reason of a mail or SMS body that is an upcoming-debit notice
TEXT = "Reminder of a future debit, not a spend"
SWEPT_TEXT = "Removed from Review; add it by hand if it was a spend."
FLAG = card_statement.FLAG  # "Not a reminder: book it" sets it on the task, as for card notices
SUMMARY = "An upcoming debit notice"

_FUTURE = re.compile(
    r"\b(?:will|shall|to|is\s+going\s+to)\s+(?:be|get)\s+(?:auto[\s-]?)?(?:debited|deducted)\b"
    r"|\bis\s+due\s+to\s+be\s+(?:auto[\s-]?)?debited\b"
    r"|\bscheduled\s+(?:to\s+be\s+(?:auto[\s-]?)?debited|for\s+(?:auto[\s-]?)?debit)\b"
    r"|\bupcoming\s+(?:e[\s-]?mandate|mandate|auto[\s-]?pay(?:ment)?|auto[\s-]?debit|standing\s+instruction|si\b|nach|ecs)"
    r"|\bpre[\s-]?debit\s+(?:notification|intimation|alert|notice|reminder)"
    r"|\bauto[\s-]?debit\b.{0,120}?\bwill\s+be\s+(?:processed|initiated|charged|triggered)\b"
    r"|\bwill\s+be\s+charged\s+to\s+your\b",
    re.IGNORECASE,
)
# Every future phrase is taken out before the money-moved check, not only the trigger phrases: "Next instalment will
# be processed on ..." must not leave a bare "processed" that vetoes a real notice.
_FUTURE_ANY = re.compile(
    r"\b(?:will|shall|is\s+going\s+to)\s+(?:be|get)\s+(?:auto[\s-]?)?\w+"
    r"|\bis\s+due\s+to\s+be\s+(?:auto[\s-]?)?\w+"
    r"|\bscheduled\s+(?:to\s+be|for)\s+(?:auto[\s-]?)?\w+",
    re.IGNORECASE,
)
# What says money already moved. Checked on the text with the future phrases removed. Hiding a real spend is the worst
# failure, so this list is wide: a past debit that also names the next one ("NACH debit of Rs 5,000 done ... next will
# be debited on ...", "Amt Sent Rs 299 ... manage your upcoming mandates", "Debit INR 500.00 A/c no. ...") stays a spend.
_MOVED = re.compile(
    r"\b(?:debited|deducted|spent|txn|paid|received|credited|withdrawn|charged|transferred|sent|processed|executed"
    r"|done|completed|purchase[ds]?|refunded|reversed)\b"
    r"|\btransaction\s+of\b|\bsuccessful(?:ly)?\b|\bthank(?:s|\s+you)\s+for\b|\border\s+(?:total|id|no)\b"
    r"|\b(?:invoice|receipt)\b|\bdebit\s+(?:of|by|for|inr|rs\.?|\u20b9)|\bused\s+(?:at|for|on)\b",
    re.IGNORECASE,
)


def is_upcoming_debit_notice(text: str) -> bool:
    if not text:
        return False
    head = text[:20_000]
    if not _FUTURE.search(head):
        return False
    return not _MOVED.search(_FUTURE_ANY.sub(" ", _FUTURE.sub(" ", head)))


def is_waiting_notice(description: str | None, merchant: str | None, body: str | None = None) -> bool:
    """The stored fields of an already booked read: the description and merchant, plus an SMS body while the task still
    holds it. A mail's text is erased once read, so only its stored subject or merchant can show the wording."""
    return is_upcoming_debit_notice(f"{description or ''}\n{merchant or ''}\n{body or ''}")
