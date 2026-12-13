"""Phase 18: duplicate bank messages, found by exact rules only.

Every SMS, mail or statement row that books a transaction leaves one ``transaction_evidence`` row. A new
message first looks for an existing transaction it is the SAME as:

1. identical SMS: same sender, same normalised body, received within 2 minutes;
2. identical mail: same keyed hash of the normalised text with forward headers stripped (Message-ID dedupe stays);
3. UPI key: same 12-digit RRN (read from bank text by regex), amount, direction and account;
4. card key: same account, amount, direction and a time to the second, within 60 seconds.

A hit books nothing: the message becomes extra evidence on the existing transaction and says why. Without a
key, a bank twin (same account, amount, direction, within 10 minutes) is only a "possible duplicate": the
transaction is created pending_review and Review shows both side by side. Twins are never merged automatically.

The one cross-account rule, ``linked_twin`` (a wallet's mail and the card or bank debit that paid for it), looks at the
whole Indian day and any time precision, and is a possible duplicate in Review. Exactly one counterpart that day, both
sides timed to the minute or better and within 10 minutes: the pair is obvious and is merged by itself, by the same code
as Review's "Same" (``review.duplicates.auto_same``), recorded so that it can be undone.

The rules look at existing evidence whichever source arrived first. ``lock_user`` serialises the check and the
insert per user for the rest of the DB transaction; a partial unique index on the UPI key backs it up.
"""

import hashlib
import hmac
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.parsing import IST
from app.config import settings
from app.models import AITask, DuplicatePair, Transaction, TransactionEvidence

SMS_WINDOW = timedelta(minutes=2)
SMS_RETRY = timedelta(seconds=5)  # a forwarder's retry of the same phone SMS keeps its timestamp
UPI_WINDOW = timedelta(days=3)
MAIL_TEXT_WINDOW = timedelta(days=7)
CARD_SKEW = timedelta(seconds=60)
TWIN_WINDOW = timedelta(minutes=10)
# A wallet read and the card or bank debit that paid for it (Phase 22.16): the same Indian day since 22.19, any time
# precision. It is merged by itself only when the pair is obvious (``LINKED_OBVIOUS``).
LINKED_OBVIOUS = timedelta(minutes=10)
MINUTE_OR_BETTER = ("minute", "second")


# --------------------------------------------------------------------------- keyed hashes


def _hash_key() -> bytes:
    # Keyed from the FIRST SECRETS_KEY entry, like the mail Message-ID hash, with its own HKDF label. Rotating the
    # key means copies stored before it are no longer recognised as the same text.
    first = settings.secrets_key.split(",")[0].strip()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"paisa-evidence-text-v1").derive(first.encode())


def keyed_hash(kind: str, text: str) -> str:
    return hmac.new(_hash_key(), f"{kind}\0{text}".encode("utf-8", "replace"), hashlib.sha256).hexdigest()


def sms_hash(sender: str, body: str) -> str:
    return keyed_hash("sms", f"{sender.strip().casefold()}\n{' '.join(body.split()).casefold()}")


_SUBJECT_PREFIX = re.compile(r"^\s*(?:(?:fwd?|re)\s*:\s*)+", re.IGNORECASE)
_FORWARD_MARK = re.compile(r"^[ \t>]*-{2,}\s*(?:forwarded message|original message)\s*-{2,}[ \t]*$", re.IGNORECASE | re.MULTILINE)
_HEADER_LINE = re.compile(r"^[ \t>]*(?:from|date|sent|subject|to|cc|reply-to)[ \t]*:.*$", re.IGNORECASE)


def normalise_mail(subject: str, body: str) -> str:
    """The text a hand-forwarded copy shares with the original: no "Fwd:", no forwarded-message marker or its
    header block (From, Date, Subject, To), no quote marks, whitespace collapsed, case ignored. Anything the
    forwarder typed above the marker is dropped."""
    subject = _SUBJECT_PREFIX.sub("", subject or "")
    marks = list(_FORWARD_MARK.finditer(body or ""))
    if marks:
        rest = body[marks[-1].end():]
        lines = rest.splitlines()
        i = 0
        while i < len(lines) and (not lines[i].strip() or _HEADER_LINE.match(lines[i])):
            i += 1
        body = "\n".join(lines[i:])
    body = re.sub(r"^[ \t>]+", "", body, flags=re.MULTILINE)
    return " ".join(f"{subject}\n{body}".split()).casefold()


def mail_hash(subject: str, body: str) -> str:
    return keyed_hash("mail", normalise_mail(subject, body))


# --------------------------------------------------------------------------- candidate and hit


