"""Receipt <-> bank transaction matching (R6) and merge bookkeeping (R7). Phase 22.19 loosened it.

A receipt and a bank transaction can match when the amounts are close and the Indian days are near; Review decides
anything that is not obvious.

- amount band: the bank amount is within ``max(Rs 10, 5% of the receipt total)`` of the receipt total, and the Indian
  days are at most 2 apart. Outside either: no match at all.
- auto-merge (obvious) needs exactly one obvious candidate (see below) with no splits, and one of:
  - the receipt's reference (read from its text by regex) equals a reference the bank transaction carries (the same
    payment cannot be two purchases), whatever the amount, day and time say, inside the band above; or
  - an amount equal or off by rounding only (``|difference| < Rs 1``), on the SAME Indian day, a printed time and a
    bank time, the print from 60 minutes before to 5 minutes after the bank time, and nothing in the payment line
    contradicting it (cash, another card).
- everything else inside the band is a "possible match": the user decides in Review. That is any other amount
  difference (Rs 1 or more), another day, no printed time, no bank time, a print outside the 60/5-minute window, cash,
  another card, a tie, or a split-bearing target. There is NO time veto: delayed mail makes arrival times
  unreliable, so a big time gap only keeps it out of auto.
- "exactly one candidate" means one OBVIOUS candidate: auto is blocked only by another candidate on the receipt's Indian
  day that is off by rounding at most (``|difference| < Rs 1``), or by a second holder of the receipt's reference. Other
  candidates in the band (another day, Rs 1 or more off) do not block it; when auto is not possible they are listed
  with the chosen one as a "tie" for Review.
- a receipt whose date disagrees with the bank by MORE than 2 days is normally no match. One exception, for a date that
  was misread or misprinted: the same amount (``|difference| < Rs 1``) at a shop with the same name (or the same
  reference), paid around the day paisa received the receipt. That is only ever a possible match ("date_disagrees"),
  only when nothing matches by date, never for imported mail or order mails, and never part of "Merge all".
- ranking among several candidates: exact amount first, then the smallest amount difference, then nearness in time,
  then nearness in day.

When the amounts differ, the bank transaction's amount stays (it is what was paid) and the difference becomes a
"Tax/fees/rounding" component (positive or negative, in the category of the largest line). Merge is reversible without
a schema change: the receipt's ``ai_tasks`` row is the merge record (``parsed_result["merge"]``) and
``unmerge_receipt`` restores the target exactly from it.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date as Date, datetime, time, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from sqlalchemy import and_, delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import numbers
from app.ai import receipt_evidence
from app.ai.categorizer import DEFAULT_CATEGORY_PATH
from app.ai.merchant_rules import normalise_merchant
from app.ai.parsing import IST
from app.categories.kinds import category_kind
from app.models import Account, AITask, Category, Split, Tag, Transaction, TransactionComponent, TransactionEvidence, TransactionTag

TWO_DP = Decimal("0.01")
DAY_TOLERANCE = 2  # a possible match may be up to 2 Indian days away; auto needs the same day
AUTO_BEFORE = timedelta(minutes=60)  # the print may be this long before the bank time ...
AUTO_AFTER = timedelta(minutes=5)  # ... and this long after it
ROUNDING = Decimal("1")  # auto accepts a difference below this (a COD order paid to the nearest rupee)
BAND_ABS = Decimal("10")  # a possible match: within max(BAND_ABS, BAND_PCT of the receipt total)
BAND_PCT = Decimal("0.05")
SCORE_AUTO = Decimal("0.99")  # stored as the task's confidence and in the merge record
SCORE_POTENTIAL = Decimal("0.90")
BALANCING_DESCRIPTION = "Tax/fees/rounding"
TIMED = ("minute", "second")
DATE_DISAGREES = "date_disagrees"  # the one rule that looks past the receipt's date (see the module text)
SEEN_AFTER = timedelta(days=7)  # a receipt reaches paisa at most this long after its payment ...
SEEN_BEFORE = timedelta(days=DAY_TOLERANCE)  # ... or this long before the bank's own day
# Words that say what a shop is, not which one: two shops sharing only these are not the same shop.
_SHOP_WORDS = frozenset(
    "the and of new shri shree sri store stores shop mart medical medicals medico medicos pharmacy chemist chemists druggist "
    "druggists restaurant hotel cafe bakery sweets trader traders trading enterprise enterprises agency agencies super market "
    "supermarket bazaar general provision provisions kirana fuel petrol pump station service services retail hospital clinic "
    "health care hall city food foods court canteen mess kitchen dairy juice tea stall center centre house corner point plaza "
    "mall complex company co pvt ltd private limited india indian online sons bros brothers dr mr mrs ms".split()
)
# Words a bank or a receipt adds around a name: they say nothing about the shop at all.
_NOISE_WORDS = frozenset("upi vpa pos card payment payments pay paid to purchase receipt bill tax invoice order".split())


class MergeConflict(Exception):
    """The target cannot be merged into / unmerged (Phase 7 maps this to 409)."""


# ------------------------------------------------------------------ the decision


def _q(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, ROUND_HALF_UP)


def _utc_date(value: datetime) -> Date:
    """The Indian calendar day of a transaction moment (the name stays: callers predate the IST fix). A bare date
    stored at 00:00 UTC is 05:30 IST the same day, a day-only date is noon IST, and a bank's real time lands on
    the day the bank printed."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).date()


