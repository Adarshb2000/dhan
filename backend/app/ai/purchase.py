"""One purchase, several documents (Phase 22.27): an invoice, the mail that carried it, an order mail, all about one payment.

Receipts and mails that wait are compared with each other here, never with a bank transaction (``transaction_matcher`` does
that). Nothing about a group is stored while its documents wait: it is worked out from what each one stored, so old items
are grouped too. Only three answers are kept on a task: ``joined`` (it is further evidence of a purchase another document
already brought to a transaction), ``apart`` (the owner took it out) and ``purchase_id`` (the owner said these are one).

Two documents are
- never the same: another currency, totals Rs 1 or more apart, days more than one apart, or different order, trip, invoice or
  UPI numbers (a number of the same kind on both, and none shared);
- the same: a mail and a file it carried, or an order, trip, invoice or payment number they share;
- likely the same: the same shop (``same_shop``), one a mail and the other a file;
- maybe the same: the same shop, and both are mails. Two real orders look exactly like this, so paisa only asks.

A group is sure when nothing in it disagrees and its documents of one kind are tied by a number, not by the shop alone.
Anything less is never joined: the owner is asked, and until then each document is treated alone.

``join`` is the only thing that happens to a document that is not the one merged or booked: it leaves Review and becomes
evidence on the same transaction. It never changes an amount, a component or a transaction, and undo brings it back.

Nothing here logs a merchant, an amount or a message.
"""

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date as Date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import Numeric, and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import numbers
from app.ai import duplicates as dup
from app.ai import receipt_evidence, reward_credit
from app.ai.parsing import IST
from app.models import Account, AITask, Transaction, TransactionEvidence

JOINED = "joined"
APART = "apart"
TOKEN = "purchase_id"
REFS = "purchase_refs"
SAME_PURCHASE = "same_purchase"  # why_code of a possible match with a payment that already carries a like document
JOINED_TEXT = "The same purchase as another mail or receipt: kept as further evidence on its transaction"
NEAR_AMOUNT = Decimal("1")
NEAR_DAYS = 1
MAIL_REASONS = ("no_account_match", "ambiguous_account_match")

# ------------------------------------------------------------------ the numbers a text prints

_REF_TYPES = {
    "order": "order", "trip": "trip", "ride": "trip", "booking": "trip", "invoice": "invoice", "bill": "invoice",
    "payment": "pay", "transaction": "pay", "txn": "pay",
}
# "Order No. 1234", "Order ID: EC-1234", "Order #1234", "Trip ID\n1234", "Invoice Number 26-27/1234". A label is needed: the
# word alone ("Order Total 308") never is. Bounded, no nested quantifiers.
_REF = re.compile(
    r"\b(order|trip|ride|booking|invoice|bill|payment|transaction|txn)[ \t]{0,3}"
    r"(?:(?:id|no|num|number|ref|reference)\b\.?[ \t]{0,3}[:#-]?|[:#])\s{0,6}[#:]?[ \t]{0,3}"
    r"([A-Za-z0-9](?:[A-Za-z0-9/_-]{0,38}[A-Za-z0-9])?)(?![A-Za-z0-9@]|[.,:]\d)",
    re.IGNORECASE,
)
_NAMED = re.compile(r"(?:id|no|num|number|ref|reference)\b|#", re.IGNORECASE)
_PHONE = re.compile(r"(?:UPI)?(?:0|91)?[6-9]\d{9}")
_A_DATE = re.compile(r"\d{1,4}[/-](?:\d{1,2}|[A-Za-z]{3,9})[/-]\d{1,4}")
REF_TEXT = 20_000  # characters of a text looked at
REF_MAX = 6  # numbers kept per kind


