"""Phase 19.1: money that only moves between the user's own accounts is a transfer, not an expense plus an income.

A pair is one debit on account A and one credit on account B (A is not B, both are the user's). Pairing turns one
of the two transactions into a single ``transfer`` A -> B for the debit amount; the other is absorbed as evidence of
it (link ``transfer_leg``, the Phase 18 way) and nothing is lost: ``pair_snapshot`` on the transfer holds what undo
needs to bring both original transactions back.

What pairs AUTOMATICALLY (a wrong pairing is the worst outcome, so everything else goes to Review):

1. shared reference: the same 12-digit reference read by regex on both sides, equal amount and currency, opposite
   directions, different accounts, within 3 days;
2. card bill payment: a debit on a bank or wallet account carrying a fixed card-payment marker AND a credit on a
   credit card carrying a fixed payment-received marker, the debit at most 1% below the credit (CRED and similar
   apps cost a little less than the bill), the credit on the debit's IST day or up to 2 days later, exactly one
   candidate on each side. The difference is booked as a small reward income on the card;
3. a debit with a card-payment word that names the last four of exactly one of the user's credit cards (the card side
   is not fed): a transfer to that card. A later "payment received" for it completes the pair instead of booking
   the money a second time.

Everything that merely looks like a pair becomes a ``TransferSuggestion`` (a Review card): the same amount on
two accounts within a day with no shared reference, a card payment where one side lacks its wording, a debit that
looks like a card bill with no unique card, or any rule whose candidate is not unique.

A cash withdrawal (ATM) is never paired with a credit; it moves to the user's Cash account instead (Phase 22.9):
a bank or card debit that ``is_cash_withdrawal`` reads becomes a transfer to the one active Cash account of its
currency, automatically when it is confirmed (or a statement row, which stays pending until its statement is
approved), as a suggestion when it still waits for review or was entered by hand. With no Cash account one is created
(in the user's currency); with several the user picks.

Never paired: another currency, two legs on one account, a leg that is a split, has a receipt,
waits as a possible duplicate, is already a transfer, or sits on a brokerage or splits account. A manual entry, a
Review approve and a Review edit only ever produce suggestions, never an automatic pairing.

Every entry point runs under the per-user lock (``duplicates.lock_user``), taken first by the caller.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import and_, delete, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.accounts import numbers
from app.ai import duplicates as dup
from app.ai import transaction_matcher as matcher
from app.ai.categorizer import income_fallback_path, load_leaf_paths
from app.ai.merchant_rules import counterparty_segments, is_cash_withdrawal
from app.ai.parsing import IST
from app.models import (
    Account,
    AITask,
    DuplicatePair,
    Split,
    Transaction,
    TransactionComponent,
    TransactionEvidence,
    TransferSuggestion,
    User,
)

CARD_PAYMENT_DAYS = 2
REFERENCE_WINDOW_DAYS = 3
POSSIBLE_DAYS = 1
CARD_BAND = Decimal("0.01")
WIDE_BAND = Decimal("0.05")  # a pair that says card payment on both sides but is further apart: only ever suggested
AUTO_TYPES = ("bank", "credit_card", "wallet")
PAIRABLE_TYPES = (*AUTO_TYPES, "cash")  # cash legs are only ever suggested
ATM_RULE = "atm_cash"
_FEE = r"\b(?:charges?|chgs?|chrgs?|fees?|gst|interest|finance|markup|surcharge)\b"
# A charge, tax or interest ON a cash withdrawal is spend, never money that reached the Cash account.
_ATM_FEE = re.compile(
    _FEE + r"[^\n]{0,30}?\b(?:atm|cash)\b|\b(?:atm|cash)[ \t]+(?:withdrawal|wdl|cash)\b[^\n]{0,30}?" + _FEE,
    re.IGNORECASE,
)


def is_atm_withdrawal(text: str | None) -> bool:
    """Cash that left a bank or card for the user's pocket: a cash withdrawal that is not a fee for one."""
    return is_cash_withdrawal(None, text) and _ATM_FEE.search((text or "")[:300]) is None
REWARD_PATH = "income/refunds-and-cashback"  # the seeded "Refunds & Cashback" leaf
MONEY = Decimal("0.01")


# --------------------------------------------------------------------------- fixed text rules

# A payment TO a credit card, as the paying side words it. Card-specific words first, generic bill-pay words after.
_CARD_WORDS = re.compile(
    r"\bcred\b|cred\.club|@cred\b|credit\s*card\s*(?:payment|bill|pymt)|\bcc\s*(?:payment|bill|pymt)\b|\bcard\s*(?:bill|payment)\b"
    r"|hdfccardpayment|\bccpay\b|\bcardpayment\b",
    re.IGNORECASE,
)
_BILLER_WORDS = re.compile(r"\bbill\s*desk\b|\bbbps\b", re.IGNORECASE)
# A payment RECEIVED, as a card's own alert or statement words it.
# Only these explicit phrases may be read anywhere in a message; a bare CRED, BBPS or NEFT word may be read only from the
# counterparty or from a statement narration, never from a footer.
_RECEIVED_PHRASE = re.compile(
    r"payment\s+(?:of\s+(?:rs\.?|inr|₹)?\s*[\d,]+(?:\.\d+)?\s+)?(?:has\s+been\s+)?received|thank\s*you\s*for\s*(?:your\s+)?payment",
    re.IGNORECASE,
)
_RECEIVED_BARE = re.compile(r"\bbbps\b|\bcred\b|\bneft\b[^\n]{0,40}credit\s*card", re.IGNORECASE)
# A merchant refund, reversal or cashback is NOT a payment, whatever else the text says.
_NOT_A_PAYMENT = re.compile(
    r"refund|revers|cash\s*back|cashback|chargeback|cancel|dispute|waiver|waived|cred\s*reward|adjustment", re.IGNORECASE
)
_NAMED_FOUR = re.compile(
    r"(?:\bx{2,}|\*{2,}|•{2,})\s*(\d{4})\b|\b(?:ending|ends)\s*(?:with|in|:)?\s*(\d{4})\b|\bcard\s*(?:no\.?|number|#)?\s*:?\s*(?:x+|\*+)?(\d{4})\b",
    re.IGNORECASE,
)