@dataclass(frozen=True)
class ReceiptFacts:
    """What a receipt says, as the matcher needs it. ``printed_at`` only when the receipt printed a time AND a date."""

    total: Decimal
    day: Date
    printed_at: datetime | None = None  # aware, minute precision
    method: str | None = None  # card | upi | cash | unknown
    last_four: str | None = None
    rrn: str | None = None
    store: str | None = None
    seen_on: Date | None = None  # the Indian day paisa received it; None: its date is never looked past
    day_assumed: bool = False  # no date was read: ``day`` is the day it was added


def seen_day(task: AITask) -> Date | None:
    """The Indian day a receipt reached paisa, when that says something about the day of the purchase: an upload or a
    live mail's attachment. Not for an order mail (its date is the message's own), an imported mailbox (years at once) or
    a date the owner corrected."""
    parsed = task.parsed_result or {}
    if task.created_at is None or task.mail_import_id is not None or parsed.get("order_mail") or parsed.get("date_confirmed"):
        return None
    return _utc_date(task.created_at)


def same_shop(a: str | None, b: str | None) -> bool:
    """Two names for one shop: they share a word that names THIS shop, and one name holds all of the other, or they are
    named by the same words, or one's naming words (two at least) are all in the other. "Ram Medicals" is "UPI RAM
    MEDICALS" and "Ram Medical Store", never "Shyam Medicals" or "Ram Kumar"; two "Medical Store" name no shop."""
    x, y = (set(normalise_merchant(n).split()) - _NOISE_WORDS for n in (a, b))
    mine, theirs = ({w for w in words - _SHOP_WORDS if len(w) > 1 and not w.isdigit()} for words in (x, y))
    shared = mine & theirs
    if not shared:
        return False
    return x <= y or y <= x or mine == theirs or (len(shared) > 1 and (mine <= theirs or theirs <= mine))


def facts_from_result(parsed: dict, total: Decimal, day: Date, seen_on: Date | None = None) -> ReceiptFacts:
    """The facts of a receipt task, from what it stored. ``seen_on`` (see ``seen_day``) allows the date_disagrees rule."""
    printed = None if parsed.get("date_assumed") else receipt_evidence.printed_time_of(parsed)
    return ReceiptFacts(
        total=Decimal(total),
        day=day,
        printed_at=None if printed is None else datetime.combine(day, printed, tzinfo=IST),
        method=parsed.get("payment_method"),
        last_four=parsed.get("card_last_four"),
        rrn=parsed.get("rrn"),
        store=parsed.get("store_name"),
        seen_on=seen_on,
        day_assumed=bool(parsed.get("date_assumed")),
    )


@dataclass(frozen=True)
class MatchCandidate:
    transaction_id: uuid.UUID
    total_amount: Decimal
    date: datetime
    has_splits: bool
    time_precision: str = "day"
    last_fours: tuple[str, ...] = ()  # every last four of the transaction's account
    rrns: frozenset[str] = frozenset()  # references on the transaction's bank evidence
    name: str | None = None  # its description


@dataclass(frozen=True)
class Verdict:
    level: str  # "auto" | "potential"
    code: str  # same_reference | time_window | no_printed_time | no_bank_time | time_outside_window | other_day | cash | other_card | date_disagrees
    why: str
    gap: timedelta | None  # receipt print minus bank time, when both are timed
    by_reference: bool = False
    diff: Decimal = Decimal("0")  # bank amount minus receipt total (positive: paid more than the receipt says)
    day_gap: int = 0  # bank day minus receipt day


@dataclass
class MatchDecision:
    action: str  # "auto_merge" | "potential" | "none"
    candidate: MatchCandidate | None = None
    score: Decimal | None = None
    tied_ids: list[uuid.UUID] = field(default_factory=list)
    code: str | None = None
    why: str | None = None
    diff: Decimal = Decimal("0")  # of the chosen candidate: paid minus receipt total
    day_gap: int = 0  # of the chosen candidate: bank day minus receipt day
    date_disagrees: bool = False  # matched by the date_disagrees rule (a tie of such matches has the code "tie")


