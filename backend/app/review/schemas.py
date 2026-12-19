"""Review-queue request/response schemas."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from app.deposits.schemas import ReviewDeposit
from app.transactions.schemas import ComponentCreate


class ReviewComponent(BaseModel):
    category_id: uuid.UUID | None
    category_name: str | None
    amount: Decimal
    description: str | None


class TransactionSummary(BaseModel):
    id: uuid.UUID
    date: datetime
    description: str
    total_amount: Decimal
    currency: str
    type: str
    status: str
    source_account_id: uuid.UUID | None
    destination_account_id: uuid.UUID | None
    account_name: str | None
    ai_source: str
    ai_confidence: Decimal | None
    notes: str | None
    tag_ids: list[uuid.UUID]
    components: list[ReviewComponent]


class ReviewSource(BaseModel):
    """Where a Review item came from, so it can be checked by hand. Never mail text: a mail is only a link."""

    kind: Literal["mail", "sms", "statement", "receipt", "manual"]
    inbox_message_id: uuid.UUID | None = None  # mail: the Inbox message (None with gone=True)
    gone: bool = False  # mail: deleted, or sealed to an old mail key
    sms_text: str | None = None  # sms: the text, only while paisa still keeps it
    sms_sender: str | None = None
    received_at: datetime | None = None  # sms: when it arrived
    statement_import_id: uuid.UUID | None = None
    statement_line: int | None = None  # statement: the row number in the file (spreadsheets only)
    statement_page: int | None = None  # statement: the page, for a PDF row that records one
    filename: str | None = None  # statement file, or the receipt / attachment
    receipt_task_id: uuid.UUID | None = None


class DuplicateSide(BaseModel):
    """One side of a possible duplicate, as the card shows it."""

    transaction_id: uuid.UUID
    source: str  # sms | email | statement_row | receipt | the transaction's ai_source
    amount: Decimal
    currency: str
    date: datetime
    time_precision: str
    time_source: str | None
    account_name: str | None
    last_four: str | None
    description: str
    merchant: str | None  # the counterparty text the bank sent
    reference: str | None  # the UPI reference, when the text had one
    origin: ReviewSource | None = None  # where this side came from (filled by the Review listing)


class DuplicateInfo(BaseModel):
    reason: str
    this: DuplicateSide
    other: DuplicateSide


class TransferCard(BaseModel):
    id: uuid.UUID
    name: str
    last_four: str | None


class TransferInfo(BaseModel):
    """A possible transfer between the user's own accounts, as the Review card shows it."""

    reason: str
    rule: str  # equal_amount | card_band | card_payment | shared_ref | card_pick | atm_cash
    reward_amount: Decimal | None  # a card pair: what the card was credited above the debit
    this: DuplicateSide
    other: DuplicateSide | None  # None: a card bill payment whose card is not known, pick one
    cards: list[TransferCard]


class PairInfo(BaseModel):
    """"Paired as a transfer with ...": what the transaction detail shows, with Undo."""

    rule: str
    reason: str
    auto: bool
    with_label: str | None
    reward: Decimal | None
    one_sided: bool  # paid to a card whose own message has not arrived
    completed: bool  # the card's own message was absorbed later


class PickCard(BaseModel):
    card_account_id: uuid.UUID


class PurchaseMember(BaseModel):
    """Another document about the purchase of a card (Phase 22.27)."""

    task_id: uuid.UUID
    source: Literal["email", "receipt", "order_mail"]
    description: str | None
    amount: Decimal | None
    currency: str | None
    date: str | None
    receipt_task_id: uuid.UUID | None = None  # a file to view
    origin: ReviewSource | None = None


class PurchaseGroup(BaseModel):
    """The card stands for several documents. ``sure``: Create, Merge and Dismiss act on all of them. Not sure: they may be one
    purchase or several real ones, the owner says which; until then every action is the leading document's alone."""

    sure: bool
    members: list[PurchaseMember]


class SamePurchase(BaseModel):
    task_ids: list[uuid.UUID] = Field(min_length=2, max_length=100)  # every document the card listed, its own included


class ReviewItem(BaseModel):
    kind: Literal["transaction", "potential_match", "unlinked", "possible_duplicate", "possible_transfer", "fixed_deposit"]
    id: uuid.UUID  # transaction id for kind=transaction, else the task id
    task_id: uuid.UUID | None
    receipt_task_id: uuid.UUID | None
    source: Literal["sms", "email", "receipt", "statement"] | None
    confidence: Decimal | None
    low_confidence: bool
    created_at: datetime
    amount: Decimal | None
    currency: str | None
    date: str | None
    description: str | None
    account_id: uuid.UUID | None
    account_name: str | None
    categories: list[str]
    reason: str | None
    reason_text: str | None
    parsed: dict | None
    date_note: str | None = None  # a receipt's date that may be misread, in words
    transaction: TransactionSummary | None
    statement_import_id: uuid.UUID | None = None  # set for rows created by a bank statement import
    statement_label: str | None = None  # "HDFC statement": the group heading
    duplicate: DuplicateInfo | None = None  # kind=possible_duplicate: both sides and why
    transfer: TransferInfo | None = None  # kind=possible_transfer: both sides, why, the reward line, the card picker
    deposit: ReviewDeposit | None = None  # kind=fixed_deposit: check the amounts, what paid for it, or did a credit close it
    origin: ReviewSource | None = None  # where it came from (the field `source` is the short badge kind)
    group: PurchaseGroup | None = None  # the other mails and receipts of the same purchase