def read_markers(
    text: str | None, merchant: str | None, direction: str, own_last_fours: tuple[str, ...], *, whole: bool = False
) -> tuple[str | None, str | None]:
    """(pay_marker, named_last_four) read from a message or statement narration by fixed rules only.

    A debit is looked at in its counterparty text (the merchant and the payee part of the message; the whole line
    only for a statement narration), never in a promo footer. A credit is looked at whole only for the explicit phrases "payment ... received" and
    "thank you for your payment"; bare CRED, BBPS or NEFT words count only in the counterparty or a statement line. A refund,
    reversal, cashback, reward or adjustment word cancels it. ``named_last_four`` is the one card number other than the account's own numbers that the text names.
    """
    text = " ".join((text or "").split())
    if direction == "debit":
        haystacks = [merchant or "", *counterparty_segments(text)]
        if whole:  # a statement narration is the transaction's own line, not a message with a footer
            haystacks.append(text)
        joined = " | ".join(h for h in haystacks if h)
        marker = "card" if _CARD_WORDS.search(joined) else "biller" if _BILLER_WORDS.search(joined) else None
    else:
        joined = f"{merchant or ''} | {text}"
        bare = " | ".join([merchant or "", *counterparty_segments(text), *([text] if whole else [])])
        said = _RECEIVED_PHRASE.search(joined) or _RECEIVED_BARE.search(bare)
        marker = "received" if said and not _NOT_A_PAYMENT.search(joined) else None
    fours = {g for m in _NAMED_FOUR.finditer(text) for g in m.groups() if g and g not in own_last_fours}
    return marker, (next(iter(fours)) if len(fours) == 1 else None)


# --------------------------------------------------------------------------- the legs


@dataclass
class Leg:
    """One transaction as the pairing rules see it."""

    tx: Transaction
    ev: TransactionEvidence | None
    account: Account
    direction: str  # debit | credit
    text: str = ""

    @property
    def rrn(self) -> str | None:
        return self.ev.rrn if self.ev is not None else None

    @property
    def marker(self) -> str | None:
        return self.ev.pay_marker if self.ev is not None else None

    @property
    def named(self) -> str | None:
        return self.ev.named_last_four if self.ev is not None else None

    @property
    def amount(self) -> Decimal:
        return Decimal(self.tx.total_amount)

    @property
    def one_sided(self) -> bool:
        return self.tx.type == "transfer"


@dataclass
class Hit:
    kind: str  # auto | possible
    rule: str  # shared_ref | card_payment | card_named | equal_amount | card_band | card_pick
    reason: str
    other: Transaction | None = None  # the other leg; None for a debit paired with a card alone
    card: Account | None = None
    reward: Decimal | None = None  # what the card was credited above the debit
    ambiguous: bool = False
    defer_cash: bool = False  # a batch of cash withdrawals: the caller rebuilds the Cash lines once at the end


def ist_day(value: datetime):
    return value.astimezone(IST).date()


def days_between(a: datetime, b: datetime) -> int:
    return (ist_day(b) - ist_day(a)).days


def _is_one_sided(tx: Transaction) -> bool:
    snap = tx.pair_snapshot or {}
    return tx.type == "transfer" and bool(snap.get("one_sided")) and not snap.get("gone")


def _pairable_tx(tx: Transaction) -> bool:
    return (
        tx.status in ("confirmed", "pending_review")
        and tx.ai_source not in ("receipt", "casino")
        and (
            (tx.type in ("expense", "income") and tx.pair_snapshot is None)
            or _is_one_sided(tx)
        )
    )


def pairable_clause(model=Transaction):
    """SQL twin of ``_pairable_tx``."""
    return and_(
        model.status.in_(("confirmed", "pending_review")),
        model.ai_source.notin_(("receipt", "casino")),
        or_(
            and_(model.type.in_(("expense", "income")), model.pair_snapshot.is_(None)),
            and_(
                model.type == "transfer",
                model.pair_snapshot["one_sided"].as_boolean().is_(True),
                model.pair_snapshot["gone"].is_(None),
            ),
        ),
    )


def open_suggestion_clause():
    """SQL: the transaction has a Review card waiting (its other side, when there is one, can still be paired)."""
    other = aliased(Transaction)
    return exists().where(
        TransferSuggestion.tx_id == Transaction.id,
        or_(
            TransferSuggestion.other_id.is_(None),
            exists().where(other.id == TransferSuggestion.other_id, pairable_clause(other)),
        ),
    )


def _blocked_condition():
    """SQL: a transaction nothing may pair with: it has splits, a receipt, or waits as a possible duplicate."""
    return or_(
        exists().where(Split.transaction_id == Transaction.id),
        exists().where(AITask.matched_transaction_id == Transaction.id),
        exists().where(
            TransactionEvidence.transaction_id == Transaction.id,
            TransactionEvidence.possible_of.is_not(None),
            TransactionEvidence.link == "primary",
        ),
    )