def amount_band(total: Decimal) -> Decimal:
    """How far a bank amount may be from a receipt total and still be a possible match."""
    return max(BAND_ABS, _q(Decimal(total)) * BAND_PCT)


def _date_disagrees(f: ReceiptFacts, c: MatchCandidate, diff: Decimal, day_gap: int) -> Verdict | None:
    """The days are too far apart to match. Possible all the same when everything else says it is this payment."""
    paid = _utc_date(c.date)
    if f.seen_on is None or abs(diff) >= ROUNDING or not f.seen_on - SEEN_AFTER <= paid <= f.seen_on + SEEN_BEFORE:
        return None
    if not f.day_assumed and f.seen_on - SEEN_AFTER <= f.day <= f.seen_on and paid < f.day:
        return None  # a likely date was read, and this was paid before it: an earlier purchase at the same shop
    if f.method == "cash" or (f.last_four and c.last_fours and f.last_four not in c.last_fours):
        return None
    if not (f.rrn and f.rrn in c.rrns) and not same_shop(f.store, c.name):
        return None
    why = "the shop and the amount are the same, but the date read from the receipt is not the day of the payment"
    return Verdict("potential", DATE_DISAGREES, why, None, False, diff, day_gap)


def judge(f: ReceiptFacts, c: MatchCandidate) -> Verdict | None:
    """One receipt against one bank transaction: auto, potential, or None (no match)."""
    diff = _q(Decimal(c.total_amount)) - _q(f.total)
    day_gap = (_utc_date(c.date) - f.day).days
    if abs(diff) > amount_band(f.total):
        return None
    if abs(day_gap) > DAY_TOLERANCE:
        return _date_disagrees(f, c, diff, day_gap)
    timed = f.printed_at is not None and c.time_precision in TIMED
    gap = f.printed_at - c.date if timed else None

    def verdict(level: str, code: str, why: str, by_reference: bool = False) -> Verdict:
        return Verdict(level, code, why, gap, by_reference, diff, day_gap)

    if f.rrn and f.rrn in c.rrns:
        return verdict("auto", "same_reference", f"the receipt and the bank share the reference {f.rrn[:4]}...{f.rrn[-3:]}", True)
    if f.method == "cash":
        return verdict("potential", "cash", "the receipt says it was paid in cash")
    if f.last_four and c.last_fours and f.last_four not in c.last_fours:
        return verdict("potential", "other_card", f"the receipt shows a card ending {f.last_four}, the bank account ends {c.last_fours[0]}")
    if f.printed_at is None:
        return verdict("potential", "no_printed_time", "the receipt prints no time")
    if c.time_precision not in TIMED:
        return verdict("potential", "no_bank_time", "the bank transaction has no time of day")
    if not -AUTO_BEFORE <= gap <= AUTO_AFTER:
        return verdict("potential", "time_outside_window", "the printed time is not within an hour before or 5 minutes after the payment")
    if day_gap != 0:
        return verdict("potential", "other_day", "the receipt and the payment are on different days")
    if abs(diff) >= ROUNDING:
        return verdict("potential", "amount_differs", "the amount differs by more than rounding")
    return verdict("auto", "time_window", "same amount (to rounding), day and a printed time just before the payment")