def references(text: str | None) -> dict[str, list[str]]:
    """The order, trip, invoice and payment numbers a text prints beside their label, by kind. By pattern, never by a model."""
    found: dict[str, list[str]] = {}
    for match in _REF.finditer((text or "")[:REF_TEXT]):
        raw = match[2]
        if not re.search(r"\d", raw) or _A_DATE.fullmatch(raw):
            continue
        kind = _REF_TYPES[match[1].lower()]
        value = re.sub(r"[^A-Z0-9]", "", raw.upper())
        # "Order: 2 items", "Bill: 308", "Payment: 2025": without "No", "ID" or "#" a short value is no number of its own.
        if not _NAMED.search(match[0][: match.start(2) - match.start()]) and sum(c.isdigit() for c in value) < 5:
            continue
        if kind == "pay" and _PHONE.fullmatch(value):
            continue  # the shop's or the payer's phone (a UPI address): the same on every purchase
        if re.fullmatch(r"\d{4}", value) and re.match(r" \d{4}\b", match.string[match.end() : match.end() + 6]):
            continue  # printed in blocks: the first block alone may be on many orders
        have = found.setdefault(kind, [])
        if value and value not in have and len(have) < REF_MAX:
            have.append(value)
    return {k: v for k, v in found.items() if v}


# ------------------------------------------------------------------ the rule (pure)


@dataclass(frozen=True)
class Node:
    """A waiting document as the rule sees it."""

    id: uuid.UUID
    kind: str  # mail | file
    total: Decimal
    currency: str | None
    day: Date | None
    shop: str | None
    refs: dict[str, frozenset[str]] = field(default_factory=dict)
    rrn: str | None = None
    carried: frozenset[str] = frozenset()  # the receipt tasks of the files this mail carried
    token: str | None = None
    apart: bool = False


def node_of(task: AITask, parsed: dict | None = None) -> Node | None:
    """None for a task that is no purchase on its own: no total, a credit, a doubted read."""
    parsed = (task.parsed_result or {}) if parsed is None else parsed
    receipt = task.type == "receipt"
    if not receipt and (
        task.type != "email" or parsed.get("type") != "debit" or parsed.get(reward_credit.FLAG) or parsed.get("model_said_not_transaction")
    ):
        return None
    try:
        total = Decimal(str(parsed.get("total_amount" if receipt else "amount")))
    except (InvalidOperation, ValueError):
        return None
    if not total.is_finite() or total <= 0:
        return None
    day = receipt_evidence._day_of(parsed)
    if day is None and task.created_at is not None and task.mail_import_id is None:
        day = task.created_at.astimezone(IST).date()
    stored = parsed.get(REFS) if isinstance(parsed.get(REFS), dict) else {}
    named = parsed.get("store_name") if receipt else parsed.get("merchant")
    return Node(
        id=task.id, kind="file" if receipt and not parsed.get("order_mail") else "mail", total=total, currency=parsed.get("currency"),
        day=day, shop=None if parsed.get("shop_unknown") else named, refs={k: frozenset(v) for k, v in stored.items()},
        rrn=parsed.get("rrn"), carried=frozenset(str(i) for i in parsed.get("receipt_task_ids") or []), token=parsed.get(TOKEN),
        apart=parsed.get(APART) is True,
    )


def _refs_of(n: Node) -> dict[str, frozenset[str]]:
    """Without a value that is only the total again ("Bill No: 308"): two purchases of one amount always share that."""
    total = re.escape(str(int(n.total)))
    return {k: frozenset(v for v in vs if not re.fullmatch(rf"(?:RS|INR)?{total}", v)) for k, vs in n.refs.items()}


def _shared_number(a: Node, b: Node, shop: bool) -> bool:
    ours, others = _refs_of(a), _refs_of(b)
    mine, theirs = (frozenset().union(*refs.values()) for refs in (ours, others))
    long = {v for v in mine & theirs if len(v) >= 6 and sum(c.isdigit() for c in v) >= 4}
    if long or (a.rrn and a.rrn == b.rrn):
        return True
    # A short one ("Bill No 42") says nothing unless it is the same shop's, and the same kind of number.
    return shop and any(ours[k] & others.get(k, frozenset()) for k in ours)


def relation(a: Node, b: Node) -> str:
    """same | likely | maybe | never | other (nothing says they belong together)."""
    from app.ai.transaction_matcher import same_shop  # noqa: PLC0415 - the matcher imports this module

    if a.apart or b.apart or abs(a.total - b.total) >= NEAR_AMOUNT or (a.currency and b.currency and a.currency != b.currency):
        return "never"
    if a.token and a.token == b.token:
        return "same"  # the owner said so
    if any(a.refs.get(k) and b.refs.get(k) and not a.refs[k] & b.refs[k] for k in ("order", "trip", "invoice")) or (
        a.rrn and b.rrn and a.rrn != b.rrn
    ):
        return "never"
    if str(b.id) in a.carried or str(a.id) in b.carried:
        return "same"
    if a.day is None or b.day is None or abs((a.day - b.day).days) > NEAR_DAYS:
        return "never"
    shop = same_shop(a.shop, b.shop)
    if _shared_number(a, b, shop):
        return "same"
    return ("likely" if a.kind != b.kind else "maybe") if shop else "other"