async def _blocked(session: AsyncSession, tx_id: uuid.UUID) -> bool:
    return (await session.execute(select(Transaction.id).where(Transaction.id == tx_id, _blocked_condition()))).first() is not None


async def _primary_evidence(session: AsyncSession, tx_ids: list[uuid.UUID]) -> dict[uuid.UUID, TransactionEvidence]:
    out: dict[uuid.UUID, TransactionEvidence] = {}
    if not tx_ids:
        return out
    rows = (
        await session.execute(
            select(TransactionEvidence)
            .where(
                TransactionEvidence.transaction_id.in_(tx_ids),
                TransactionEvidence.link == "primary",
                TransactionEvidence.kind != "receipt",
            )
            .order_by(TransactionEvidence.created_at, TransactionEvidence.id)
        )
    ).scalars()
    for row in rows:
        out.setdefault(row.transaction_id, row)
    return out


def _leg_account_id(tx: Transaction) -> tuple[str, uuid.UUID | None]:
    """(direction, the user's account on this side). A one-sided transfer is the debit side of a card payment."""
    if tx.type in ("expense", "transfer"):
        return "debit", tx.source_account_id
    return "credit", tx.destination_account_id


async def _legs_of(session: AsyncSession, txs: list[Transaction]) -> list[Leg]:
    """Legs for the pairable ones among ``txs``; the others are dropped."""
    txs = [t for t in txs if _pairable_tx(t)]
    ids = {a for t in txs if (a := _leg_account_id(t)[1]) is not None}
    accounts = {
        a.id: a
        for a in (await session.execute(select(Account).where(Account.id.in_(ids)))).scalars()
    } if ids else {}
    evidence = await _primary_evidence(session, [t.id for t in txs])
    out = []
    for t in txs:
        direction, account_id = _leg_account_id(t)
        account = accounts.get(account_id)
        if (
            account is None or account.user_id != t.user_id or not account.is_active
            or account.type not in PAIRABLE_TYPES or account.currency != t.currency
        ):
            continue
        ev = evidence.get(t.id)
        text = " ".join(p for p in (ev.merchant if ev else None, t.description, t.notes) if p)
        out.append(Leg(t, ev, account, direction, text))
    return out


async def load_leg(session: AsyncSession, tx: Transaction, extra_text: str = "") -> Leg | None:
    if await _blocked(session, tx.id):
        return None
    legs = await _legs_of(session, [tx])
    if not legs:
        return None
    leg = legs[0]
    if extra_text:
        leg.text = f"{leg.text} {extra_text}"
    return leg


def band_ok(debit: Decimal, credit: Decimal, band: Decimal = CARD_BAND) -> bool:
    """The debit may be up to 1% below the credit (5% for a pair only ever suggested), never above."""
    return debit <= credit and credit - debit <= credit * band


def _compatible(d: Leg, c: Leg) -> bool:
    """Debit leg ``d`` and credit leg ``c`` could be the two sides of one move: two different accounts, one
    currency, nothing that never pairs. A one-sided transfer already points at its card."""
    if d.account.id == c.account.id or d.tx.currency != c.tx.currency or d.tx.id == c.tx.id:
        return False
    if d.one_sided and d.tx.destination_account_id != c.account.id:
        return False
    return not is_cash_withdrawal(None, d.text)


def _plain(account: Account) -> bool:
    return account.type in AUTO_TYPES


def _names_another_card(d: Leg, c: Leg) -> bool:
    """The debit's own text names a card, and it is not this one."""
    return d.named is not None and not numbers.has_last_four(c.account, d.named)


def _card_pay(d: Leg, c: Leg, band: Decimal = CARD_BAND, *, strict: bool = False) -> bool:
    """Both sides say it is a card bill payment, and the amount and date fit. ``strict`` (for an automatic pairing)
    needs a card-specific debit word or the card's own last four: BillDesk and BBPS pay any biller."""
    named_here = numbers.has_last_four(c.account, d.named)
    return (
        d.account.type in ("bank", "wallet")
        and c.account.type == "credit_card"
        and not _names_another_card(d, c)
        and (d.one_sided or d.marker == "card" or named_here or (not strict and d.marker == "biller"))
        and c.marker == "received"
        and band_ok(d.amount, c.amount, band)
        and 0 <= days_between(d.tx.date, c.tx.date) <= CARD_PAYMENT_DAYS
    )


def _card_pair_shape(d: Leg, c: Leg) -> bool:
    """Debit from a bank or wallet to a credit card, within the 1% band and the posting lag, wording aside."""
    return (
        d.account.type in ("bank", "wallet")
        and c.account.type == "credit_card"
        and not _names_another_card(d, c)
        and band_ok(d.amount, c.amount)
        and 0 <= days_between(d.tx.date, c.tx.date) <= CARD_PAYMENT_DAYS
    )


def _ref_match(d: Leg, c: Leg) -> bool:
    return (
        d.rrn is not None
        and d.rrn == c.rrn
        and d.amount == c.amount
        and abs(d.tx.date - c.tx.date) <= timedelta(days=REFERENCE_WINDOW_DAYS)
        and _plain(d.account)
        and _plain(c.account)
    )