def decide(facts: ReceiptFacts, candidates: list[MatchCandidate]) -> MatchDecision:
    """Pick the outcome from the judged candidates. Auto needs the chosen one to be the only OBVIOUS candidate: another
    on the receipt's Indian day within rounding (< Rs 1) blocks it, other band candidates do not (they are listed for
    Review only when auto is not possible). A split-bearing candidate never auto-merges (splits FK its components); one
    candidate holding the receipt's own reference merges whatever else fits, because that reference names the payment."""
    judged = []
    for c in candidates:
        v = judge(facts, c)
        if v is not None:
            judged.append((c, v))
    if not judged:
        return MatchDecision("none")
    # A payment near the receipt's own date always wins over one that only fits if that date is wrong.
    judged = [(c, v) for c, v in judged if v.code != DATE_DISAGREES] or judged
    by_reference = [(c, v) for c, v in judged if v.by_reference]
    if len(by_reference) == 1 and not by_reference[0][0].has_splits:
        c, v = by_reference[0]
        return MatchDecision("auto_merge", c, SCORE_AUTO, code=v.code, why=v.why, diff=v.diff, day_gap=v.day_gap)
    pool = by_reference if by_reference else judged

    # Nearness in days is to the receipt's date, or to the day it was received when that date is in doubt.
    date_disagrees = pool[0][1].code == DATE_DISAGREES
    f_day = facts.seen_on if date_disagrees else facts.day

    def nearness(pair):
        # The exact amount first, then the smallest difference, then nearness in time, then in day.
        c, v = pair
        days = abs((_utc_date(c.date) - f_day).days)
        return (v.diff != 0, abs(v.diff), abs(v.gap) if v.gap is not None else timedelta.max, days, str(c.transaction_id))

    pool = sorted(pool, key=nearness)
    chosen, verdict = pool[0]
    tie = len(judged) > 1
    # Only an "obvious-competing" candidate blocks auto: another one on the receipt's Indian day, off by rounding at most.
    # Others in the band (another day, Rs 1 or more off) stay listed for information. Several holders of the receipt's
    # reference are never resolved here (the reference rule needs exactly one).
    competing = [c for c, v in judged if c is not chosen and v.day_gap == 0 and abs(v.diff) < ROUNDING]
    blocked = bool(by_reference) or bool(competing)
    if verdict.level == "auto" and not blocked and not chosen.has_splits:
        return MatchDecision("auto_merge", chosen, SCORE_AUTO, code=verdict.code, why=verdict.why, diff=verdict.diff, day_gap=verdict.day_gap)
    code, why = verdict.code, verdict.why
    if tie:  # auto was blocked, or the chosen one was only possible anyway: the owner sees every candidate
        code, why = "tie", "more than one transaction fits"
    elif chosen.has_splits:
        code, why = "has_splits", "the transaction has splits"
    return MatchDecision(
        "potential", chosen, SCORE_POTENTIAL, [c.transaction_id for c, _ in pool] if tie else [], code=code, why=why,
        diff=verdict.diff, day_gap=verdict.day_gap, date_disagrees=date_disagrees,
    )


def potential_record(decision: MatchDecision) -> dict:
    """``parsed_result["merge"]`` of a possible match: what the Review card shows."""
    return {
        "merged": False,
        "score": str(SCORE_POTENTIAL),
        "tie": bool(decision.tied_ids),
        "candidate_ids": [str(i) for i in decision.tied_ids],
        "has_splits": decision.candidate.has_splits,
        "why_code": decision.code,
        "why": decision.why,
        "diff": str(decision.diff),
        "day_gap": decision.day_gap,
        **({"date_disagrees": True} if decision.date_disagrees else {}),  # a payment near its own date may still replace it
    }


def only_possible(decision: MatchDecision, code: str, why: str) -> MatchDecision:
    """The same match, left for the owner."""
    return MatchDecision(
        "potential", decision.candidate, SCORE_POTENTIAL, decision.tied_ids, code=code, why=why, diff=decision.diff,
        day_gap=decision.day_gap, date_disagrees=decision.date_disagrees,
    )


def for_group(decision: MatchDecision, task: AITask, mates: list[AITask], candidates: list[MatchCandidate]) -> MatchDecision:
    """``task`` was just read and other waiting documents are the same purchase (Phase 22.27). The one with the most detail
    speaks for them: any other is at most a possible match. Nor does it merge on its own when another one says cash or
    another card, waits beside a payment, or was taken off one."""
    from app.ai import purchase  # noqa: PLC0415 - it imports this module

    if mates and decision.action == "auto_merge":
        if any(purchase.detail(m) > purchase.detail(task) for m in mates):
            return only_possible(decision, "group_waits", "another document of this purchase says more about it")
        chosen = next((c for c in candidates if c.transaction_id == decision.candidate.transaction_id), decision.candidate)
        if any(purchase.contradicts(m, chosen.last_fours) for m in mates):
            return only_possible(decision, "other_card", "another document of this purchase shows cash or another card")
        if any("merge" in (m.parsed_result or {}) or (m.parsed_result or {}).get("possible_duplicate_reason") for m in mates):
            return only_possible(decision, "group_waits", "another document of this purchase waits for your answer")
    return decision


def same_purchase_record(total: Decimal, day: Date, target: Transaction) -> dict:
    """``parsed_result["merge"]`` of a document that may be about a purchase whose payment already carries another one. The
    payment of its own, when it arrives, replaces it (``reverse_link._is_standing``)."""
    return {
        "merged": False, "score": str(SCORE_POTENTIAL), "tie": False, "candidate_ids": [], "has_splits": False,
        "why_code": "same_purchase", "why": "a mail or receipt like this one is already on that payment", "same_purchase": True,
        "diff": str(_q(Decimal(target.total_amount)) - _q(total)), "day_gap": (_utc_date(target.date) - day).days,
    }