class _Sets:
    def __init__(self, ids: Iterable[uuid.UUID]) -> None:
        self.up = {i: i for i in ids}

    def find(self, i: uuid.UUID) -> uuid.UUID:
        while self.up[i] != i:
            self.up[i] = self.up[self.up[i]]
            i = self.up[i]
        return i

    def join(self, a: uuid.UUID, b: uuid.UUID) -> None:
        self.up[self.find(a)] = self.find(b)

    def groups(self, ids: Iterable[uuid.UUID]) -> list[list[uuid.UUID]]:
        out: dict[uuid.UUID, list[uuid.UUID]] = {}
        for i in ids:
            out.setdefault(self.find(i), []).append(i)
        return list(out.values())


@dataclass
class Grouping:
    sure: list[frozenset[uuid.UUID]]  # two or more documents of one purchase
    ask: list[frozenset[uuid.UUID]]  # may be one purchase: the owner says
    strong: list[frozenset[uuid.UUID]]  # the part of the sure ones a number or an attachment ties together

    def mates(self, i: uuid.UUID, where: str = "sure") -> frozenset[uuid.UUID]:
        return next((g - {i} for g in getattr(self, where) if i in g), frozenset())


def group(nodes: list[Node]) -> Grouping:
    by_id = {n.id: n for n in nodes}
    links: dict[tuple[uuid.UUID, uuid.UUID], str] = {}
    ordered = sorted(nodes, key=lambda n: (n.total, str(n.id)))
    for at, a in enumerate(ordered):  # only amounts less than Rs 1 apart can be one purchase
        for b in ordered[at + 1 :]:
            if b.total - a.total >= NEAR_AMOUNT:
                break
            if a.day is not None and b.day is not None and abs((a.day - b.day).days) > NEAR_DAYS and not (a.carried or b.carried or a.token):
                continue
            found = relation(a, b)
            if found in ("same", "likely", "maybe"):
                links[(a.id, b.id)] = found

    def related(a: uuid.UUID, b: uuid.UUID) -> str:
        return links.get((a, b)) or links.get((b, a)) or relation(by_id[a], by_id[b])

    def disagree(ids: list[uuid.UUID]) -> bool:
        return any(related(a, b) == "never" for at, a in enumerate(ids) for b in ids[at + 1 :])

    strong, loose = _Sets(by_id), _Sets(by_id)
    for (a, b), found in links.items():
        if found == "same":
            strong.join(a, b)
        if found != "maybe":
            loose.join(a, b)
    whole = _Sets(by_id)  # the final sure groups
    tied = [g for g in strong.groups(by_id) if len(g) > 1 and not disagree(g)]
    ties = {i: n for n, g in enumerate(tied) for i in g}

    def sure(ids: list[uuid.UUID]) -> bool:
        return not disagree(ids) and not any(
            by_id[a].kind == by_id[b].kind and (a not in ties or ties[a] != ties.get(b)) for at, a in enumerate(ids) for b in ids[at + 1 :]
        )

    for ids in loose.groups(by_id):
        if len(ids) > 1 and sure(ids):
            for other in ids[1:]:
                whole.join(ids[0], other)
    for ids in tied:
        for other in ids[1:]:
            whole.join(ids[0], other)
    settled = whole.groups(by_id)

    asks = _Sets(by_id)
    for ids in settled:
        for other in ids[1:]:
            asks.join(ids[0], other)
    for (a, b), found in links.items():
        # Two files with one total are a possible duplicate already, with their own card and question.
        if found == "likely" or (found == "maybe" and by_id[a].kind == "mail"):
            asks.join(a, b)
    kept = {frozenset(g) for g in settled}
    return Grouping(
        sure=[g for g in kept if len(g) > 1],
        ask=[frozenset(g) for g in asks.groups(by_id) if len(g) > 1 and frozenset(g) not in kept and not disagree(g)],
        strong=[frozenset(g) for g in tied],
    )