def _equal_near(d: Leg, c: Leg) -> bool:
    if d.amount != c.amount or abs(days_between(d.tx.date, c.tx.date)) > POSSIBLE_DAYS:
        return False
    if d.account.type != "bank":
        # A card purchase or a wallet spend is far too common to pair with a same-day credit by amount alone: money
        # leaving a card or wallet pairs only through a shared reference or a card payment.
        return False
    return not (d.rrn and c.rrn and d.rrn != c.rrn)  # two different references: they are two payments


def _ordered(a: Leg, b: Leg) -> tuple[Leg, Leg]:
    return (a, b) if a.direction == "debit" else (b, a)


async def _partners(session: AsyncSession, leg: Leg) -> list[Leg]:
    """Every pairable transaction of the opposite direction that could be this leg's other side, nearest first."""
    pad = timedelta(days=REFERENCE_WINDOW_DAYS + 1)
    amount = leg.amount
    if leg.direction == "debit":
        low, high = amount - MONEY, amount / (1 - WIDE_BAND) + MONEY
        types = ("income",)
    else:
        low, high = amount * (1 - WIDE_BAND) - MONEY, amount + MONEY
        types = ("expense", "transfer")
    stmt = select(Transaction).where(
        Transaction.user_id == leg.tx.user_id,
        Transaction.id != leg.tx.id,
        Transaction.type.in_(types),
        Transaction.currency == leg.tx.currency,
        Transaction.date.between(leg.tx.date - pad, leg.tx.date + pad),
        Transaction.total_amount.between(low, high),
        pairable_clause(),
        ~_blocked_condition(),
    )
    txs = (await session.execute(stmt)).scalars().all()
    out = []
    for p in await _legs_of(session, list(txs)):
        if p.direction == leg.direction:
            continue
        d, c = _ordered(leg, p)
        if not _compatible(d, c):
            continue
        if await dup.pair_decided(session, leg.tx.user_id, leg.tx.id, p.tx.id):
            continue
        if p.ev is not None and p.ev.separated:
            continue
        out.append(p)
    out.sort(key=lambda p: (abs(p.tx.date - leg.tx.date), p.tx.created_at, str(p.tx.id)))
    return out


async def _reward_category(session: AsyncSession, user_id: uuid.UUID) -> uuid.UUID | None:
    leaves = await load_leaf_paths(session, user_id, "income")
    if REWARD_PATH in leaves:
        return leaves[REWARD_PATH]
    fallback = income_fallback_path(leaves)
    return leaves[fallback] if fallback else None


def _money(value: Decimal, currency: str = "INR") -> str:
    """"₹1,23,456.78" (Indian grouping, as the app shows rupees); other currencies in thousands."""
    whole, frac = f"{Decimal(value).quantize(MONEY):.2f}".split(".")
    if currency == "INR":
        if len(whole) > 3:
            head, tail, groups = whole[:-3], whole[-3:], []
            while len(head) > 2:
                groups.insert(0, head[-2:])
                head = head[:-2]
            whole = ",".join([p for p in (head, *groups, tail) if p])
        return f"\u20b9{whole}.{frac}"
    return f"{currency} {int(whole):,}.{frac}"


def _nearest(leg: Leg, candidates: list[Leg]) -> Leg:
    return sorted(candidates, key=lambda p: (abs(p.tx.date - leg.tx.date), p.tx.created_at, str(p.tx.id)))[0]


# --------------------------------------------------------------------------- finding a pair


async def find_pair(session: AsyncSession, tx: Transaction, *, allow_auto: bool = True, text: str = "") -> Hit | None:
    """The pairing ``tx`` takes part in, or None. Reads only. ``allow_auto=False`` (a manual entry, a Review approve
    or edit) turns an automatic hit into a suggestion; nothing then moves without the user's answer."""
    leg = await load_leg(session, tx, text)
    if leg is None:
        return None
    if leg.direction == "debit" and is_cash_withdrawal(None, leg.text):
        hit = await _by_atm(session, leg) if is_atm_withdrawal(leg.text) else None  # a fee: never paired, as before
    else:
        partners = await _partners(session, leg)
        hit = (
            await _by_reference(session, leg, partners)
            or await _by_card_payment(session, leg, partners)
            or _by_look(leg, partners)
            or await _by_card_name(session, leg)
        )
    if hit is not None and hit.kind == "auto" and not allow_auto:
        hit.kind = "possible"
    if hit is not None and hit.kind == "auto" and hit.rule == ATM_RULE:
        if leg.tx.status != "confirmed" and leg.tx.ai_source != "statement":
            hit.kind = "possible"
            hit.reason += " It still waits for your review, so it is left to you."
    elif hit is not None and hit.kind == "auto" and not _all_confirmed(leg.tx, hit.other):
        # A leg that still waits for the user's review is never merged on its own: discarding the survivor later
        # would take a confirmed transaction with it.
        hit.kind = "possible"
        hit.reason = hit.reason.rstrip(".") + ". One side still waits for your review, so it is left to you."
    return hit


def _all_confirmed(*txs: Transaction | None) -> bool:
    return all(t.status == "confirmed" for t in txs if t is not None)


async def _undone_pair_with_reference(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID, rrn: str) -> bool:
    """The user already pulled ``tx_id`` apart from a transaction that carries this reference: a new copy of that
    reference must never put the pair back together."""
    low, high = DuplicatePair.tx_low, DuplicatePair.tx_high
    rows = (
        await session.execute(
            select(low, high).where(DuplicatePair.user_id == user_id, (low == tx_id) | (high == tx_id))
        )
    ).all()
    others = [b if a == tx_id else a for a, b in rows]
    if not others:
        return False
    return (
        await session.execute(
            select(TransactionEvidence.id).where(TransactionEvidence.transaction_id.in_(others), TransactionEvidence.rrn == rrn).limit(1)
        )
    ).first() is not None