@dataclass
class Candidate:
    """The document being booked, as the rules see it."""

    user_id: uuid.UUID
    kind: str  # sms | email | statement_row | receipt
    amount: Decimal
    currency: str
    direction: str  # debit | credit
    account_id: uuid.UUID | None
    occurred_at: datetime
    precision: str
    time_source: str | None
    last_four: str | None = None
    received_at: datetime | None = None
    merchant: str | None = None
    rrn: str | None = None
    content_hash: str | None = None
    file_sha256: str | None = None  # a receipt's file
    method: str | None = None  # a receipt's payment line: card | upi | cash | unknown
    task_id: uuid.UUID | None = None
    statement_import_id: uuid.UUID | None = None
    # What undo needs to make the transaction this document would have been.
    tx_type: str = "expense"
    source_account_id: uuid.UUID | None = None
    destination_account_id: uuid.UUID | None = None
    description: str = ""
    ai_confidence: Decimal | None = None
    # The text carries something that tells two purchases apart (a reference, a time to the second, a balance or
    # limit figure). Without one, two identical texts could be two real purchases.
    distinguished: bool = False
    # Phase 19.1: fixed-text facts for transfer pairing (see app.ai.transfers.read_markers).
    pay_marker: str | None = None
    named_last_four: str | None = None
    via_sender: bool = False  # the account came only from a sender link (the message named no card or account number)
    extra: dict = field(default_factory=dict)


@dataclass
class Hit:
    kind: str  # duplicate | possible
    rule: str  # identical_sms | identical_mail | upi_ref | card_time | twin | linked_twin | same_file | receipt_twin
    evidence: TransactionEvidence
    reason: str
    obvious: bool = False  # linked_twin only: the one counterpart that day, timed, within 10 minutes: merged without Review


def _local_time(value: datetime) -> str:
    return value.astimezone(IST).strftime("%H:%M:%S")


def _masked(rrn: str) -> str:
    return f"{rrn[:4]}...{rrn[-3:]}"


def _gap(a: datetime, b: datetime) -> timedelta:
    return abs(a - b)


def _ist_day(value: datetime):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).date()