def _real_items(task: AITask) -> int:
    parsed = task.parsed_result or {}
    return 0 if parsed.get("order_mail") or task.type != "receipt" else len(parsed.get("items") or [])


def detail(task: AITask) -> tuple:
    """How much a document says about the purchase: its items first, then a file before a mail. The most detailed leads."""
    parsed = task.parsed_result or {}
    return (task.type == "receipt", _real_items(task), not parsed.get("order_mail"), bool(parsed.get("printed_time")), -_stamp(task), str(task.id))


def _stamp(task: AITask) -> float:
    return task.created_at.timestamp() if task.created_at is not None else 0.0


def contradicts(task: AITask, last_fours: tuple[str, ...], parsed: dict | None = None) -> bool:
    """The document says it was not paid from an account with these numbers (cash, another card)."""
    parsed = (task.parsed_result or {}) if parsed is None else parsed
    number = parsed.get("card_last_four") or (parsed.get("last_four") if task.type == "email" else None)
    return parsed.get("payment_method") == "cash" or bool(number and last_fours and number not in last_fours)


# ------------------------------------------------------------------ loading


def _amount():
    raw = case((AITask.type == "receipt", AITask.parsed_result["total_amount"].astext), else_=AITask.parsed_result["amount"].astext)
    return case((raw.op("~")(r"^[0-9]{1,13}(\.[0-9]+)?$"), cast(raw, Numeric(15, 2))), else_=None)


def waiting_where(user_id: uuid.UUID) -> list:
    """Documents of a purchase that still wait: no transaction of their own, not dismissed, not joined to another."""
    p = AITask.parsed_result
    reason = p["unlinked_reason"].astext
    return [
        AITask.user_id == user_id,
        AITask.status == "completed",
        AITask.linked_transaction_id.is_(None),
        p["dismissed"].as_boolean().is_not(True),
        ~func.coalesce(p.has_key(JOINED), False),
        or_(
            and_(
                AITask.type == "receipt", p["merge"]["merged"].as_boolean().is_not(True),
                or_(reason.is_not(None), p.has_key("merge")),
            ),
            and_(AITask.type == "email", AITask.matched_transaction_id.is_(None), reason.in_(MAIL_REASONS), p["type"].astext == "debit"),
        ),
    ]


def _near(nodes: list[Node]):
    """Anything a group of these could reach: a group spans less than Rs 1 and at most one day, so twice that is enough
    to see every document that could join it or disagree with it."""
    p = AITask.parsed_result
    day = func.coalesce(p["date"].astext, p["date_assumed"].astext)
    ids = [str(n.id) for n in nodes]
    carried = [uuid.UUID(i) for n in nodes for i in n.carried]
    around = []
    for n in nodes:
        where = [_amount() > n.total - 2 * NEAR_AMOUNT, _amount() < n.total + 2 * NEAR_AMOUNT]
        if n.day is not None:
            low, high = (n.day + timedelta(days=d * 2 * NEAR_DAYS) for d in (-1, 1))
            where.append(or_(day.is_(None), day.between(low.isoformat(), high.isoformat()), p.has_key(TOKEN)))
        around.append(and_(*where))
    return or_(*around, p["receipt_task_ids"].has_any(array(ids)), *([AITask.id.in_(carried)] if carried else []))


async def waiting_near(
    session: AsyncSession, user_id: uuid.UUID, nodes: list[Node], *, lock: bool = False, skip: Iterable[uuid.UUID | None] = ()
) -> list[AITask]:
    if not nodes:
        return []
    query = select(AITask).where(*waiting_where(user_id), _near(nodes)).order_by(AITask.created_at, AITask.id)
    if lock:  # fresh rows: another action may just have answered one
        query = query.with_for_update(skip_locked=True).execution_options(populate_existing=True)
    leave = {i for i in skip if i is not None}
    return [t for t in (await session.execute(query)).scalars() if t.id not in leave and node_of(t) is not None]