async def _by_reference(session: AsyncSession, leg: Leg, partners: list[Leg]) -> Hit | None:
    if not leg.rrn:
        return None
    matches = [p for p in partners if _ref_match(*_ordered(leg, p))]
    matches = [p for p in matches if not await _undone_pair_with_reference(session, leg.tx.user_id, p.tx.id, leg.rrn)]
    if not matches:
        return None
    other = _nearest(leg, matches)
    if len(matches) > 1:
        return Hit("possible", "shared_ref", "More than one transaction carries the same reference. This is the closest.", other=other.tx, ambiguous=True)
    return Hit("auto", "shared_ref", f"Both sides carry the same reference {dup._masked(leg.rrn)}", other=other.tx)


def _card_candidates(partners: list[Leg], leg: Leg) -> list[Leg]:
    return [p for p in partners if _card_pay(*_ordered(leg, p))]


async def _by_card_payment(session: AsyncSession, leg: Leg, partners: list[Leg]) -> Hit | None:
    forward = _card_candidates(partners, leg)
    if not forward:
        return None
    other = _nearest(leg, forward)
    d, c = _ordered(leg, other)
    reward = c.amount - d.amount if c.amount > d.amount else None
    why = f"A card bill payment: {_money(d.amount, d.tx.currency)} left {d.account.name} and {c.account.name} shows a payment received"
    if len(forward) == 1:
        back = _card_candidates(await _partners(session, other), other)
        if len(back) == 1 and back[0].tx.id == leg.tx.id and _card_pay(d, c, strict=True):
            if reward is not None and await _reward_category(session, leg.tx.user_id) is None:
                return Hit(
                    "possible", "card_payment", why + ", but you have no income category for the small difference.",
                    other=other.tx, reward=reward,
                )
            return Hit("auto", "card_payment", why, other=other.tx, reward=reward)
    return Hit(
        "possible", "card_payment",
        "Looks like a card bill payment, but more than one transaction could be the other side. This is the closest.",
        other=other.tx, reward=reward, ambiguous=True,
    )


def _by_look(leg: Leg, partners: list[Leg]) -> Hit | None:
    """Looks like a pair, but nothing makes it certain: left to the user."""
    shaped = [p for p in partners if _card_pair_shape(*_ordered(leg, p))]
    if shaped:
        other = _nearest(leg, shaped)
        d, c = _ordered(leg, other)
        reward = c.amount - d.amount
        return Hit(
            "possible", "card_band",
            f"Looks like a card payment: {_money(d.amount, d.tx.currency)} left {d.account.name} and "
            f"{_money(c.amount, c.tx.currency)} reached {c.account.name}, but the messages do not both say it was a card payment."
            + (" More than one could match." if len(shaped) > 1 else ""),
            other=other.tx, reward=reward if reward > 0 else None, ambiguous=len(shaped) > 1,
        )
    wide = [p for p in partners if _card_pay(*_ordered(leg, p), band=WIDE_BAND)]
    if wide:  # both sides say card payment, but the gap is more than a payment app costs: the user decides
        other = _nearest(leg, wide)
        d, c = _ordered(leg, other)
        return Hit(
            "possible", "card_band",
            f"Looks like a card bill payment, but {_money(d.amount, d.tx.currency)} left {d.account.name} and "
            f"{_money(c.amount, c.tx.currency)} reached {c.account.name}: more than 1% apart."
            + (" More than one could match." if len(wide) > 1 else ""),
            other=other.tx, reward=c.amount - d.amount if c.amount > d.amount else None, ambiguous=len(wide) > 1,
        )
    equal = [p for p in partners if _equal_near(*_ordered(leg, p))]
    if equal:
        other = _nearest(leg, equal)
        return Hit(
            "possible", "equal_amount",
            "The same amount moved between two of your accounts within a day, and nothing in the messages links them."
            + (" More than one could match." if len(equal) > 1 else ""),
            other=other.tx, ambiguous=len(equal) > 1,
        )
    return None


async def _credit_cards(session: AsyncSession, leg: Leg) -> list[Account]:
    return list(
        (
            await session.execute(
                select(Account).where(
                    Account.user_id == leg.tx.user_id, Account.type == "credit_card", Account.is_active.is_(True),
                    Account.currency == leg.tx.currency, Account.id != leg.account.id,
                ).order_by(Account.name, Account.id)
            )
        ).scalars()
    )


async def _by_card_name(session: AsyncSession, leg: Leg) -> Hit | None:
    """A card-bill debit whose other side is not in: to the one card its text names, else ask which card."""
    if leg.direction != "debit" or leg.one_sided or leg.marker != "card" or leg.account.type not in ("bank", "wallet"):
        return None
    cards = await _credit_cards(session, leg)
    if not cards:
        return None
    named = [c for c in cards if numbers.has_last_four(c, leg.named)]
    if len(named) == 1:
        card = named[0]
        return Hit(
            "auto", "card_named",
            f"A card bill payment naming the card ending {leg.named}; the card's own message has not arrived.",
            card=card,
        )
    return Hit("possible", "card_pick", "Looks like a card bill payment. Which card was it?")


async def _cash_targets(session: AsyncSession, user_id: uuid.UUID, currency: str, *, lock: bool = False) -> tuple[list[Account], bool]:
    """(the user's active Cash accounts of this currency, whether the user has any active Cash account at all)."""
    stmt = select(Account).where(Account.user_id == user_id, Account.type == "cash", Account.is_active.is_(True)).order_by(Account.created_at, Account.id)
    if lock:
        stmt = stmt.with_for_update()
    accounts = list((await session.execute(stmt)).scalars())
    return [a for a in accounts if a.currency == currency], bool(accounts)