def _apart(c: "Candidate", e: TransactionEvidence) -> str:
    """How far apart two moments are, in words (a day-only moment has no clock to compare)."""
    if c.precision not in MINUTE_OR_BETTER or e.time_precision not in MINUTE_OR_BETTER:
        return "on the same day (one of them has no time)"
    minutes = max(int(_gap(c.occurred_at, e.occurred_at).total_seconds() // 60), 0)
    if minutes == 0:
        return "in the same minute"
    if minutes < 120:
        return f"{minutes} minute{'s' if minutes != 1 else ''} apart"
    return f"{minutes // 60} hours apart"


def _same_account(c: Candidate, e: TransactionEvidence) -> bool:
    return c.account_id is None or e.account_id is None or c.account_id == e.account_id


def _rule_hit(c: Candidate, e: TransactionEvidence) -> Hit | None:
    same_money = e.amount == c.amount and e.direction == c.direction and e.currency == c.currency
    if (
        c.kind == "sms" and e.kind == "sms" and same_money and c.content_hash and e.content_hash == c.content_hash
        and c.received_at and e.received_at and _gap(c.received_at, e.received_at) <= SMS_WINDOW
        # Identical texts are one message only when something in them tells purchases apart, or the retry kept
        # its timestamp. Two chai purchases 90 s apart can produce byte-identical SMS.
        and (c.distinguished or _gap(c.received_at, e.received_at) <= SMS_RETRY)
    ):
        return Hit("duplicate", "identical_sms", e, "the same message arrived twice within 2 minutes")
    if (
        c.kind == "email" and e.kind == "email" and same_money and c.content_hash and e.content_hash == c.content_hash
        and (
            (c.rrn and e.rrn == c.rrn)
            or (
                c.time_source == e.time_source == "mail_body"
                and c.precision in MINUTE_OR_BETTER and e.time_precision in MINUTE_OR_BETTER
                and c.occurred_at.replace(second=0) == e.occurred_at.replace(second=0)
            )
        )
    ):
        return Hit("duplicate", "identical_mail", e, "the same mail text with the same reference or time (a forwarded or repeated copy)")
    if same_money and c.rrn and e.rrn == c.rrn and _same_account(c, e) and _gap(c.occurred_at, e.occurred_at) <= UPI_WINDOW:
        return Hit("duplicate", "upi_ref", e, f"same UPI ref {_masked(c.rrn)}")
    if (
        same_money
        and c.kind != e.kind  # one channel twice (a double swipe) is two purchases; SMS and mail are one event
        and c.precision == "second"
        and e.time_precision == "second"
        and c.account_id is not None
        and e.account_id == c.account_id
        and (not c.last_four or not e.last_four or c.last_four == e.last_four)
        and _gap(c.occurred_at, e.occurred_at) <= CARD_SKEW
    ):
        return Hit("duplicate", "card_time", e, f"same card, amount and time {_local_time(c.occurred_at)}")
    return None


_RULE_ORDER = {"identical_sms": 0, "identical_mail": 0, "upi_ref": 1, "card_time": 2}


async def find(session: AsyncSession, c: Candidate) -> Hit | None:
    """The existing transaction this document duplicates (a ``duplicate`` hit), else a bank twin it might
    duplicate (a ``possible`` hit), else None. Reads only."""
    window = TWIN_WINDOW + timedelta(minutes=1)
    # The linked-twin rule reads the whole Indian day: a wallet read against a card or bank debit of the other kind.
    day_start = datetime.combine(_ist_day(c.occurred_at), time.min, tzinfo=IST)
    near = and_(
        TransactionEvidence.amount == c.amount,
        TransactionEvidence.direction == c.direction,
        or_(
            TransactionEvidence.occurred_at.between(c.occurred_at - window, c.occurred_at + window),
            and_(
                TransactionEvidence.via_sender.is_(not c.via_sender),
                TransactionEvidence.occurred_at >= day_start,
                TransactionEvidence.occurred_at < day_start + timedelta(days=1),
            ),
            *([TransactionEvidence.rrn == c.rrn] if c.rrn else []),
        ),
    )
    # The same mail text within a week is looked at too: a hand-forwarded copy has no key and must not pass silently.
    same_text = (
        and_(
            TransactionEvidence.kind == "email",
            TransactionEvidence.content_hash == c.content_hash,
            TransactionEvidence.occurred_at.between(c.occurred_at - MAIL_TEXT_WINDOW, c.occurred_at + MAIL_TEXT_WINDOW),
        )
        if c.kind == "email" and c.content_hash
        else None
    )
    rows = (
        await session.execute(
            select(TransactionEvidence)
            .join(Transaction, Transaction.id == TransactionEvidence.transaction_id)
            .where(
                TransactionEvidence.user_id == c.user_id,
                TransactionEvidence.separated.is_(False),
                TransactionEvidence.kind != "receipt",
                Transaction.status != "discarded",
                or_(near, same_text) if same_text is not None else near,
            )
            .order_by(TransactionEvidence.occurred_at, TransactionEvidence.id)
        )
    ).scalars().all()
    hits = [h for e in rows if (h := _rule_hit(c, e)) is not None]
    if hits:
        hits.sort(key=lambda h: (_RULE_ORDER[h.rule], _gap(c.occurred_at, h.evidence.occurred_at)))
        return hits[0]
    texts = [
        e for e in rows
        if c.kind == "email" and e.kind == "email" and c.content_hash and e.content_hash == c.content_hash
        and e.amount == c.amount and e.direction == c.direction and e.currency == c.currency
        and _gap(c.occurred_at, e.occurred_at) <= MAIL_TEXT_WINDOW
    ]
    if texts:
        texts.sort(key=lambda e: _gap(c.occurred_at, e.occurred_at))
        return Hit("possible", "mail_text", texts[0], "Same mail text, nothing dates it.")
    twins = [e for e in rows if _is_twin(c, e)]
    if not twins:
        linked = [e for e in rows if _is_linked_twin(c, e)]
        if not linked:
            return None
        linked.sort(key=lambda e: _gap(c.occurred_at, e.occurred_at))
        e = linked[0]
        obvious = (
            len({x.transaction_id for x in linked}) == 1  # one counterpart TRANSACTION (it may carry an SMS and a mail)
            and c.precision in MINUTE_OR_BETTER
            and e.time_precision in MINUTE_OR_BETTER
            and _gap(c.occurred_at, e.occurred_at) <= LINKED_OBVIOUS
        )
        return Hit(
            "possible", "linked_twin", e,
            f"One of the two came from a linked sender (a wallet) and the other from a card or bank account: same amount, {_apart(c, e)}.",
            obvious=obvious,
        )
    twins.sort(key=lambda e: _gap(c.occurred_at, e.occurred_at))
    e = twins[0]
    minutes = max(int(_gap(c.occurred_at, e.occurred_at).total_seconds() // 60), 0)
    apart = "in the same minute" if minutes == 0 else f"{minutes} minute{'s' if minutes != 1 else ''} apart"
    return Hit(
        "possible", "twin", e,
        f"Same account, amount and direction, {apart}, and nothing in the texts tells them apart.",
    )


def _is_twin(c: Candidate, e: TransactionEvidence) -> bool:
    return (
        e.amount == c.amount
        and e.direction == c.direction
        and e.currency == c.currency
        and c.account_id is not None
        and e.account_id == c.account_id
        and c.precision in MINUTE_OR_BETTER
        and e.time_precision in MINUTE_OR_BETTER
        and _gap(c.occurred_at, e.occurred_at) <= TWIN_WINDOW
        and not (c.rrn and e.rrn and c.rrn != e.rrn)  # two different references: a key says they differ
    )


def _is_linked_twin(c: Candidate, e: TransactionEvidence) -> bool:
    """Phase 22.16: a wallet read (its account came only from a sender link) and a debit or credit of the same amount on
    another account, on the same Indian day (22.19: any time precision, so delayed or imported mail still pairs):
    probably the card or bank charge for the wallet payment. A possible hit; ``find`` marks the obvious one."""
    return (
        c.via_sender != e.via_sender
        and e.amount == c.amount
        and e.direction == c.direction
        and e.currency == c.currency
        and c.account_id is not None
        and e.account_id is not None
        and e.account_id != c.account_id
        and _ist_day(c.occurred_at) == _ist_day(e.occurred_at)
    )


async def pair_decided(session: AsyncSession, user_id: uuid.UUID, a: uuid.UUID, b: uuid.UUID) -> bool:
    low, high = sorted((a, b))
    return (
        await session.execute(
            select(DuplicatePair.id).where(
                DuplicatePair.user_id == user_id, DuplicatePair.tx_low == low, DuplicatePair.tx_high == high
            )
        )
    ).first() is not None


WORKER_LOCK_TIMEOUT = "30s"


class LockBusy(Exception):
    """The user's duplicate lock was held too long (a long statement apply): the worker puts the task back."""


async def lock_user(session: AsyncSession, user_id: uuid.UUID, *, timeout: str | None = None) -> None:
    """Hold this user's duplicate lock until the DB transaction ends. The check-then-insert of two copies being
    booked at the same moment (the worker, a statement import, a Review action) then happens one after the other.
    Every actor takes this lock FIRST, before any row lock, so none can wait on the other's rows while holding it.
    ``timeout`` (the worker): give up with LockBusy instead of waiting behind a long import."""
    if timeout is None:
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"paisa-dup:{user_id}", 0))))
        return
    await session.execute(text(f"SET LOCAL lock_timeout = '{timeout}'"))
    try:
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"paisa-dup:{user_id}", 0))))
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03" or "lock timeout" in str(exc.orig).lower():
            raise LockBusy() from exc
        raise
    await session.execute(text("SET LOCAL lock_timeout = 0"))