async def mates_of(
    session: AsyncSession, task: AITask, *, parsed: dict | None = None, lock: bool = False, skip: Iterable[uuid.UUID | None] = ()
) -> list[AITask]:
    """The other waiting documents of the purchase ``task`` is about (sure ones only)."""
    me = node_of(task, parsed)
    if me is None:
        return []
    others = await waiting_near(session, task.user_id, [me], lock=lock, skip=[*skip, task.id])
    mine = group([me, *(node_of(t) for t in others)]).mates(task.id)
    return [t for t in others if t.id in mine]


async def followers(session: AsyncSession, leaders: list[AITask], *, lock: bool = False) -> list[AITask]:
    """The documents already joined to these."""
    if not leaders:
        return []
    query = select(AITask).where(
        AITask.user_id == leaders[0].user_id, AITask.parsed_result[JOINED]["to"].astext.in_([str(t.id) for t in leaders])
    ).order_by(AITask.created_at, AITask.id)
    return list((await session.execute(query.with_for_update() if lock else query)).scalars())


# ------------------------------------------------------------------ a purchase that already has its transaction


@dataclass
class Placed:
    """Where a new document belongs among the ones paisa already has."""

    mates: list[AITask] = field(default_factory=list)  # still waiting, surely the same purchase
    leader: AITask | None = None  # merged or booked: this document is more evidence of it
    transaction: Transaction | None = None
    by_number: bool = False  # tied to it by a number or an attachment, not by the shop alone
    ask: Transaction | None = None  # a payment that already carries a document that may be about the same purchase
    mails: frozenset[uuid.UUID] = frozenset()  # every mail it may belong with: an invoice is no copy of the mail about it


async def place(session: AsyncSession, task: AITask, parsed: dict) -> Placed:
    """Find the purchase of a document that was just read (or is checked again). Reads only; the caller holds the user's lock."""
    me = node_of(task, parsed)
    if me is None or me.apart:
        return Placed()
    others = await waiting_near(session, task.user_id, [me], skip=[task.id])
    p = AITask.parsed_result
    rows = (
        await session.execute(
            select(AITask, Transaction).join(
                Transaction,
                or_(
                    and_(AITask.matched_transaction_id == Transaction.id, p["merge"]["merged"].as_boolean().is_(True)),
                    and_(AITask.linked_transaction_id == Transaction.id, Transaction.ai_source == "receipt", Transaction.ai_task_id == AITask.id),
                ),
            ).where(
                AITask.user_id == task.user_id, AITask.type == "receipt", AITask.status == "completed", AITask.id != task.id,
                Transaction.status != "discarded", Transaction.type == "expense", or_(_near([me]), _carries(me)),
            )
        )
    ).all()
    done = {leader.id: (leader, tx) for leader, tx in rows if node_of(leader) is not None}
    owner = {leader.id: leader.id for leader, _ in done.values()}
    more = []
    for f in await followers(session, [leader for leader, _ in done.values()]):
        if node_of(f) is not None and f.id != task.id:
            more.append(f)
            owner[f.id] = uuid.UUID(str(f.parsed_result[JOINED]["to"]))
    # The owner took one of them out of a group ("Separate"): what it was taken out of must never find its way back to it.
    alone = {owner[t.id] for t in [*(leader for leader, _ in done.values()), *more] if (t.parsed_result or {}).get(APART) is True}
    done = {i: pair for i, pair in done.items() if i not in alone}
    more = [f for f in more if owner[f.id] not in alone]
    nodes = [me, *(node_of(t) for t in others)]
    for t in [*(leader for leader, _ in done.values()), *more]:  # documents of one transaction are one purchase already
        n = node_of(t)
        nodes.append(Node(**{**n.__dict__, "token": f"{owner[t.id]}"}))
    found = group(nodes)
    mine = found.mates(task.id)
    out = Placed(mates=[t for t in others if t.id in mine])
    homes = {owner[i] for i in mine if i in owner}
    if len(homes) == 1:
        (home,) = homes
        out.leader, out.transaction = done[home]
        tied = found.mates(task.id, "strong")
        out.by_number = any(owner.get(i) == home for i in tied)
        if not out.by_number and not any(n.day == me.day for n in nodes if owner.get(n.id) == home):
            # Only the shop and the amount say so, and the day differs: yesterday's lunch and today's look the same.
            out.leader, out.transaction, out.ask = None, None, out.transaction
    elif not homes:
        homes = {owner[i] for i in found.mates(task.id, "ask") if i in owner}
        if len(homes) == 1:
            out.ask = done[homes.pop()][1]
    kinds = {n.id: n.kind for n in nodes}
    if kinds[task.id] == "file":
        out.mails = frozenset(i for i in mine | found.mates(task.id, "ask") if kinds[i] == "mail")
    return out