async def bank_references(session: AsyncSession, tx_ids: list[uuid.UUID]) -> dict[uuid.UUID, frozenset[str]]:
    """The UPI references the bank evidence of each transaction carries (never a receipt's own)."""
    if not tx_ids:
        return {}
    out: dict[uuid.UUID, set[str]] = {}
    rows = await session.execute(
        select(TransactionEvidence.transaction_id, TransactionEvidence.rrn).where(
            TransactionEvidence.transaction_id.in_(tx_ids),
            TransactionEvidence.kind != "receipt",
            TransactionEvidence.separated.is_(False),
            TransactionEvidence.rrn.is_not(None),
        )
    )
    for tx_id, rrn in rows:
        out.setdefault(tx_id, set()).add(rrn)
    return {k: frozenset(v) for k, v in out.items()}


async def find_candidates(
    session: AsyncSession,
    user_id: uuid.UUID,
    receipt_total: Decimal,
    receipt_date: Date,
    *,
    currency: str | None = None,
    account_id: uuid.UUID | None = None,
    seen_on: Date | None = None,
) -> list[MatchCandidate]:
    """The single candidate query: the user's expenses within the amount band of the receipt total, up to 2 Indian
    days from the receipt's day, not already carrying a receipt and not paisa's own cash rollup line. When none is there
    and ``seen_on`` is given, the same query once more around the day the receipt was received (``judge`` then asks for
    the same amount and shop)."""
    start = datetime.combine(receipt_date - timedelta(days=DAY_TOLERANCE), time.min, tzinfo=IST)
    end = datetime.combine(receipt_date + timedelta(days=DAY_TOLERANCE + 1), time.min, tzinfo=IST)
    found = await _candidates_between(session, user_id, receipt_total, start, end, currency, account_id)
    if found or seen_on is None:
        return found
    start = datetime.combine(seen_on - SEEN_AFTER, time.min, tzinfo=IST)
    end = datetime.combine(seen_on + SEEN_BEFORE + timedelta(days=1), time.min, tzinfo=IST)
    return await _candidates_between(session, user_id, receipt_total, start, end, currency, account_id)


async def _candidates_between(
    session: AsyncSession, user_id: uuid.UUID, receipt_total: Decimal, start: datetime, end: datetime,
    currency: str | None, account_id: uuid.UUID | None,
) -> list[MatchCandidate]:
    merged_elsewhere = exists().where(
        and_(
            AITask.type == "receipt",
            AITask.matched_transaction_id == Transaction.id,
            AITask.parsed_result["merge"]["merged"].as_boolean().is_(True),
        )
    )
    has_splits = exists().where(Split.transaction_id == Transaction.id)
    stmt = (
        select(Transaction.id, Transaction.total_amount, Transaction.date, has_splits, Transaction.time_precision, Account.last_four_digits, Account.other_last_fours, Transaction.description)
        .join(Account, Account.id == Transaction.source_account_id, isouter=True)
        .where(
            Transaction.user_id == user_id,
            Transaction.type == "expense",
            Transaction.status.in_(("confirmed", "pending_review")),
            Transaction.ai_source != "receipt",  # created from a receipt: already carries its items
            Transaction.pair_snapshot["cash_rollup"].is_(None),  # the month's Cash line is paisa's own (Phase 22.9)
            Transaction.total_amount >= _q(Decimal(receipt_total)) - amount_band(receipt_total),
            Transaction.total_amount <= _q(Decimal(receipt_total)) + amount_band(receipt_total),
            Transaction.date >= start,
            Transaction.date < end,
            ~merged_elsewhere,
        )
    )
    if currency:
        stmt = stmt.where(Transaction.currency == currency)
    if account_id is not None:
        stmt = stmt.where(Transaction.source_account_id == account_id)
    rows = (await session.execute(stmt)).all()
    refs = await bank_references(session, [r[0] for r in rows])
    return [
        MatchCandidate(r[0], Decimal(r[1]), r[2], bool(r[3]), r[4], numbers.combine(r[5], r[6]), refs.get(r[0], frozenset()), r[7])
        for r in rows
    ]


# ------------------------------------------------------------------ component math


def build_components(items: list[tuple[uuid.UUID, Decimal, str | None]], total: Decimal, fallback_category_id: uuid.UUID):
    """Return [(category_id, amount, description)] summing EXACTLY to ``total``.

    Below total: a balancing "Tax/fees/rounding" component is added. Above:
    items scale down proportionally (Decimal, rounded down) and the last item
    absorbs the remainder. All amounts > 0.
    """
    total = _q(Decimal(total))
    items = [(cid, _q(Decimal(a)), d) for cid, a, d in items if _q(Decimal(a)) > 0]
    gross = sum((a for _, a, _ in items), Decimal("0"))
    if not items:
        return [(fallback_category_id, total, BALANCING_DESCRIPTION)]
    if gross == total:
        return list(items)
    if gross < total:
        return [*items, (fallback_category_id, total - gross, BALANCING_DESCRIPTION)]
    scaled = [(cid, (a * total / gross).quantize(TWO_DP, ROUND_DOWN), d) for cid, a, d in items[:-1]]
    cid, _, d = items[-1]
    last = total - sum((a for _, a, _ in scaled), Decimal("0"))
    result = [*scaled, (cid, last, d)]
    return [c for c in result if c[1] > 0]  # tiny items can scale to 0.00; the sum is unchanged