async def _by_atm(session: AsyncSession, leg: Leg) -> Hit | None:
    """A bank or card debit that reads as an ATM withdrawal: money moved to the user's Cash account."""
    if leg.one_sided or leg.tx.type != "expense" or not _plain(leg.account):
        return None
    candidates, any_cash = await _cash_targets(session, leg.tx.user_id, leg.tx.currency)
    if len(candidates) == 1:
        return Hit("auto", ATM_RULE, f"A cash withdrawal: the money went to your Cash account {candidates[0].name}.", card=candidates[0])
    if len(candidates) > 1:
        return Hit("possible", ATM_RULE, "A cash withdrawal. Which Cash account did the money go to?")
    if any_cash:
        return None  # a Cash account of another currency only
    user_currency = (await session.execute(select(User.default_currency).where(User.id == leg.tx.user_id))).scalar_one()
    if user_currency != leg.tx.currency:
        return None
    return Hit("auto", ATM_RULE, "A cash withdrawal: the money went to a new Cash account.")


# --------------------------------------------------------------------------- suggestions


async def clear_suggestions(session: AsyncSession, user_id: uuid.UUID, *tx_ids: uuid.UUID) -> None:
    await session.execute(
        delete(TransferSuggestion).where(
            TransferSuggestion.user_id == user_id,
            or_(TransferSuggestion.tx_id.in_(tx_ids), TransferSuggestion.other_id.in_(tx_ids)),
        )
    )


async def suggest(session: AsyncSession, tx: Transaction, hit: Hit) -> TransferSuggestion:
    """Record ``hit`` as a Review card for ``tx`` (replacing an earlier one of the same transaction). Flushes."""
    await session.execute(delete(TransferSuggestion).where(TransferSuggestion.tx_id == tx.id))
    if hit.other is not None:  # "which card?" on the other side is answered by this pair
        await session.execute(
            delete(TransferSuggestion).where(TransferSuggestion.tx_id == hit.other.id, TransferSuggestion.other_id.is_(None))
        )
    row = TransferSuggestion(
        user_id=tx.user_id, tx_id=tx.id, other_id=hit.other.id if hit.other is not None else None,
        rule=hit.rule, reason=hit.reason[:300], reward_amount=hit.reward,
    )
    session.add(row)
    await session.flush()
    return row


# --------------------------------------------------------------------------- pairing


class PairRefused(Exception):
    """The pairing cannot be made (any more): something changed since it was found."""


async def _snapshot(session: AsyncSession, tx: Transaction) -> dict:
    snap = await matcher.snapshot_transaction(session, tx)
    snap.update(
        destination_account_id=None if tx.destination_account_id is None else str(tx.destination_account_id),
        ai_source=tx.ai_source,
        ai_task_id=None if tx.ai_task_id is None else str(tx.ai_task_id),
        statement_import_id=None if tx.statement_import_id is None else str(tx.statement_import_id),
        time_precision=tx.time_precision,
        time_source=tx.time_source,
    )
    return snap