class AutoMergedItem(BaseModel):
    task_id: uuid.UUID
    merged_at: str | None
    score: str | None
    receipt: dict
    transaction: TransactionSummary | None
    origin: ReviewSource | None = None
    joined: int = 0  # other mails and receipts of the same purchase that joined with it (undo brings them back too)


class EvidenceOut(BaseModel):
    """One source document behind a transaction (the Sources list on the detail page)."""

    id: uuid.UUID
    kind: str
    link: str  # primary | duplicate
    occurred_at: datetime
    time_precision: str
    time_source: str | None
    reference: str | None  # the UPI reference, shortened
    reason: str | None  # why a copy was merged
    undoable: bool
    origin: ReviewSource | None = None  # where the document is: opens the mail, receipt or statement; gone=True when removed


class ReviewCount(BaseModel):
    pending: int


class ModelReads(BaseModel):
    """Pending model reads that "Approve all" would approve: the ids the user is shown."""

    count: int
    ids: list[uuid.UUID]


class ApproveModelReads(BaseModel):
    ids: list[uuid.UUID]
    group: str | None = None  # approve one sender's reads only: the group key from /model-reads/groups


class ModelReadGroup(BaseModel):
    """The pending plain model reads of one sender (Phase 22.7)."""

    key: str  # "sms:<hash>" | "mail:<hash>" | "unknown"
    kind: Literal["sms", "mail", "unknown"]
    label: str  # SMS sender ID, mail domain, or "Sender not recorded"
    count: int
    ids: list[uuid.UUID]
    samples: list[TransactionSummary]  # the newest three
    counts_for_trust: bool = False  # approving it counts one approval for this sender; false for imported mail and fallback groups


class ModelReadGroups(BaseModel):
    count: int
    ids: list[uuid.UUID]
    groups: list[ModelReadGroup]


class ApproveAllResult(BaseModel):
    approved: int


class AutoAddedItem(BaseModel):
    """A transaction a trusted sender's message added without Review."""

    transaction: TransactionSummary
    sender_label: str | None
    reason: str
    added_at: datetime
    can_undo: bool = True
    note: str | None = None
    origin: ReviewSource | None = None
    # Phase 22.19: a wallet mail and the card or bank debit that paid for it, merged by themselves ("wallet_pair"). The
    # undo is the duplicate undo of this evidence row (the pair is separated again), not "send back to Review".
    kind: str = "trusted_sender"
    evidence_id: uuid.UUID | None = None


class CreateOverrides(BaseModel):
    date: datetime | None = None
    description: str | None = Field(default=None, min_length=1, max_length=500)
    total_amount: Decimal | None = Field(default=None, gt=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    type: Literal["expense", "income"] | None = None
    notes: str | None = None
    components: list[ComponentCreate] | None = None
    tag_ids: list[uuid.UUID] | None = None


class CreateFromTask(BaseModel):
    account_id: uuid.UUID
    overrides: CreateOverrides | None = None


class RecheckResult(BaseModel):
    matched: int  # items that found their account, or (a receipt, an order mail) their payment


class ActionResult(BaseModel):
    task_id: uuid.UUID | None
    transaction: TransactionSummary | None
    possible_duplicate: bool = False  # a mail or SMS booked from Review that looks like another transaction (22.18)
    evidence_id: uuid.UUID | None = None  # a Same answer: the copy's evidence, so it can be undone


class BulkItem(BaseModel):
    kind: str
    id: uuid.UUID


class BulkItems(BaseModel):
    # At most 500, checked in the service for a plain 422 message; the bound here only stops a huge body early.
    items: list[BulkItem] = Field(max_length=5000)


class BulkDone(BaseModel):
    kind: str
    id: uuid.UUID
    undoable: bool  # False for a discarded transaction and for a receipt: neither has a way back today


class BulkSkipped(BaseModel):
    kind: str
    id: uuid.UUID
    reason: str


class AssignMany(BaseModel):
    account_id: uuid.UUID
    task_ids: list[uuid.UUID] = Field(max_length=5000)  # at most 500, checked in the service for a plain 422 message
    from_sender_group: str | None = Field(default=None, max_length=200)
    always_use: bool = False  # also link that group's mail sender to this account (22.21); needs from_sender_group


class MergeMany(BaseModel):
    task_ids: list[uuid.UUID] = Field(max_length=5000)  # at most 500, checked in the service for a plain 422 message


class MergeManyResult(BaseModel):
    merged: int
    merged_ids: list[uuid.UUID]
    skipped: int  # a tie or a split-bearing target: the owner chooses the transaction
    skipped_ids: list[uuid.UUID]
    failed: list["AssignFailed"]


class AssignFailed(BaseModel):
    task_id: uuid.UUID
    reason: str


class AssignManyResult(BaseModel):
    booked: int
    flagged: int  # booked, but looks like another transaction: waits in Duplicates
    failed: list[AssignFailed]
    booked_ids: list[uuid.UUID]
    flagged_ids: list[uuid.UUID]
    account_name: str
    linked_sender: bool = False  # the group's sender is now linked to the account (22.21)
    linked_booked: int = 0  # other waiting reads of that sender the new link booked


class DismissManyResult(BaseModel):
    dismissed: list[BulkDone]
    skipped: list[BulkSkipped]


class UndismissManyResult(BaseModel):
    restored: list[BulkDone]
    skipped: list[BulkSkipped]