# ------------------------------------------------------------------ merge / unmerge


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _receipt_total(parsed: dict) -> Decimal | None:
    try:
        total = Decimal(str(parsed["total_amount"]))
    except (KeyError, ArithmeticError, ValueError):
        return None
    return _q(total) if total > 0 else None


async def merge_receipt_into(
    session: AsyncSession,
    task: AITask,
    target: Transaction,
    *,
    auto: bool = False,
    score: Decimal | None = None,
    fallback_category_id: uuid.UUID | None = None,
    items: list[dict] | None = None,
) -> dict:
    """Replace ``target``'s components with the receipt's categorized items.

    Reads ``task.parsed_result["items"]`` ([{description, category_id, amount}]).
    ``target.total_amount`` (the bank amount) is never changed. Flushes only;
    the caller commits (atomically with the task). ``auto`` also sets the target
    ``confirmed``. Writes the merge record into ``task.parsed_result["merge"]``
    and sets ``task.matched_transaction_id``. ``fallback_category_id`` (default: the
    user's expenses/miscellaneous/other leaf) holds the balancing component. Raises MergeConflict if the target
    has splits, is not a live expense of the task's user, or already carries a
    receipt. The other waiting documents of the same purchase (Phase 22.27) join as further evidence.
    """
    from app.ai import purchase  # noqa: PLC0415 - it imports this module

    await session.refresh(target, with_for_update=True)
    if target.user_id != task.user_id or target.type != "expense" or target.status == "discarded":
        raise MergeConflict("Target is not a mergeable expense")
    edited = target.updated_at > target.created_at  # read now: a flush below expires the server-set updated_at
    has_splits = (await session.execute(select(exists().where(Split.transaction_id == target.id)))).scalar_one()
    if has_splits:
        raise MergeConflict("Transaction has splits and cannot be merged")
    other = await session.execute(
        select(AITask.id).where(
            AITask.type == "receipt",
            AITask.matched_transaction_id == target.id,
            AITask.id != task.id,
            AITask.parsed_result["merge"]["merged"].as_boolean().is_(True),
        )
    )
    if other.first() is not None:
        raise MergeConflict("Transaction already carries a receipt")

    if fallback_category_id is None:
        fallback_category_id = (
            await session.execute(
                select(Category.id).where(
                    Category.user_id == task.user_id, Category.path == DEFAULT_CATEGORY_PATH, Category.is_leaf.is_(True)
                )
            )
        ).scalar_one()
    parsed = dict(task.parsed_result or {})
    # ``items`` overrides the parsed items (Phase 17.3: the receipt's own, possibly edited, components).
    raw_items = items if items is not None else parsed.get("items", [])
    wanted = set()
    for i in raw_items:
        try:
            wanted.add(uuid.UUID(str(i.get("category_id"))))
        except ValueError:
            pass
    valid = {
        cid
        for cid, path in (
            await session.execute(
                select(Category.id, Category.path).where(
                    Category.id.in_(wanted), Category.user_id == task.user_id, Category.is_leaf.is_(True)
                )
            )
        ).all()
        if category_kind(path) == "expense"  # the target is an expense (K3)
    }

    def _category(raw) -> uuid.UUID:
        try:
            cid = uuid.UUID(str(raw))
        except ValueError:
            return fallback_category_id
        return cid if cid in valid else fallback_category_id

    items = [(_category(i.get("category_id")), Decimal(i["amount"]), i.get("description")) for i in raw_items]
    target_total = _q(Decimal(target.total_amount))
    receipt_total = _receipt_total(parsed)
    if receipt_total is not None and receipt_total != target_total and abs(target_total - receipt_total) <= amount_band(receipt_total):
        # Paid a little more or less than the receipt says (rounding, a COD driver): the receipt's own lines add up
        # to ITS total, and the difference is one more line in the category of the largest one (Phase 22.19).
        new_components = build_components(items, receipt_total, fallback_category_id)
        largest = max(new_components, key=lambda c: c[1])[0]
        new_components = [*new_components, (largest, target_total - receipt_total, BALANCING_DESCRIPTION)]
    else:
        new_components = build_components(items, target_total, fallback_category_id)

    old = (
        await session.execute(select(TransactionComponent).where(TransactionComponent.transaction_id == target.id))
    ).scalars().all()
    previous = [
        {"category_id": None if c.category_id is None else str(c.category_id), "amount": str(c.amount), "description": c.description}
        for c in old
    ]
    previous_status = target.status
    previous_category_source = target.category_source
    await session.execute(delete(TransactionComponent).where(TransactionComponent.transaction_id == target.id))
    added = []
    for category_id, amount, description in new_components:
        row = TransactionComponent(
            transaction_id=target.id, category_id=category_id, amount=amount, description=description[:255] if description else None
        )
        session.add(row)
        added.append(row)
    target.category_source = "receipt"  # the receipt's own items now decide the categories
    renamed: dict = {}
    if parsed.get("order_mail") and parsed.get("store_name"):
        # An order mail names the merchant (Phase 22.21): it replaces the bank's words ("UPI-..." or a VPA) but never a
        # description the owner wrote. Undo gives the old words back while nobody has changed them since.
        from app.ai import order_mail  # noqa: PLC0415 - it imports this module

        store = str(parsed["store_name"])[:500]
        if target.description != store and order_mail.describes_bank_words(
            target, await order_mail.source_merchant_known(session, target), edited=edited
        ):
            renamed = {"previous_description": target.description, "description_after": store}
            target.description = store
    if auto:
        target.status = "confirmed"
    await session.flush()

    record = {
        **renamed,
        "merged": True,
        "auto": auto,
        "merged_at": _iso_now(),
        "previous_components": previous,
        "previous_status": previous_status,
        "previous_category_source": previous_category_source,
        "status_after": target.status,
        "added_component_ids": [str(r.id) for r in added],
    }
    if score is not None:
        record["score"] = str(score)
    parsed["merge"] = record
    task.parsed_result = parsed
    task.matched_transaction_id = target.id
    await session.flush()
    # The receipt is evidence of the bank transaction now (its own transaction's evidence moves here too).
    await receipt_evidence.attach_to_bank(session, task, target)
    await purchase.adopt(session, task, target, since="merge")
    return record