def _carries(me: Node):
    """A purchase one of whose followers is the mail that carried this file (the leader itself may read another day)."""
    follower = AITask.__table__.alias("carrier")
    p = follower.c.parsed_result
    return AITask.id.in_(
        select(cast(p[JOINED]["to"].astext, AITask.id.type)).where(
            follower.c.user_id == AITask.user_id, p.has_key(JOINED), p["receipt_task_ids"].has_any(array([str(me.id)]))
        )
    )


async def last_fours_of(session: AsyncSession, tx: Transaction) -> tuple[str, ...]:
    row = (
        await session.execute(select(Account.last_four_digits, Account.other_last_fours).where(Account.id == tx.source_account_id))
    ).one_or_none()
    return numbers.combine(*row) if row is not None else ()


async def join_settled(session: AsyncSession, task: AITask, parsed: dict, placed: Placed, *, free_payment: bool) -> bool:
    """The purchase already has its transaction: ``task`` becomes further evidence of it. Not when the document names another
    card or cash; and, when only the shop ties them, not while another payment of this amount is free (``free_payment``):
    that may be its own."""
    if placed.leader is None or (free_payment and not placed.by_number):
        return False
    if contradicts(task, await last_fours_of(session, placed.transaction), parsed):
        return False
    task.parsed_result = dict(parsed)
    own = placed.leader.linked_transaction_id is not None
    await join(session, placed.leader, placed.transaction, [task, *placed.mates], since="create" if own else "merge")
    return True


# ------------------------------------------------------------------ joining and undoing


_SET_ASIDE = ("unlinked_reason", "merge", "possible_duplicate_reason", "possible_duplicate_of", "possible_duplicate_task")


async def _attach(session: AsyncSession, task: AITask, tx: Transaction) -> None:
    """The document's evidence row sits on ``tx``. Always of kind ``receipt``: a mail that tells the story of a payment must
    never be taken for a second bank message about one."""
    task.matched_transaction_id = tx.id
    row = (
        await session.execute(
            select(TransactionEvidence).where(
                TransactionEvidence.task_id == task.id, TransactionEvidence.kind == "receipt", TransactionEvidence.link == "duplicate"
            ).limit(1)
        )
    ).scalars().first()
    if row is not None:
        row.transaction_id, row.account_id = tx.id, tx.source_account_id
        return
    parsed = task.parsed_result or {}
    if task.type == "email":
        node = node_of(task)
        if node is None or node.day is None:
            return
        parsed = {"total_amount": str(node.total), "date": node.day.isoformat(), "store_name": parsed.get("merchant"), "rrn": node.rrn}
    c = receipt_evidence.candidate_from_result(task, parsed, account_id=tx.source_account_id, currency=tx.currency)
    if c is not None:
        row = dup.evidence_row(c, tx.id, "duplicate")
        row.merge = dict(receipt_evidence.MERGE_MARK)
        session.add(row)


async def join(session: AsyncSession, leader: AITask, tx: Transaction, tasks: list[AITask], *, since: str) -> None:
    """``tasks`` become further evidence of the purchase ``leader`` brought to ``tx``. Flushes only."""
    for task in tasks:
        parsed = dict(task.parsed_result or {})
        previous = {k: parsed.pop(k) for k in _SET_ASIDE if k in parsed}
        parsed[JOINED] = {
            "to": str(leader.id), "since": since, "at": datetime.now(timezone.utc).isoformat(), "previous_reason": previous.get("unlinked_reason"),
        }
        task.parsed_result = parsed
        await _attach(session, task, tx)
    await session.flush()


async def follow(session: AsyncSession, leader: AITask, tx: Transaction) -> None:
    """Everything already joined to ``leader`` moves with it to ``tx``. Flushes only."""
    for task in await followers(session, [leader], lock=True):
        await _attach(session, task, tx)
    await session.flush()