async def _lock_txs(session: AsyncSession, user_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, Transaction]:
    rows = (
        await session.execute(
            select(Transaction)
            .where(Transaction.id.in_(ids), Transaction.user_id == user_id)
            .order_by(Transaction.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    return {t.id: t for t in rows}


def pair_record(tx: Transaction, hit: Hit, *, auto: bool, with_label: str | None, reward: Decimal | None) -> dict:
    return {
        "transaction_id": str(tx.id),
        "rule": hit.rule,
        "reason": hit.reason,
        "auto": auto,
        "description": tx.description,
        "amount": str(Decimal(tx.total_amount).quantize(MONEY)),
        "currency": tx.currency,
        "date": tx.date.isoformat(),
        "with": with_label,
        "reward": None if reward is None else str(reward.quantize(MONEY)),
    }


async def apply(session: AsyncSession, user_id: uuid.UUID, this: Transaction, hit: Hit, *, auto: bool) -> tuple[Transaction, dict]:
    """Make the pairing of ``hit``. ``this`` is the transaction that just arrived or is being answered in Review;
    when there is another leg, ``this`` is absorbed into it (the existing transaction keeps its identity, so
    nothing that points at it is touched). Under the user's lock. Returns (the transfer, its record). Raises
    PairRefused when something is no longer true; nothing is changed then."""
    ids = [this.id] + ([hit.other.id] if hit.other is not None else [])
    rows = await _lock_txs(session, user_id, ids)
    if len(rows) != len(ids):
        raise PairRefused("One of the two transactions is gone")
    this = rows[this.id]
    other = rows[hit.other.id] if hit.other is not None else None
    legs = {t.id: await load_leg(session, t) for t in rows.values()}
    if any(leg is None for leg in legs.values()):
        raise PairRefused("One of the two transactions can no longer be paired")
    this_leg, other_leg = legs[this.id], (legs[other.id] if other is not None else None)
    now = datetime.now(timezone.utc).isoformat()

    if other_leg is None and hit.rule == ATM_RULE:
        return await _apply_atm(session, user_id, this, this_leg, hit, auto, now)

    if other_leg is None:  # a debit and a card, the card's own message not in yet
        card = (
            await session.execute(select(Account).where(Account.id == hit.card.id, Account.user_id == user_id, Account.is_active.is_(True)))
        ).scalar_one_or_none()
        if (
            card is None or card.type != "credit_card" or card.currency != this.currency
            or this_leg.direction != "debit" or this_leg.one_sided or card.id == this_leg.account.id
        ):
            raise PairRefused("That card cannot receive this payment")
        if auto and (this.status != "confirmed" or this_leg.marker != "card" or not numbers.has_last_four(card, this_leg.named)):
            raise PairRefused("Not certain enough to pair without you")
        original = await _snapshot(session, this)
        await _make_transfer(session, this, this_leg, this.source_account_id, card.id, this.total_amount, this.description)
        await session.execute(delete(TransactionComponent).where(TransactionComponent.transaction_id == this.id))
        this.pair_snapshot = {
            "rule": hit.rule, "reason": hit.reason, "auto": auto, "paired_at": now, "original": original,
            "one_sided": True, "with": card.name, "card_id": str(card.id),
            "started": {"rule": hit.rule, "reason": hit.reason, "auto": auto},
        }
        await clear_suggestions(session, user_id, this.id)
        await session.flush()
        return this, pair_record(this, hit, auto=auto, with_label=card.name, reward=None)

    d_leg, c_leg = _ordered(this_leg, other_leg)
    if not _compatible(d_leg, c_leg):
        raise PairRefused("These two can no longer be paired")
    if this_leg.one_sided:  # a card payment waiting for its card's side keeps its identity
        this, other, this_leg, other_leg = other, this, other_leg, this_leg
    keep_leg, gone_leg = other_leg, this_leg
    keep, gone = keep_leg.tx, gone_leg.tx
    completing = d_leg.one_sided
    if auto:  # the rules are checked again on the locked rows: automatic means exactly these rules and nothing else
        if not _all_confirmed(this, other):
            raise PairRefused("One side still waits for review")
        if hit.rule == "card_payment" and not _card_pay(d_leg, c_leg, strict=True):
            raise PairRefused("Not a certain card payment")
        if hit.rule == "shared_ref" and not _ref_match(d_leg, c_leg):
            raise PairRefused("The reference no longer matches")
        if hit.rule not in ("card_payment", "shared_ref"):
            raise PairRefused("This rule is never automatic")
    debit_description = d_leg.tx.description
    diff = c_leg.amount - d_leg.amount
    reward, category_id = None, None
    if diff < 0:
        raise PairRefused("The amounts differ")
    if diff > 0:  # only a card payment may differ: by up to 1%, or up to 5% when the user decided and both sides say card payment
        if not (_card_pair_shape(d_leg, c_leg) or (not auto and _card_pay(d_leg, c_leg, band=WIDE_BAND))):
            raise PairRefused("The amounts differ")
        category_id = await _reward_category(session, user_id)
        if category_id is None:
            raise PairRefused("There is no income category for the small difference")
        reward = diff

    gone_snapshot = await _snapshot(session, gone)
    with_label = f"{gone.description} on {gone_leg.account.name}"
    snapshot = (
        dict(keep.pair_snapshot) if completing
        else {
            "rule": hit.rule, "reason": hit.reason, "auto": auto, "paired_at": now,
            "original": await _snapshot(session, keep), "one_sided": False,
        }
    )
    if completing:
        snapshot.update(rule=hit.rule, reason=hit.reason, auto=auto, completed_at=now)
    else:
        await _make_transfer(
            session, keep, keep_leg, d_leg.account.id, c_leg.account.id, d_leg.amount,
            debit_description, moment_from=d_leg.tx,  # the bank's own words stay: statement matching reads them
        )
        await session.execute(delete(TransactionComponent).where(TransactionComponent.transaction_id == keep.id))
    snapshot.update(gone=gone_snapshot, with_label=with_label, other_description=gone.description)

    # The absorbed transaction's evidence now backs the transfer.
    evidence = (
        await session.execute(select(TransactionEvidence).where(TransactionEvidence.transaction_id == gone.id).with_for_update())
    ).scalars().all()
    moved = []
    record = pair_record(keep, hit, auto=auto, with_label=with_label, reward=reward)
    for row in evidence:
        row.transaction_id = keep.id
        row.possible_of = row.possible_reason = None
        if row.link == "primary":
            row.link = "transfer_leg"
            row.merge = {"rule": hit.rule, "reason": hit.reason, "auto": auto, "transfer": str(keep.id)}
            snapshot["gone_evidence_id"] = str(row.id)
        else:
            moved.append(str(row.id))
            if row.merge and row.merge.get("duplicate_of"):
                row.merge = {**row.merge, "duplicate_of": str(keep.id)}
    snapshot["moved_evidence_ids"] = moved
    # Another transaction that waits as a possible duplicate of the absorbed one now points at the survivor, never at nothing.
    await session.execute(
        update(TransactionEvidence).where(TransactionEvidence.possible_of == gone.id).values(possible_of=keep.id)
    )
    await session.flush()

    await session.execute(update(AITask).where(AITask.linked_transaction_id == gone.id).values(linked_transaction_id=keep.id))
    if gone.ai_task_id is not None:
        task = (
            await session.execute(select(AITask).where(AITask.id == gone.ai_task_id, AITask.user_id == user_id).with_for_update())
        ).scalar_one_or_none()
        if task is not None:
            parsed = dict(task.parsed_result or {})
            parsed["transfer_pair"] = record
            task.parsed_result = parsed

    if reward is not None:
        income = Transaction(
            user_id=user_id, date=c_leg.tx.date, description=f"Card payment reward via {debit_description}"[:500],
            total_amount=reward, currency=c_leg.tx.currency, exchange_rate=keep.exchange_rate, type="income",
            destination_account_id=c_leg.account.id, status=keep.status, ai_source=c_leg.tx.ai_source,
            time_precision=c_leg.tx.time_precision, time_source=c_leg.tx.time_source,
            pair_snapshot={"reward_of": str(keep.id)},
        )
        session.add(income)
        await session.flush()
        session.add(TransactionComponent(transaction_id=income.id, category_id=category_id, amount=reward))
        snapshot["reward_tx_id"] = str(income.id)
        snapshot["reward"] = str(reward)

    keep.pair_snapshot = snapshot
    await session.flush()
    await session.delete(gone)
    await clear_suggestions(session, user_id, keep.id, gone.id)
    await session.flush()
    from app.accounts import cash  # noqa: PLC0415

    await cash.recompute_user(session, user_id)  # a leg on a Cash account may have been absorbed
    return keep, record


async def _apply_atm(
    session: AsyncSession, user_id: uuid.UUID, this: Transaction, leg: Leg, hit: Hit, auto: bool, now: str
) -> tuple[Transaction, dict]:
    """An ATM withdrawal becomes a transfer to Cash. Checked again on the locked rows: still a plain bank or card
    debit, and exactly one Cash account to receive it (or none, and one is created)."""
    # The reading itself ("this is an ATM withdrawal") was made by the caller from text that is not stored any more
    # (the message body): a fresh read, the history conversion, or the user's own answer in Review.
    if leg.direction != "debit" or leg.one_sided or this.type != "expense" or not _plain(leg.account):
        raise PairRefused("This is not a debit from a bank, card or wallet")
    if auto and this.status != "confirmed" and this.ai_source != "statement":
        raise PairRefused("It still waits for your review")
    from app.accounts import cash  # noqa: PLC0415

    # The Cash lock before the Cash account rows: a rebuild holds it while it books a line on that account.
    await cash.lock_cash(session, user_id)
    candidates, any_cash = await _cash_targets(session, user_id, this.currency, lock=True)
    if hit.card is not None:
        chosen = next((c for c in candidates if c.id == hit.card.id), None)
    elif len(candidates) == 1:
        chosen = candidates[0]
    else:
        chosen = None
    if chosen is None:
        user_currency = (await session.execute(select(User.default_currency).where(User.id == user_id))).scalar_one()
        if hit.card is not None or candidates or any_cash or user_currency != this.currency:
            raise PairRefused("Pick the Cash account the money went to")
        chosen = Account(user_id=user_id, name="Cash", type="cash", currency=this.currency, opening_balance=0)
        session.add(chosen)
        await session.flush()
    original = await _snapshot(session, this)
    await _make_transfer(session, this, leg, this.source_account_id, chosen.id, this.total_amount, this.description)
    await session.execute(delete(TransactionComponent).where(TransactionComponent.transaction_id == this.id))
    this.pair_snapshot = {
        "rule": hit.rule, "reason": hit.reason, "auto": auto, "paired_at": now, "original": original,
        "one_sided": False, "with": chosen.name,
    }
    await clear_suggestions(session, user_id, this.id)
    await session.flush()
    if not hit.defer_cash:
        await cash.recompute(session, user_id, {chosen.id})
    return this, pair_record(this, hit, auto=auto, with_label=chosen.name, reward=None)


async def _make_transfer(
    session: AsyncSession, tx: Transaction, leg: Leg, source_id: uuid.UUID, destination_id: uuid.UUID,
    amount, description: str, moment_from: Transaction | None = None,
) -> None:
    tx.type = "transfer"
    tx.source_account_id = source_id
    tx.destination_account_id = destination_id
    tx.total_amount = amount
    tx.description = description[:500]
    if moment_from is not None:
        tx.date, tx.time_precision, tx.time_source = moment_from.date, moment_from.time_precision, moment_from.time_source
    await session.flush()


async def drop_reward(session: AsyncSession, tx: Transaction) -> None:
    """The small reward income a card payment booked goes with its transfer (deleted or undone)."""
    rid = (tx.pair_snapshot or {}).get("reward_tx_id")
    if rid:
        await session.execute(delete(Transaction).where(Transaction.id == uuid.UUID(rid), Transaction.user_id == tx.user_id))


# --------------------------------------------------------------------------- the hook


@dataclass
class Settled:
    transaction_id: uuid.UUID
    record: dict | None = None  # paired automatically
    suggested: Hit | None = None  # waits in Review


async def settle(
    session: AsyncSession, tx_id: uuid.UUID, *, allow_auto: bool = True, text: str = ""
) -> Settled | None:
    """After a debit or credit was booked: pair it, or suggest the pairing. The caller holds the user's lock.
    A pairing that was refused (something changed under us) leaves the transaction as it is."""
    tx = (await session.execute(select(Transaction).where(Transaction.id == tx_id))).scalar_one_or_none()
    if tx is None:
        return None
    await session.execute(delete(TransferSuggestion).where(TransferSuggestion.tx_id == tx.id))
    hit = await find_pair(session, tx, allow_auto=allow_auto, text=text)
    if hit is None:
        return None
    if hit.kind == "auto":
        try:
            async with session.begin_nested():
                survivor, record = await apply(session, tx.user_id, tx, hit, auto=True)
        except PairRefused:
            return None
        return Settled(survivor.id, record=record)
    await suggest(session, tx, hit)
    return Settled(tx.id, suggested=hit)