async def snapshot_transaction(session: AsyncSession, tx: Transaction) -> dict:
    """Everything needed to make a receipt's own transaction exist again (Phase 17.3 undo of a reverse merge)."""
    comps = (
        await session.execute(
            select(TransactionComponent).where(TransactionComponent.transaction_id == tx.id).order_by(TransactionComponent.id)
        )
    ).scalars().all()
    tags = (await session.execute(select(TransactionTag.tag_id).where(TransactionTag.transaction_id == tx.id))).scalars().all()
    return {
        "components": [
            {"category_id": None if c.category_id is None else str(c.category_id), "amount": str(c.amount), "description": c.description}
            for c in comps
        ],
        "tag_ids": [str(t) for t in tags],
        "notes": tx.notes,
        "status": tx.status,
        "date": tx.date.isoformat(),
        "description": tx.description,
        "total_amount": str(tx.total_amount),
        "currency": tx.currency,
        "exchange_rate": str(tx.exchange_rate),
        "type": tx.type,
        "source_account_id": None if tx.source_account_id is None else str(tx.source_account_id),
        "ai_confidence": None if tx.ai_confidence is None else str(tx.ai_confidence),
        "time_precision": tx.time_precision,
        "time_source": tx.time_source,
        "category_source": tx.category_source,
    }


