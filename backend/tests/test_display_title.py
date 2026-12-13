"""A transfer paisa made from a message is headed by the account the money went to (22.20)."""

import uuid
from types import SimpleNamespace

from app.transactions.schemas import display_title

BANK, CARD = uuid.uuid4(), uuid.uuid4()


def _tx(type_="transfer", ai_source="email", description="CRED Club"):
    return SimpleNamespace(type=type_, ai_source=ai_source, description=description,
                           source_account_id=BANK, destination_account_id=CARD)


def test_message_transfer_names_the_paid_account():
    assert display_title(_tx(), "HDFC Salary", "Amazon Pay ICICI Credit Card") == "Amazon Pay ICICI Credit Card"


def test_on_the_receiving_account_page_it_names_the_other_side():
    assert display_title(_tx(), "HDFC Salary", "Amazon Pay ICICI Credit Card", CARD) == "HDFC Salary"
    assert display_title(_tx(), "HDFC Salary", "Amazon Pay ICICI Credit Card", BANK) == "Amazon Pay ICICI Credit Card"


def test_manual_transfer_and_split_settlement_keep_their_words():
    tx = _tx(ai_source="manual", description="Split settlement — Bob")
    assert display_title(tx, "HDFC Salary", "Splits") == "Split settlement — Bob"


def test_expense_keeps_its_description():
    assert display_title(_tx(type_="expense"), "HDFC Salary", None) == "CRED Club"


def test_missing_name_falls_back_to_description():
    assert display_title(_tx(), "HDFC Salary", None) == "CRED Club"