async def adopt(
    session: AsyncSession, leader: AITask, tx: Transaction, *, since: str, types: tuple[str, ...] = ("receipt", "email")
) -> int:
    """``leader`` was just merged into (or booked as) ``tx``: whatever already follows it moves along, and the waiting
    documents of the same purchase join it. The one place where a group acts as one. Flushes only."""
    await follow(session, leader, tx)
    mates = await mates_of(session, leader, lock=True, skip=[tx.ai_task_id])
    mates = [t for t in mates if t.type in types]
    await join(session, leader, tx, mates, since=since)
    return len(mates)


async def release(session: AsyncSession, leader: AITask, restored: Transaction | None) -> None:
    """The merge of ``leader`` was undone. What joined it through that merge waits again; what followed its own
    transaction (``restored``) goes back there."""
    for task in await followers(session, [leader], lock=True):
        joined = (task.parsed_result or {})[JOINED]
        if restored is not None and joined.get("since") == "create":
            await _attach(session, task, restored)
            continue
        await _wait_again(session, task, quiet=False)
    await session.flush()


async def _wait_again(session: AsyncSession, task: AITask, *, quiet: bool) -> None:
    """``task`` is no longer joined to anything and waits in Review. ``quiet``: it may still merge by itself."""
    for row in (
        await session.execute(
            select(TransactionEvidence).where(
                TransactionEvidence.task_id == task.id, TransactionEvidence.kind == "receipt", TransactionEvidence.link == "duplicate"
            )
        )
    ).scalars():
        await session.delete(row)
    parsed = {k: v for k, v in task.parsed_result.items() if k != JOINED}
    reason = task.parsed_result[JOINED].get("previous_reason")
    if task.type == "receipt":
        if not quiet:
            parsed["merge"] = {"merged": False, "unmerged_at": datetime.now(timezone.utc).isoformat()}
        reason = "awaiting_payment" if parsed.get("order_mail") else reason or "unmerged" if quiet else "unmerged"
    parsed["unlinked_reason"] = reason or "no_account_match"
    task.parsed_result = parsed
    task.matched_transaction_id = None


async def let_go(session: AsyncSession, tx: Transaction) -> None:
    """``tx`` is about to be deleted: what joined its purchase waits in Review again, as the receipt merged into it does. One
    that joined a transaction booked by hand may merge by itself again, like the document that booked it. Flushes only."""
    tasks = (
        await session.execute(
            select(AITask).where(
                AITask.user_id == tx.user_id, AITask.matched_transaction_id == tx.id, AITask.parsed_result.has_key(JOINED)
            ).with_for_update()
        )
    ).scalars().all()
    for task in tasks:
        await _wait_again(session, task, quiet=task.parsed_result[JOINED].get("since") == "create")
    await session.flush()


# ------------------------------------------------------------------ the cards Review shows


@dataclass
class Card:
    leader: AITask
    others: list[AITask]
    sure: bool


def cards(tasks: list[AITask], counted) -> list[Card]:
    """The groups among waiting tasks, each led by the one Review shows: a possible match first (it has an answer to give),
    then one that needs the owner (``counted``), then the one with the most detail."""
    nodes = [n for t in tasks if t.linked_transaction_id is None and (n := node_of(t)) is not None]
    by_id = {t.id: t for t in tasks}
    found = group(nodes)
    asked = frozenset().union(*found.ask) if found.ask else frozenset()
    out = []
    for ids, sure in [*((g, True) for g in found.sure if not g & asked), *((g, False) for g in found.ask)]:
        members = sorted((by_id[i] for i in ids), key=lambda t: (t.matched_transaction_id is not None, counted(t), detail(t)), reverse=True)
        out.append(Card(members[0], members[1:], sure))
    return out


def untie(tasks: list[AITask], rivals: set[uuid.UUID]) -> None:
    """Possible matches that were a tie only with each other ("more than one receipt fits") are one purchase now.
    ``rivals``: every task that waits beside the same transactions."""
    ids = {t.id for t in tasks}
    if rivals - ids:
        return
    for t in tasks:
        merge = (t.parsed_result or {}).get("merge") or {}
        if merge.get("tie") and merge.get("reverse"):
            t.parsed_result = {**t.parsed_result, "merge": {**merge, "tie": False, "candidate_ids": [], "why": "the receipt and its mails fit one payment"}}