async def _restore_own_transaction(session: AsyncSession, task: AITask, snap: dict) -> Transaction | None:
    """Recreate the receipt's own transaction from ``snap`` (new id). None when its account is gone,
    inactive or in another currency: create_transaction would refuse those too."""
    account_id = uuid.UUID(snap["source_account_id"]) if snap.get("source_account_id") else None
    if account_id is None or (
        await session.execute(select(Account.id).where(
            Account.id == account_id, Account.user_id == task.user_id, Account.is_active.is_(True),
            Account.currency == snap["currency"],
        ))
    ).first() is None:
        return None
    fallback = (
        await session.execute(
            select(Category.id).where(
                Category.user_id == task.user_id, Category.path == DEFAULT_CATEGORY_PATH, Category.is_leaf.is_(True)
            )
        )
    ).scalar_one_or_none()
    wanted = {uuid.UUID(c["category_id"]) for c in snap["components"] if c["category_id"]}
    valid = {
        cid
        for cid, path in (
            await session.execute(
                select(Category.id, Category.path).where(
                    Category.id.in_(wanted), Category.user_id == task.user_id, Category.is_leaf.is_(True)
                )
            )
        ).all()
        if category_kind(path) == "expense"
    }
    tx = Transaction(
        user_id=task.user_id,
        date=datetime.fromisoformat(snap["date"]),
        description=snap["description"],
        total_amount=Decimal(snap["total_amount"]),
        currency=snap["currency"],
        exchange_rate=Decimal(snap["exchange_rate"]),
        type=snap["type"],
        source_account_id=account_id,
        notes=snap.get("notes"),
        status=snap["status"],
        ai_source="receipt",
        category_source=snap.get("category_source") or "receipt",  # a snapshot from before 22.13 has none
        ai_confidence=None if snap.get("ai_confidence") is None else Decimal(snap["ai_confidence"]),
        ai_task_id=task.id,
        time_precision=snap.get("time_precision") or "day",  # a snapshot from before 18.2 has none: a bare date
        time_source=snap.get("time_source"),
    )
    session.add(tx)
    await session.flush()
    for c in snap["components"]:
        cid = uuid.UUID(c["category_id"]) if c["category_id"] else None
        session.add(
            TransactionComponent(
                transaction_id=tx.id,
                category_id=cid if cid in valid else fallback,  # a leaf deleted since: the same fallback a merge uses
                amount=Decimal(c["amount"]),
                description=c["description"],
            )
        )
    wanted_tags = {uuid.UUID(t) for t in snap.get("tag_ids", [])}
    if wanted_tags:
        live = (
            await session.execute(select(Tag.id).where(Tag.id.in_(wanted_tags), Tag.user_id == task.user_id))
        ).scalars().all()
        for tag_id in live:  # tags deleted since are skipped
            session.add(TransactionTag(transaction_id=tx.id, tag_id=tag_id))
    await session.flush()
    return tx


async def unmerge_receipt(session: AsyncSession, task: AITask) -> Transaction:
    """Undo ``merge_receipt_into`` exactly: previous components and status are
    restored (component ids are new; the content is identical). Flushes only.
    Raises MergeConflict if the task is not merged, the target is gone, or the
    target gained splits / was re-edited since the merge."""
    parsed = dict(task.parsed_result or {})
    record = parsed.get("merge") or {}
    if not record.get("merged"):
        raise MergeConflict("Receipt is not merged")
    if task.matched_transaction_id is None:
        raise MergeConflict("Merged transaction no longer exists")
    target = (
        await session.execute(
            select(Transaction)
            .where(Transaction.id == task.matched_transaction_id, Transaction.user_id == task.user_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if target is None:
        raise MergeConflict("Merged transaction no longer exists")
    if (await session.execute(select(exists().where(Split.transaction_id == target.id)))).scalar_one():
        raise MergeConflict("Transaction has splits and cannot be unmerged")
    status_after = record.get("status_after")
    if status_after is not None and target.status != status_after:
        raise MergeConflict("Transaction status changed after the merge")
    current = {
        str(i)
        for i in (
            await session.execute(select(TransactionComponent.id).where(TransactionComponent.transaction_id == target.id))
        ).scalars()
    }
    if current != set(record.get("added_component_ids", [])):
        raise MergeConflict("Transaction components changed after the merge")
    # A reverse manual merge carried the receipt transaction's notes and tags over; take them back off.
    carried = [uuid.UUID(t) for t in record.get("carried_tag_ids", [])]
    if carried:
        await session.execute(
            delete(TransactionTag).where(TransactionTag.transaction_id == target.id, TransactionTag.tag_id.in_(carried))
        )
    if "previous_notes" in record and target.notes == record.get("notes_after"):
        target.notes = record["previous_notes"]

    await session.execute(delete(TransactionComponent).where(TransactionComponent.transaction_id == target.id))
    for c in record["previous_components"]:
        session.add(
            TransactionComponent(
                transaction_id=target.id,
                category_id=None if c["category_id"] is None else uuid.UUID(c["category_id"]),
                amount=Decimal(c["amount"]),
                description=c["description"],
            )
        )
    target.status = record["previous_status"]
    target.category_source = record.get("previous_category_source")
    if "previous_description" in record and target.description == record.get("description_after"):
        target.description = record["previous_description"]  # an order mail renamed it; nobody changed it since
    restored = None
    if record.get("reverse") and record.get("own_snapshot"):
        restored = await _restore_own_transaction(session, task, record["own_snapshot"])
    await receipt_evidence.detach_from_bank(session, task, target.id, restored)
    from app.ai import purchase  # noqa: PLC0415 - it imports this module

    await purchase.release(session, task, restored)
    if restored is not None:
        # A true undo: the receipt is its own pending/confirmed transaction again, with no match.
        parsed.pop("merge", None)
        task.linked_transaction_id = restored.id
        task.matched_transaction_id = None
    else:
        parsed["merge"] = {"merged": False, "auto": record.get("auto"), "unmerged_at": _iso_now()}
    task.parsed_result = parsed
    await session.flush()
    return target
