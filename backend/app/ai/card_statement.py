"""A card or bank statement is not a receipt (Phase 22.7). Text rules only, no model.

A statement PDF attached to a mail ("... Credit Card Statement for the period ...") has a total in it, so the receipt
reader booked it as one purchase. It belongs under Statements, where each row becomes its own transaction.

The rule is narrow on purpose: a bill that merely has a billing period and an amount due (electricity, phone,
broadband, a cloud or SaaS invoice) is a real expense and stays a receipt. A card statement must show all of
card wording, a MINIMUM amount due, and a statement date or period. A bank statement of account must show its
opening and closing balance, a bank account number or IFSC, and a transaction table. "Not a statement: read it as a receipt" on the Processing item overrides it.
"""

import re

NOT_RECEIPT = "card_statement"
TEXT = "A card statement, not a purchase: import it under Statements"
FLAG = "skip_card_statement"  # set on the task by the override

_CARD = re.compile(
    r"\bcredit\s*card\b|\bcard\s*(?:number|no\b)|[xX*\u2022]{4}[\s\dxX*\u2022-]{0,12}\d{4}\b", re.IGNORECASE
)
_MIN_DUE = re.compile(r"\bminimum\s+(?:amount|amt\.?|payment)\s*(?:due)?\b|\bminimum\s+due\b", re.IGNORECASE)
_STATEMENT = re.compile(r"\bstatement\s+(?:date|period)\b|\bstatement\s+for\s+the\s+period\b", re.IGNORECASE)
_ACCOUNT_STATEMENT = re.compile(r"\bstatement\s+of\s+account\b|\baccount\s+statement\b", re.IGNORECASE)
# What only a bank prints: an IFSC/MICR code, a savings or current account, a/c no. A gas bill or hotel folio also has
# an "account number", "debit" and "credit", so those words alone prove nothing.
_BANK_ACCOUNT = re.compile(r"\bifsc\b|\bmicr\b|\ba/c\s*no\b|\b(?:savings|current)\s+account\b", re.IGNORECASE)
_TABLE = re.compile(r"\bwithdrawals?\b|\bnarration\b|\bparticulars\b|\bvalue\s+date\b|\bchq\b|\bcheque\b", re.IGNORECASE)
_OPENING = re.compile(r"\bopening\s+balance\b", re.IGNORECASE)
_CLOSING = re.compile(r"\bclosing\s+balance\b", re.IGNORECASE)


def is_card_statement(text: str) -> bool:
    if not text:
        return False
    head = text[:20_000]  # a statement says so on its first pages
    card = bool(_CARD.search(head) and _MIN_DUE.search(head) and _STATEMENT.search(head))
    bank = bool(
        _ACCOUNT_STATEMENT.search(head) and _OPENING.search(head) and _CLOSING.search(head)
        and _BANK_ACCOUNT.search(head) and _TABLE.search(head)  # a gas bill or a hotel folio has balances too
    )
    return card or bank