class TaskGone(Exception):
    """The task row is gone (the user reset their data) or no longer this worker's: nothing may be written for it."""


async def lock_task(session: AsyncSession, task: AITask) -> None:
    """The worker's lock: ``lock_user`` with the worker's timeout, then a check, under the lock, that the task row
    still exists and is still claimed by this worker. A reset of the user's data deletes the task row under the same
    lock, so after this returns nothing the worker writes can point at deleted data. Raises TaskGone otherwise."""
    await lock_user(session, task.user_id, timeout=WORKER_LOCK_TIMEOUT)
    alive = (
        await session.execute(
            select(AITask.id).where(AITask.id == task.id, AITask.status == "processing", AITask.claimed_by == task.claimed_by)
        )
    ).scalar_one_or_none()
    if alive is None:
        raise TaskGone()


# --------------------------------------------------------------------------- writing evidence


def evidence_row(c: Candidate, tx_id: uuid.UUID, link: str) -> TransactionEvidence:
    return TransactionEvidence(
        user_id=c.user_id,
        transaction_id=tx_id,
        kind=c.kind,
        link=link,
        task_id=c.task_id,
        statement_import_id=c.statement_import_id,
        amount=c.amount,
        currency=c.currency,
        direction=c.direction,
        account_id=c.account_id,
        last_four=c.last_four,
        occurred_at=c.occurred_at,
        time_precision=c.precision,
        time_source=c.time_source,
        received_at=c.received_at,
        merchant=(c.merchant or None) and c.merchant[:500],
        rrn=c.rrn,
        content_hash=c.content_hash,
        file_sha256=c.file_sha256,
        method=c.method,
        pay_marker=c.pay_marker,
        named_last_four=c.named_last_four,
        via_sender=c.via_sender,
    )


async def _key_taken(session: AsyncSession, c: Candidate) -> bool:
    return (
        await session.execute(
            select(TransactionEvidence.id).where(
                TransactionEvidence.user_id == c.user_id,
                TransactionEvidence.rrn == c.rrn,
                TransactionEvidence.amount == c.amount,
                TransactionEvidence.direction == c.direction,
                TransactionEvidence.kind != "receipt",
                TransactionEvidence.link == "primary",
                TransactionEvidence.separated.is_(False),
            )
        )
    ).first() is not None


async def record_primary(
    session: AsyncSession, tx_id: uuid.UUID, c: Candidate, possible: Hit | None = None
) -> TransactionEvidence:
    """The evidence of the document that created ``tx_id``. A possible duplicate is marked on it. Flushes."""
    if c.rrn and c.kind != "receipt" and await _key_taken(session, c):
        c.rrn = None  # the same reference on another account: it is not this key's primary (the unique index says one)
    row = evidence_row(c, tx_id, "primary")
    if possible is not None:
        row.possible_of = possible.evidence.transaction_id
        row.possible_reason = possible.reason[:300]
    session.add(row)
    await session.flush()
    return row


def snapshot_of(c: Candidate, category_id: uuid.UUID | None, exchange_rate: Decimal) -> dict:
    """What it takes to make the transaction ``c`` would have been (a duplicate books none)."""
    return {
        "date": c.occurred_at.isoformat(),
        "description": c.description[:500] or "Transaction",
        "total_amount": str(c.amount),
        "currency": c.currency,
        "exchange_rate": str(exchange_rate),
        "type": c.tx_type,
        "source_account_id": None if c.source_account_id is None else str(c.source_account_id),
        "destination_account_id": None if c.destination_account_id is None else str(c.destination_account_id),
        "status": "pending_review",
        "notes": None,
        "ai_source": {"sms": "sms", "email": "email", "statement_row": "statement", "receipt": "receipt"}[c.kind],
        "ai_task_id": None if c.task_id is None else str(c.task_id),
        "ai_confidence": None if c.ai_confidence is None else str(c.ai_confidence),
        "statement_import_id": None if c.statement_import_id is None else str(c.statement_import_id),
        "time_precision": c.precision,
        "time_source": c.time_source,
        "components": (
            [] if c.tx_type == "transfer" else [
                {"category_id": None if category_id is None else str(category_id), "amount": str(c.amount), "description": None}
            ]
        ),
        "tag_ids": [],
    }


async def absorb(session: AsyncSession, c: Candidate, hit: Hit) -> dict:
    """Add ``c`` as a duplicate copy to the transaction ``hit`` points at. Returns the ``duplicate_of`` record for
    the task's parsed_result. Flushes; the caller commits with the task."""
    tx = (await session.execute(select(Transaction).where(Transaction.id == hit.evidence.transaction_id))).scalar_one()
    from app.models import TransactionComponent  # noqa: PLC0415 - keep the import list short

    category_id = (
        await session.execute(
            select(TransactionComponent.category_id)
            .where(TransactionComponent.transaction_id == tx.id)
            .order_by(TransactionComponent.amount.desc(), TransactionComponent.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    row = evidence_row(c, tx.id, "duplicate")
    row.merge = {
        "duplicate_of": str(tx.id),
        "rule": hit.rule,
        "reason": hit.reason,
        "auto": True,
        "snapshot": snapshot_of(c, category_id, Decimal(tx.exchange_rate)),
    }
    session.add(row)
    await session.flush()
    return duplicate_record(tx, hit.rule, hit.reason, auto=True, evidence_id=row.id)


def duplicate_record(tx: Transaction, rule: str, reason: str, *, auto: bool, evidence_id: uuid.UUID) -> dict:
    return {
        "transaction_id": str(tx.id),
        "evidence_id": str(evidence_id),
        "rule": rule,
        "reason": reason,
        "auto": auto,
        "description": tx.description,
        "amount": str(Decimal(tx.total_amount).quantize(Decimal("0.01"))),
        "currency": tx.currency,
        "date": tx.date.isoformat(),
    }


async def forget_task(session: AsyncSession, task_id: uuid.UUID) -> None:
    """A task that is processed again starts without the copy-evidence an earlier run left."""
    rows = (
        await session.execute(
            select(TransactionEvidence).where(TransactionEvidence.task_id == task_id, TransactionEvidence.link == "duplicate")
        )
    ).scalars().all()
    for row in rows:
        await session.delete(row)
    if rows:
        await session.flush()


def mark_task(task: AITask, record: dict | None) -> None:
    parsed = dict(task.parsed_result or {})
    if record is None:
        parsed.pop("duplicate_of", None)
    else:
        parsed["duplicate_of"] = record
    task.parsed_result = parsed
