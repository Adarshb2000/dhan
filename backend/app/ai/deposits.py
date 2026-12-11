"""Phase 19.2: booking a fixed deposit (FD) advice, funding it and maturing it. An FD is savings, never spending.

An advice (the OCR text of a receipt or PDF, or a mail body, see ``deposit_advice``) never takes the receipt or the
expense path. What happens to it:

1. It is read and checked (``deposit_advice.validate``). Anything that fails, or that could be a deposit already
   added, becomes a ``FixedDeposit`` in state ``review`` with its fields: nothing is booked, no account exists.
2. A checked advice makes one ``deposit`` account per FD and a ``FixedDeposit`` in state ``awaiting_source``.
3. The funding transfer, bank -> deposit, for the principal on the start date. When the bank debit is already
   there (exactly one: the exact principal, the start date plus or minus one Indian day, a bank account of the same
   bank when the advice names one, confirmed, not paired or split) the debit is CONVERTED into the transfer. When
   the debit comes later, the same rule runs the other way ("reverse link"): exactly one FD awaiting a source.
   Nothing is guessed: no debit, or more than one, leaves the FD ``awaiting_source`` and Review asks.
4. At maturity a credit to a bank account of exactly the maturity amount within 3 days of the maturity date becomes
   the principal transferred back plus the interest as income. "RENEW" in the maturity instruction means no credit
   is expected. A credit that looks like the deposit closing but does not fit is only flagged, for Review.

The advice is kept as receipt evidence (kind ``receipt``, method ``deposit``, link ``transfer_leg``) on the funding
transfer: a receipt row is already ignored by the bank-message matching and keys, and shows the file in Sources;
only receipt-to-receipt twin matching needed to learn to skip it. Every conversion keeps ``pair_snapshot`` with an
``original`` (what undo restores) and the ``fd_id``; undo is in ``app.deposits.service``.

Out of scope (to go in the release notes): a deposit that only appears as a bank sweep ("TRANSFER TO FD", an auto-sweep
SMS) with no advice is not recognised: it stays what the bank message says. A recurring deposit (RD) is never an advice.

All entry points run under the per-user duplicate lock, which the caller (or ``book``) takes first.
"""

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date as Date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import delete, false, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import numbers
from app.ai import deposit_advice as advice_rules
from app.ai import duplicates as dup
from app.ai import transfers
from app.ai.categorizer import income_fallback_path, load_leaf_paths
from app.ai.llm.base import LLMInvalidJSON, LLMProvider
from app.ai.parsing import day_stamp
from app.models import (
    Account, AITask, FixedDeposit, Transaction, TransactionComponent, TransactionEvidence, TransferSuggestion, User,
)
from app.transactions import service as tx_service
from app.transactions.schemas import TransactionCreate
from app.timeutil import IST, day_start

logger = logging.getLogger(__name__)

FUND_DAYS = 1  # the bank debit is on the start date, plus or minus one Indian day
MATURITY_DAYS = 3
INTEREST_PATH = "income/interest"
# Words a bank narration uses for a deposit. Recorded; required only when the amounts were not checked on an advice.
FD_WORDS = re.compile(r"\b(?:fd|td|fdr|tdr|term\s*deposit|fixed\s*deposit|deposit\s*booking|deposit\s*opening)\b", re.IGNORECASE)
CLOSE_WORDS = re.compile(
    r"\b(?:fd|td|fdr|tdr|term\s*deposit|fixed\s*deposit|premature|pre[\s-]*closure|maturity|matured|deposit\s*(?:closure|proceeds))\b",
    re.IGNORECASE,
)
INTEREST_WORDS = re.compile(r"\binterest\b|\bint\.?\s*(?:cr|pd|credit)\b|\btds\b", re.IGNORECASE)
MONEY = Decimal("0.01")


class DepositRefused(Exception):
    """The funding or the maturity cannot be made (any more): something changed since it was found."""


def auto_ok(tx: Transaction) -> bool:
    """A transaction a deposit may be linked to without the user: confirmed, or a statement row (the bank's own record,
    waiting in Review only because it was imported in bulk). A row the model read from a scanned PDF page (it carries a
    confidence) is never taken on its own."""
    return tx.status == "confirmed" or (
        tx.status == "pending_review" and tx.ai_source == "statement" and tx.ai_confidence is None  # not read from a scanned page by the model
    )


def ist_day(value: datetime) -> Date:
    return value.astimezone(IST).date()


def _money(value, currency: str = "INR") -> str:
    return transfers._money(Decimal(value), currency)


def display_date(day: Date) -> str:
    return f"{day.day:02d} {day.strftime('%b %Y')}"


# --------------------------------------------------------------------------- reading

async def read_advice(llm: LLMProvider | None, text: str, *, not_renewal: bool = False):
    """(advice, problems) for ``text``, or None when it is not an FD advice. The regex places the values; only when it
    cannot may the text model be asked, and its answer goes through the same checks. No database."""
    advice = advice_rules.read(text)
    if advice is None:
        return None
    if not advice.complete() and llm is not None:
        try:
            raw = await llm.generate_json(f"{advice_rules.FD_PROMPT}\n\nAdvice text:\n{text[:4000]}")
        except LLMInvalidJSON:
            raw = None
        except Exception:  # noqa: BLE001 - the model being down must not turn an advice into an expense
            logger.warning("fixed deposit model fallback failed", exc_info=True)
            raw = None
        model = advice_rules.llm_fields(raw, text)
        if model is not None:
            advice = advice_rules.merge_model(advice, model)
    if not_renewal:  # the user said "It's a new deposit": no renewal rule (heading or deposit number) applies
        advice.is_renewal, advice.force_new = False, True
    return advice, advice_rules.validate(advice, text)


def number_hash(number: str | None) -> str | None:
    """A keyed hash of the whole printed deposit number: the number itself is never stored."""
    return dup.keyed_hash("fdnum", number) if number else None


def same_deposit_number(fd: FixedDeposit, advice: advice_rules.Advice) -> bool:
    """The advice prints this deposit's number. The whole number's keyed hash decides when both sides have one;
    otherwise the last four digits AND the bank (a bank known on both sides must be the same one)."""
    if not advice.number_printed or not advice.number_last4 or fd.number_last4 != advice.number_last4:
        return False
    if fd.number_hash and advice.number_full:
        return fd.number_hash == number_hash(advice.number_full)
    if fd.bank_name and advice.bank_name and fd.bank_name != advice.bank_name:
        return False
    return True


def text_hash(text: str) -> str:
    return dup.keyed_hash("fd", " ".join(text.split()).casefold())


# --------------------------------------------------------------------------- the deposit account

async def _unique_name(session: AsyncSession, user_id: uuid.UUID, name: str) -> str:
    taken = set(
        (await session.execute(select(Account.name).where(Account.user_id == user_id, Account.name.like(f"{name[:90]}%")))).scalars()
    )
    if name not in taken:
        return name
    n = 2
    while f"{name} ({n})" in taken:
        n += 1
    return f"{name} ({n})"


def account_name(fd: FixedDeposit) -> str:
    """"<Bank> FD ••1234", or "<Bank> FD 04 Oct 2026" with no number ("Fixed deposit ..." when no bank is named)."""
    head = f"{fd.bank_name} FD" if fd.bank_name else "Fixed deposit"
    if fd.number_last4:
        return f"{head} \u2022\u2022{fd.number_last4}"[:100]
    return (f"{head} {display_date(fd.start_date)}" if fd.start_date is not None else head)[:100]


async def create_account(session: AsyncSession, fd: FixedDeposit) -> Account:
    account = Account(
        user_id=fd.user_id, name=await _unique_name(session, fd.user_id, account_name(fd)), type="deposit",
        currency=fd.currency, bank_name=fd.bank_name, opening_balance=0,
    )
    session.add(account)
    await session.flush()
    fd.account_id = account.id
    return account


# --------------------------------------------------------------------------- the task's record


def fd_record(fd: FixedDeposit, **extra) -> dict:
    out = {
        "fd_id": str(fd.id),
        "state": fd.status,
        "reason": fd.review_reason,
        "currency": fd.currency,
        "principal": None if fd.principal is None else str(fd.principal),
        "maturity_amount": None if fd.maturity_amount is None else str(fd.maturity_amount),
        "start_date": None if fd.start_date is None else fd.start_date.isoformat(),
        "maturity_date": None if fd.maturity_date is None else fd.maturity_date.isoformat(),
        "rate": None if fd.rate is None else str(fd.rate),
        "account_id": None if fd.account_id is None else str(fd.account_id),
        "renew": fd.renew,
        "renewal": fd.is_renewal,
    }
    out.update(extra)
    return out


async def sync_task(session: AsyncSession, fd: FixedDeposit) -> None:
    """The advice task's record follows the deposit's state (Processing shows it)."""
    if fd.advice_task_id is None:
        return
    task = (await session.execute(select(AITask).where(AITask.id == fd.advice_task_id, AITask.user_id == fd.user_id).with_for_update())).scalar_one_or_none()
    if task is None:
        return
    parsed = dict(task.parsed_result or {})
    old = dict(parsed.get("deposit") or {})
    parsed["deposit"] = {**old, **fd_record(fd), **{k: old[k] for k in ("removed_expense", "funding", "duplicate_of") if k in old}}
    task.parsed_result = parsed


# --------------------------------------------------------------------------- finding the debit


def _bank_key(name: str | None) -> str | None:
    return advice_rules._bank_of(name or "") if name else None


def _bank_ok(fd: FixedDeposit, account: Account) -> bool:
    """The advice names a bank: the account must be that bank. No bank named: any bank account."""
    if not fd.bank_name:
        return True
    want = _bank_key(fd.bank_name) or fd.bank_name.casefold()
    have = _bank_key(account.bank_name) or _bank_key(account.name)
    return have is not None and have.casefold() == want.casefold()


async def _leg_texts(session: AsyncSession, tx_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not tx_ids:
        return {}
    evidence = await transfers._primary_evidence(session, tx_ids)
    rows = (await session.execute(select(Transaction.id, Transaction.description, Transaction.notes).where(Transaction.id.in_(tx_ids)))).all()
    return {i: " ".join(p for p in (evidence[i].merchant if i in evidence else None, d, n) if p) for i, d, n in rows}


async def candidate_debits(
    session: AsyncSession, fd: FixedDeposit, *, confirmed_only: bool = True, marker_required: bool = False, include_declined: bool = False,
) -> list[tuple[Transaction, Account]]:
    """Bank debits that could have funded ``fd``: the exact principal, the start date plus or minus a day, nothing
    paired, split, matched to a receipt or waiting as a possible duplicate."""
    if fd.principal is None or fd.start_date is None:
        return []
    low, high = day_start(fd.start_date - timedelta(days=FUND_DAYS)), day_start(fd.start_date + timedelta(days=FUND_DAYS + 1))
    status_ok = (
        Transaction.status.in_(("confirmed",))
        | ((Transaction.status == "pending_review") & (Transaction.ai_source == "statement") & Transaction.ai_confidence.is_(None))
        if confirmed_only else Transaction.status.in_(("confirmed", "pending_review"))
    )
    rows = (
        await session.execute(
            select(Transaction, Account)
            .join(Account, Account.id == Transaction.source_account_id)
            .where(
                Transaction.user_id == fd.user_id,
                Transaction.type == "expense",
                status_ok,
                Transaction.currency == fd.currency,
                Transaction.total_amount == fd.principal,
                Transaction.date >= low,
                Transaction.date < high,
                Transaction.pair_snapshot.is_(None) | (Transaction.pair_snapshot["declined"].as_boolean().is_(True) if include_declined else false()),
                Transaction.ai_source.notin_(("receipt", "casino")),
                Account.type == "bank",
                Account.is_active.is_(True),
                Account.currency == fd.currency,
                ~transfers._blocked_condition(),
                ~Transaction.id.in_(select(TransferSuggestion.tx_id)),
            )
            .order_by(Transaction.date, Transaction.id)
        )
    ).all()
    rows = [(t, a) for t, a in rows if _bank_ok(fd, a)]
    if fd.status == "awaiting_source" and fd.funding_tx_id is None and fd.source_account_id is not None:
        rows = [(t, a) for t, a in rows if a.id == fd.source_account_id]  # the mail named the paying account
    if marker_required and rows:
        texts = await _leg_texts(session, [t.id for t, _ in rows])
        rows = [(t, a) for t, a in rows if FD_WORDS.search(texts.get(t.id, ""))]
    return rows


async def _competing(session: AsyncSession, fd: FixedDeposit) -> int:
    """Other deposits still waiting for a source with the same principal around the same days."""
    if fd.principal is None or fd.start_date is None:
        return 0
    return (
        await session.execute(
            select(func.count()).select_from(FixedDeposit).where(
                FixedDeposit.user_id == fd.user_id, FixedDeposit.id != fd.id, FixedDeposit.status == "awaiting_source",
                FixedDeposit.principal == fd.principal, FixedDeposit.currency == fd.currency,
                FixedDeposit.start_date.between(fd.start_date - timedelta(days=2 * FUND_DAYS), fd.start_date + timedelta(days=2 * FUND_DAYS)),
            )
        )
    ).scalar_one()


# --------------------------------------------------------------------------- funding


def transfer_record(tx: Transaction, fd: FixedDeposit, account: Account, *, rule: str, reason: str, auto: bool, with_label: str) -> dict:
    return {
        "transaction_id": str(tx.id), "rule": rule, "reason": reason, "auto": auto, "description": tx.description,
        "amount": str(Decimal(tx.total_amount).quantize(MONEY)), "currency": tx.currency, "date": tx.date.isoformat(),
        "with": with_label, "reward": None, "fd_id": str(fd.id),
    }


async def _advice_evidence(session: AsyncSession, fd: FixedDeposit, tx: Transaction, source_account_id: uuid.UUID | None) -> None:
    """The advice, as a source of the funding transfer. Receipt evidence with method 'deposit'."""
    if fd.advice_task_id is None:
        return
    existing = (
        await session.execute(
            select(TransactionEvidence.id).where(
                TransactionEvidence.task_id == fd.advice_task_id, TransactionEvidence.merge["deposit_advice"].as_boolean().is_(True)
            )
        )
    ).first()
    if existing is not None:
        return
    cand = dup.Candidate(
        user_id=fd.user_id, kind="receipt", amount=fd.principal, currency=fd.currency, direction="debit",
        account_id=source_account_id, occurred_at=day_stamp(fd.start_date), precision="day", time_source="receipt_print",
        method="deposit", task_id=fd.advice_task_id, merchant=(fd.bank_name or "Fixed deposit advice")[:500],
        file_sha256=fd.source_hash if fd.source_hash and len(fd.source_hash) == 64 else None,
    )
    row = dup.evidence_row(cand, tx.id, "transfer_leg")
    row.merge = {"deposit_advice": True, "fd": str(fd.id), "rule": "deposit_funding", "reason": "The fixed deposit advice"}
    session.add(row)
    await session.flush()


async def _lock_tx(session: AsyncSession, user_id: uuid.UUID, tx_id: uuid.UUID) -> Transaction | None:
    return (
        await session.execute(
            select(Transaction).where(Transaction.id == tx_id, Transaction.user_id == user_id)
            .with_for_update().execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _lock_fd(session: AsyncSession, user_id: uuid.UUID, fd_id: uuid.UUID) -> FixedDeposit | None:
    return (
        await session.execute(
            select(FixedDeposit).where(FixedDeposit.id == fd_id, FixedDeposit.user_id == user_id)
            .with_for_update().execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def fund_from_debit(
    session: AsyncSession, fd: FixedDeposit, debit_id: uuid.UUID, *, auto: bool, reason: str, check_candidates: bool = True,
) -> tuple[Transaction, dict]:
    """Convert the bank debit ``debit_id`` (an expense) into the funding transfer bank -> deposit for the principal.
    Under the user's lock. Raises DepositRefused, changing nothing, when anything is no longer true."""
    fd = await _lock_fd(session, fd.user_id, fd.id)
    if fd is None or fd.status != "awaiting_source" or fd.account_id is None or fd.principal is None or fd.start_date is None:
        raise DepositRefused("This deposit is not waiting for a source")
    tx = await _lock_tx(session, fd.user_id, debit_id)
    # A transaction whose pairing the user undid may be chosen again by the user, never automatically.
    declined = tx is not None and not auto and (tx.pair_snapshot or {}).get("declined") is True and len(tx.pair_snapshot) == 1
    if tx is None or tx.type != "expense" or (tx.pair_snapshot is not None and not declined) or tx.source_account_id is None:
        raise DepositRefused("That transaction can no longer be a deposit funding")
    if Decimal(tx.total_amount) != Decimal(fd.principal) or tx.currency != fd.currency:
        raise DepositRefused("The amount is not the deposit amount")
    if await transfers._blocked(session, tx.id):
        raise DepositRefused("That transaction is split, matched to a receipt or waiting as a possible duplicate")
    if auto and not auto_ok(tx):
        raise DepositRefused("That transaction still waits for your review")
    if not auto and tx.status not in ("confirmed", "pending_review"):
        raise DepositRefused("That transaction was discarded")
    source = (await session.execute(select(Account).where(Account.id == tx.source_account_id, Account.user_id == fd.user_id))).scalar_one_or_none()
    if source is None or source.type not in ("bank", "wallet", "cash") or not source.is_active or source.currency != fd.currency:
        raise DepositRefused("The paying account cannot fund a deposit")
    if auto and not (source.type == "bank" and _bank_ok(fd, source)):
        raise DepositRefused("The paying account is not a bank account of the deposit's bank")
    if check_candidates and auto:
        found = await candidate_debits(session, fd, marker_required=fd.validated_by != "advice")
        if [t.id for t, _ in found] != [tx.id] or await _competing(session, fd):
            raise DepositRefused("More than one debit or deposit could match")
    deposit = (await session.execute(select(Account).where(Account.id == fd.account_id))).scalar_one()
    now = datetime.now(timezone.utc).isoformat()
    original = await transfers._snapshot(session, tx)
    description = tx.description
    tx.type = "transfer"
    tx.destination_account_id = deposit.id
    tx.total_amount = fd.principal
    await session.flush()
    await session.execute(delete(TransactionComponent).where(TransactionComponent.transaction_id == tx.id))
    tx.pair_snapshot = {
        "rule": "deposit_funding", "reason": reason, "auto": auto, "paired_at": now, "original": original,
        "one_sided": False, "with_label": deposit.name, "fd_id": str(fd.id),
    }
    fd.status, fd.funding_tx_id, fd.source_account_id, fd.review_reason = "open", tx.id, source.id, None
    fd.updated_at = datetime.now(timezone.utc)
    await session.flush()
    await _advice_evidence(session, fd, tx, source.id)
    record = transfer_record(tx, fd, deposit, rule="deposit_funding", reason=reason, auto=auto, with_label=deposit.name)
    if tx.ai_task_id is not None:  # the bank message that made the debit says so (Processing shows it, with Undo)
        task = (await session.execute(select(AITask).where(AITask.id == tx.ai_task_id, AITask.user_id == fd.user_id).with_for_update())).scalar_one_or_none()
        if task is not None:
            parsed = dict(task.parsed_result or {})
            parsed["transfer_pair"] = record
            parsed.pop("transfer_undone", None)
            task.parsed_result = parsed
    await transfers.clear_suggestions(session, fd.user_id, tx.id)
    await sync_task(session, fd)
    await _record_funding_on_task(session, fd, record)
    await session.flush()
    return tx, record


async def _record_funding_on_task(session: AsyncSession, fd: FixedDeposit, record: dict) -> None:
    if fd.advice_task_id is None:
        return
    task = (await session.execute(select(AITask).where(AITask.id == fd.advice_task_id, AITask.user_id == fd.user_id).with_for_update())).scalar_one_or_none()
    if task is None:
        return
    parsed = dict(task.parsed_result or {})
    deposit = dict(parsed.get("deposit") or {})
    deposit["funding"] = record
    parsed["deposit"] = deposit
    parsed["transfer_pair"] = record
    parsed.pop("transfer_undone", None)
    task.parsed_result = parsed
    if task.linked_transaction_id is None:
        task.linked_transaction_id = uuid.UUID(record["transaction_id"])


async def fund_from_account(
    session: AsyncSession, fd: FixedDeposit, account_id: uuid.UUID, *, reason: str
) -> tuple[Transaction, dict]:
    """The user said which account paid, and no debit is in paisa for it: a new transfer account -> deposit, for the
    principal, on the start date (confirmed: the user chose it). Its snapshot has no ``original``: undo deletes it."""
    fd = await _lock_fd(session, fd.user_id, fd.id)
    if fd is None or fd.status != "awaiting_source" or fd.account_id is None or fd.principal is None or fd.start_date is None:
        raise DepositRefused("This deposit is not waiting for a source")
    source = (await session.execute(select(Account).where(Account.id == account_id, Account.user_id == fd.user_id, Account.is_active.is_(True)))).scalar_one_or_none()
    if source is None or source.type not in ("bank", "wallet", "cash") or source.currency != fd.currency:
        raise DepositRefused("Pick one of your bank, wallet or cash accounts in the deposit's currency")
    deposit = (await session.execute(select(Account).where(Account.id == fd.account_id))).scalar_one()
    user = (await session.execute(select(User).where(User.id == fd.user_id))).scalar_one()
    tx = await tx_service.create_transaction(
        session, fd.user_id,
        TransactionCreate(
            date=day_stamp(fd.start_date), description=f"Fixed deposit {deposit.name}"[:500], total_amount=fd.principal,
            currency=fd.currency, type="transfer", source_account_id=source.id, destination_account_id=deposit.id, components=[],
        ),
        user.default_currency, status="confirmed", ai_source="manual", time_precision="day", time_source="receipt_print",
        commit=False,
    )
    tx.pair_snapshot = {
        "rule": "deposit_funding", "reason": reason, "auto": False, "paired_at": datetime.now(timezone.utc).isoformat(),
        "original": None, "one_sided": False, "with_label": deposit.name, "fd_id": str(fd.id), "created": True,
    }
    fd.status, fd.funding_tx_id, fd.source_account_id, fd.review_reason = "open", tx.id, source.id, None
    fd.updated_at = datetime.now(timezone.utc)
    await session.flush()
    await _advice_evidence(session, fd, tx, source.id)
    record = transfer_record(tx, fd, deposit, rule="deposit_funding", reason=reason, auto=False, with_label=deposit.name)
    await sync_task(session, fd)
    await _record_funding_on_task(session, fd, record)
    await session.flush()
    return tx, record


# --------------------------------------------------------------------------- the pipeline entry


@dataclass
class Booked:
    result: dict
    confidence: float
    linked: uuid.UUID | None


async def set_aside_receipt_expense(session: AsyncSession, task: AITask) -> dict | None:
    """An advice processed again that once became a receipt expense: that expense never was spending. It is set aside
    (discarded, nothing deleted) and recorded so it can be restored. Only the untouched expense this task made, with
    no splits, that is not merged into a bank transaction."""
    if task.linked_transaction_id is None:
        return None
    tx = (
        await session.execute(
            select(Transaction).where(Transaction.id == task.linked_transaction_id, Transaction.user_id == task.user_id)
            .with_for_update().execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if tx is None or tx.type != "expense" or tx.ai_source != "receipt" or tx.ai_task_id != task.id or tx.status == "discarded":
        return None
    if await transfers._blocked(session, tx.id) or tx.pair_snapshot is not None:
        return None
    record = {
        "transaction_id": str(tx.id), "status_before": tx.status, "amount": str(Decimal(tx.total_amount).quantize(MONEY)),
        "currency": tx.currency, "description": tx.description, "restored": False,
    }
    tx.status = "discarded"
    await session.flush()
    return record


def _apply_fields(fd: FixedDeposit, advice: advice_rules.Advice) -> None:
    fd.principal, fd.start_date, fd.maturity_date = advice.principal, advice.start_date, advice.maturity_date
    fd.maturity_amount, fd.rate = advice.maturity_amount, advice.rate
    fd.period_text = (advice.period_text or "")[:60] or None
    fd.number_last4, fd.bank_name = advice.number_last4, advice.bank_name
    fd.number_hash = number_hash(advice.number_full) if advice.number_printed else None
    fd.maturity_instruction = (advice.instruction or "")[:120] or None
    fd.renew = advice.renew
    fd.interest_payout = advice.interest_paid_out


async def _find_copy(session: AsyncSession, user_id: uuid.UUID, advice: advice_rules.Advice, source_hash: str | None) -> tuple[FixedDeposit | None, str | None]:
    """An FD already added that this advice is a copy of ('exact': the same file or text, or the same number, amount
    and start date) or might be ('possible': the same amounts and dates and nothing that tells two deposits apart)."""
    rows = (await session.execute(select(FixedDeposit).where(FixedDeposit.user_id == user_id).order_by(FixedDeposit.created_at))).scalars().all()
    for fd in rows:
        if source_hash and fd.source_hash == source_hash:
            return fd, "exact"
    for fd in rows:
        same_terms = (
            fd.principal == advice.principal and fd.start_date == advice.start_date and fd.maturity_date == advice.maturity_date
            and fd.maturity_amount == advice.maturity_amount
        )
        if not same_terms:
            continue
        if fd.number_last4 and advice.number_last4:
            if fd.number_last4 != advice.number_last4:
                continue  # two printed numbers that differ: two deposits
            if fd.number_hash and advice.number_full and fd.number_hash != number_hash(advice.number_full):
                continue  # the same last four of two different whole numbers
            if advice.number_printed:  # the same deposit number, read from a deposit label of the text: the same deposit
                return fd, "exact"
        return fd, "possible"
    return None, None


async def book(
    session: AsyncSession, task: AITask, advice: advice_rules.Advice, problems: list[str], *, source_hash: str | None,
    extra: dict | None = None, text: str = "",
) -> Booked:
    """Book a detected advice. Never an expense. Takes the user's duplicate lock FIRST (held until the task's DB
    transaction ends). ``extra`` goes into the task's result (filename, attachments of a mail...)."""
    await dup.lock_user(session, task.user_id, timeout=dup.WORKER_LOCK_TIMEOUT)
    result = dict(extra or {})
    removed = await set_aside_receipt_expense(session, task)
    fields = advice_rules.fields_dict(advice)
    # Processed again: an earlier reading of this task is replaced, not added to.
    previous = (await session.execute(select(FixedDeposit).where(FixedDeposit.advice_task_id == task.id, FixedDeposit.user_id == task.user_id).with_for_update())).scalars().all()
    for old in previous:
        if old.status in ("review", "awaiting_source") and old.funding_tx_id is None:
            if old.account_id is not None:
                await session.execute(delete(Account).where(Account.id == old.account_id, Account.user_id == task.user_id))
            await session.delete(old)
        else:
            old.advice_task_id = None
    await session.flush()
    copy_of, how = await _find_copy(session, task.user_id, advice, source_hash) if advice.complete() else (None, None)
    if not (copy_of is not None and how == "exact") and not advice.force_new:
        # The deposit number printed on the advice is a deposit the user already has: it renews that deposit, with or
        # without a heading that says so. A number nobody has is a new deposit, unless the heading says renewal.
        target = await _number_target(session, task.user_id, advice)
        if target is not None:
            advice.is_renewal = True
        if advice.is_renewal:
            return await _book_renewal(session, task, advice, problems, source_hash, fields, result, removed, target)
    if copy_of is not None and how == "exact":
        result["deposit"] = {**fd_record(copy_of), "state": "duplicate", "duplicate_of": str(copy_of.id), "fields": fields,
                             "reason": "The same fixed deposit as one already added: the same file, or the same number, amount and dates.",
                             **({"removed_expense": removed} if removed else {})}
        return Booked(result, 0.99, None)
    fd = FixedDeposit(
        user_id=task.user_id, status="review", advice_task_id=task.id, source_hash=source_hash, review_fields=fields,
        currency="INR",
    )
    _apply_fields(fd, advice)
    session.add(fd)
    reason = None
    if problems:
        reason = "Fixed deposit advice, check the amounts. " + " ".join(problems)
    elif copy_of is not None:
        reason = (
            "Fixed deposit advice, check the amounts. It has the same amounts and dates as a deposit already added and nothing "
            "tells the two apart: is it a second deposit or the same one again?"
        )
    fd.review_reason = reason
    payer = await paying_account(session, task.user_id, text)
    if payer is not None:  # the mail says where the money came from: pre-selected, not yet a funding
        fd.source_account_id = payer.id
    await session.flush()
    if reason is not None:
        result["deposit"] = {**fd_record(fd), "fields": fields, **({"removed_expense": removed} if removed else {})}
        return Booked(result, 0.5, None)
    fd.status, fd.validated_by = "awaiting_source", "advice"
    # A renewal heading AND a new-deposit marker, and no number of the user's own: the marker decided, not the user. The
    # deposit is made but no existing debit is taken as its funding (a renewal moves no money; an equal debit to somebody
    # else must not become a transfer): Review asks which debit paid for it.
    unsure = advice.renewal_cue and advice.new_marker and not advice.force_new
    if unsure:
        fd.validated_by = "unsure"
        fd.review_reason = (
            "This advice says both renewal and new deposit. It is added as a new deposit: choose the debit that paid for it."
        )
    await create_account(session, fd)
    await session.flush()
    result["deposit"] = {**fd_record(fd), "fields": fields, **({"removed_expense": removed} if removed else {})}
    task.parsed_result = result  # sync_task below reads the task's record
    linked = None
    try:
        async with session.begin_nested():
            linked = None if unsure else await try_fund_existing_debit(session, fd)
    except DepositRefused:
        linked = None
    await session.refresh(fd)
    result["deposit"] = {**result["deposit"], **fd_record(fd)}
    if linked is not None:
        result["deposit"]["funding"] = linked[1]
        result["transfer_pair"] = linked[1]
    return Booked(result, 0.99, linked[0].id if linked else None)


async def _number_target(session: AsyncSession, user_id: uuid.UUID, advice: advice_rules.Advice) -> FixedDeposit | None:
    """The one open deposit whose number the advice prints."""
    if not advice.number_printed or not advice.number_last4:
        return None
    rows = (await session.execute(select(FixedDeposit).where(
        FixedDeposit.user_id == user_id, FixedDeposit.status == "open", FixedDeposit.is_renewal.is_(False),
        FixedDeposit.number_last4 == advice.number_last4))).scalars().all()
    found = [f for f in rows if same_deposit_number(f, advice)]
    return found[0] if len(found) == 1 else None


async def _renewal_target(session: AsyncSession, user_id: uuid.UUID, advice: advice_rules.Advice) -> FixedDeposit | None:
    """The open deposit a renewal advice renews: the same deposit number, else exactly one whose maturity amount is the
    new principal on about the old maturity date. None when not exactly one."""
    open_fds = (await session.execute(select(FixedDeposit).where(
        FixedDeposit.user_id == user_id, FixedDeposit.status == "open", FixedDeposit.is_renewal.is_(False)))).scalars().all()
    if advice.number_printed and advice.number_last4:
        found = [f for f in open_fds if same_deposit_number(f, advice)]
        if len(found) == 1:
            return found[0]
    if advice.principal is None or advice.start_date is None:
        return None
    found = [
        f for f in open_fds
        if f.maturity_amount == advice.principal and f.maturity_date is not None and abs((advice.start_date - f.maturity_date).days) <= 5
        and not (advice.number_printed and f.number_last4 and not same_deposit_number(f, advice))  # a number that is another deposit's
    ]
    return found[0] if len(found) == 1 else None


async def _book_renewal(session, task, advice, problems, source_hash, fields, result, removed, target=None) -> Booked:
    """A renewal advice moves no money. It never makes a deposit that waits for a source and never a transfer: it goes
    to Review as "Renewal of <FD>?" (or, with no deposit found, asks which one), where the user applies it."""
    if target is None:
        target = await _renewal_target(session, task.user_id, advice)
    fd = FixedDeposit(
        user_id=task.user_id, status="review", advice_task_id=task.id, source_hash=source_hash, review_fields=fields,
        currency="INR", is_renewal=True, renewal_of=None if target is None else target.id,
    )
    _apply_fields(fd, advice)
    session.add(fd)
    name = None
    if target is not None:
        name = (await session.execute(select(Account.name).where(Account.id == target.account_id))).scalar_one_or_none() if target.account_id else None
    fd.review_reason = (
        f"Renewal of {name or 'a fixed deposit'}? This advice renews a deposit: no money moves and no new deposit is made."
        if target is not None
        else (
            "This looks like a renewal advice, but no open deposit of yours matches it. If it renews one of your deposits, say which. "
            "If it is a new deposit, tap \u201cIt\u2019s a new deposit\u201d: a new deposit account is created and the debit that paid for it is looked for. "
            "Nothing moves until you answer."
        )
    )
    if problems:
        fd.review_reason += " Check the amounts: " + " ".join(problems)
    await session.flush()
    result["deposit"] = {**fd_record(fd), "fields": fields, **({"removed_expense": removed} if removed else {})}
    return Booked(result, 0.5, None)


async def try_fund_existing_debit(session: AsyncSession, fd: FixedDeposit) -> tuple[Transaction, dict] | None:
    """The advice is in and the debit may already be: exactly one candidate and no rival deposit funds it, automatically."""
    marker_required = fd.validated_by != "advice"
    found = await candidate_debits(session, fd, marker_required=marker_required)
    if len(found) != 1 or await _competing(session, fd):
        if len(await candidate_debits(session, fd, confirmed_only=False)) > 1 or await _competing(session, fd):
            fd.review_reason = "More than one debit or deposit of this amount fits. Choose the debit that paid for this deposit."
        return None
    tx, bank = found[0]
    why = f"The fixed deposit advice and a debit of {_money(tx.total_amount, tx.currency)} from {bank.name} on {display_date(ist_day(tx.date))}"
    if marker_required:
        why += ", whose narration mentions a deposit"
    return await fund_from_debit(session, fd, tx.id, auto=True, reason=why)


async def sweep_awaiting(session: AsyncSession, user_id: uuid.UUID) -> list[uuid.UUID]:
    """After a statement or a mail import: every deposit still waiting for its debit looks for it again, in its own
    savepoint (one that cannot be funded changes nothing). Returns the funding transactions' ids. The caller holds the user's lock."""
    ids = (
        await session.execute(
            select(FixedDeposit.id).where(
                FixedDeposit.user_id == user_id, FixedDeposit.status == "awaiting_source", FixedDeposit.account_id.is_not(None),
                FixedDeposit.validated_by.is_distinct_from("unsure"),
            ).order_by(FixedDeposit.created_at, FixedDeposit.id)
        )
    ).scalars().all()
    funded: list[uuid.UUID] = []
    for fd_id in ids:
        try:
            async with session.begin_nested():
                fd = await _lock_fd(session, user_id, fd_id)
                if fd is not None and fd.status == "awaiting_source":
                    found = await try_fund_existing_debit(session, fd)
                    if found is not None:
                        funded.append(found[0].id)
        except DepositRefused:
            continue
    return funded


async def sweep_if_waiting(session_maker, user_id: uuid.UUID) -> None:
    """After the worker books a message: only when this user has a deposit waiting for its debit, look again. Own
    session, never raises (the message is already committed)."""
    try:
        async with session_maker() as session:
            waiting = (
                await session.execute(  # the sweep's own filters: nothing to do when it would skip them all
                    select(FixedDeposit.id).where(
                        FixedDeposit.user_id == user_id, FixedDeposit.status == "awaiting_source",
                        FixedDeposit.account_id.is_not(None), FixedDeposit.validated_by.is_distinct_from("unsure"),
                    ).limit(1)
                )
            ).first()
            if waiting is None:
                return
            await dup.lock_user(session, user_id, timeout=dup.WORKER_LOCK_TIMEOUT)
            await sweep_awaiting(session, user_id)
            await session.commit()
    except dup.LockBusy:  # a long import holds the lock: it sweeps when it finishes
        return
    except Exception as exc:  # noqa: BLE001 - class name only
        logger.warning("deposit sweep after a message failed: %s", exc.__class__.__name__)


async def process_text(
    session: AsyncSession, task: AITask, text: str, llm: LLMProvider | None, *, source_hash: str | None, extra: dict | None = None,
    not_renewal: bool = False,
) -> Booked | None:
    """The OCR text of a receipt, or a mail body. None when it is not an FD advice (the caller continues as before)."""
    read = await read_advice(llm, text, not_renewal=not_renewal)
    if read is None:
        return None
    advice, problems = read
    return await book(session, task, advice, problems, source_hash=source_hash, extra=extra, text=text)


_PAYING = re.compile(r"(?:debited|debit|paid|payment)[^.\n]{0,80}?(?:a/c|acct|account)\s*(?:no\.?)?\s*[Xx*\u2022]*\s*(\d{4})\b", re.IGNORECASE)


async def paying_account(session: AsyncSession, user_id: uuid.UUID, text: str) -> Account | None:
    """The user's bank account a mail says the money was debited from (its a/c last four), when exactly one active bank
    account ends in those four digits. It only pre-selects the account in Review and narrows the debit search."""
    m = _PAYING.search(text or "")
    if m is None:
        return None
    found = (await session.execute(select(Account).where(
        Account.user_id == user_id, Account.type == "bank", Account.is_active.is_(True), numbers.matches_last_four(m.group(1))))).scalars().all()
    return found[0] if len(found) == 1 else None


# --------------------------------------------------------------------------- the debit comes later (reverse link)


async def link_debit(session: AsyncSession, tx: Transaction, text: str = "") -> dict | None:
    """A bank debit was just booked: is it the funding of exactly one deposit waiting for a source? Converts it, and
    returns the record for the message's task. The caller holds the user's lock."""
    if tx.type != "expense" or not auto_ok(tx) or tx.pair_snapshot is not None or tx.ai_source in ("receipt", "casino"):
        return None
    low, high = tx.total_amount, tx.total_amount
    fds = (
        await session.execute(
            select(FixedDeposit).where(
                FixedDeposit.user_id == tx.user_id, FixedDeposit.status == "awaiting_source", FixedDeposit.principal == low,
                FixedDeposit.currency == tx.currency,
                FixedDeposit.start_date.between(ist_day(tx.date) - timedelta(days=FUND_DAYS), ist_day(tx.date) + timedelta(days=FUND_DAYS)),
            )
        )
    ).scalars().all()
    if len(fds) != 1:
        return None
    fd = fds[0]
    if fd.validated_by == "unsure":  # the user chooses the debit
        return None
    if fd.validated_by != "advice" and not FD_WORDS.search(text or ""):
        return None
    try:
        async with session.begin_nested():
            bank = (await session.execute(select(Account).where(Account.id == tx.source_account_id))).scalar_one_or_none()
            why = (
                f"The fixed deposit advice and a debit of {_money(tx.total_amount, tx.currency)} from "
                f"{bank.name if bank else 'your account'} on {display_date(ist_day(tx.date))}"
            )
            if fd.validated_by != "advice":
                why += ", whose narration mentions a deposit"
            _, record = await fund_from_debit(session, fd, tx.id, auto=True, reason=why)
    except DepositRefused:
        return None
    return record


# --------------------------------------------------------------------------- maturity


async def _interest_category(session: AsyncSession, user_id: uuid.UUID) -> uuid.UUID | None:
    leaves = await load_leaf_paths(session, user_id, "income")
    if INTEREST_PATH in leaves:
        return leaves[INTEREST_PATH]
    fallback = income_fallback_path(leaves)
    return leaves[fallback] if fallback else None


async def _open_funded(session: AsyncSession, user_id: uuid.UUID, currency: str) -> list[FixedDeposit]:
    return list(
        (
            await session.execute(
                select(FixedDeposit).where(
                    FixedDeposit.user_id == user_id, FixedDeposit.status.in_(("open", "closed")),
                    FixedDeposit.funding_tx_id.is_not(None), FixedDeposit.maturity_tx_id.is_(None), FixedDeposit.is_renewal.is_(False),
                    FixedDeposit.currency == currency,
                ).order_by(FixedDeposit.maturity_date, FixedDeposit.id)
            )
        ).scalars()
    )


def _pays_to(fd: FixedDeposit, bank: Account) -> bool:
    return (fd.source_account_id is None or fd.source_account_id == bank.id) and _bank_ok(fd, bank)


async def mature_with_credit(
    session: AsyncSession, fd: FixedDeposit, credit_id: uuid.UUID, *, auto: bool, reason: str
) -> tuple[Transaction, dict]:
    """The credit ``credit_id`` (income to a bank account) is the deposit paid out: the principal goes back from the deposit
    account as a transfer and the rest is interest income. Raises DepositRefused, changing nothing, when not true."""
    fd = await _lock_fd(session, fd.user_id, fd.id)
    if fd is None or fd.status not in ("open", "closed") or fd.account_id is None or fd.principal is None or fd.funding_tx_id is None or fd.maturity_tx_id is not None:
        raise DepositRefused("This deposit is not open")
    tx = await _lock_tx(session, fd.user_id, credit_id)
    if tx is None or tx.type != "income" or tx.pair_snapshot is not None or tx.destination_account_id is None or tx.currency != fd.currency:
        raise DepositRefused("That transaction can no longer be a deposit payout")
    if await transfers._blocked(session, tx.id):
        raise DepositRefused("That transaction is split, matched to a receipt or waiting as a possible duplicate")
    if auto and not auto_ok(tx):
        raise DepositRefused("That transaction still waits for your review")
    credit = Decimal(tx.total_amount)
    if auto and credit != Decimal(fd.maturity_amount):
        raise DepositRefused("The amount is not the maturity amount")
    if credit < Decimal(fd.principal):
        raise DepositRefused("The credit is less than the deposit; book this one by hand")
    bank = (await session.execute(select(Account).where(Account.id == tx.destination_account_id, Account.user_id == fd.user_id))).scalar_one_or_none()
    if bank is None or bank.type != "bank" or not bank.is_active or bank.currency != fd.currency:
        raise DepositRefused("The credited account is not a bank account")
    interest = credit - Decimal(fd.principal)
    category_id = None
    if interest > 0:
        category_id = await _interest_category(session, fd.user_id)
        if category_id is None:
            raise DepositRefused("There is no income category for the interest")
    deposit = (await session.execute(select(Account).where(Account.id == fd.account_id))).scalar_one()
    now = datetime.now(timezone.utc).isoformat()
    original = await transfers._snapshot(session, tx)
    snapshot = {
        "rule": "deposit_maturity", "reason": reason, "auto": auto, "paired_at": now, "original": original,
        "one_sided": False, "with_label": deposit.name, "fd_id": str(fd.id),
    }
    tx.type, tx.source_account_id, tx.destination_account_id, tx.total_amount = "transfer", deposit.id, bank.id, fd.principal
    await session.flush()
    await session.execute(delete(TransactionComponent).where(TransactionComponent.transaction_id == tx.id))
    if interest > 0:
        income = Transaction(
            user_id=fd.user_id, date=tx.date, description=f"Interest on {deposit.name}"[:500], total_amount=interest,
            currency=tx.currency, exchange_rate=tx.exchange_rate, type="income", destination_account_id=bank.id,
            status=tx.status, ai_source=tx.ai_source, time_precision=tx.time_precision, time_source=tx.time_source,
            statement_import_id=tx.statement_import_id, pair_snapshot={"reward_of": str(tx.id)},
        )
        session.add(income)
        await session.flush()
        session.add(TransactionComponent(transaction_id=income.id, category_id=category_id, amount=interest))
        snapshot["reward_tx_id"], snapshot["interest"] = str(income.id), str(interest)
    tx.pair_snapshot = snapshot
    fd.status, fd.maturity_tx_id, fd.closure_tx_id = "matured", tx.id, None
    snapshot["fd_status_before"] = "closed" if (fd.undo_state or {}).get("closed") else "open"
    tx.pair_snapshot = snapshot
    fd.updated_at = datetime.now(timezone.utc)
    await session.flush()
    record = transfer_record(tx, fd, bank, rule="deposit_maturity", reason=reason, auto=auto, with_label=deposit.name)
    record["interest"] = str(interest)
    if tx.ai_task_id is not None:
        task = (await session.execute(select(AITask).where(AITask.id == tx.ai_task_id, AITask.user_id == fd.user_id).with_for_update())).scalar_one_or_none()
        if task is not None:
            parsed = dict(task.parsed_result or {})
            parsed["transfer_pair"] = record
            parsed.pop("transfer_undone", None)
            task.parsed_result = parsed
    await transfers.clear_suggestions(session, fd.user_id, tx.id)
    await sync_task(session, fd)
    await session.flush()
    return tx, record


async def link_credit(session: AsyncSession, tx: Transaction, text: str = "") -> dict | None:
    """A credit was just booked. Is it the payout of exactly one open deposit (the exact maturity amount within 3 days
    of its maturity date, no RENEW)? Then it becomes the principal back plus interest. Otherwise, when it looks like a
    deposit closing, flag it for Review. Returns a record for the message's task, or None. The caller holds the lock."""
    if tx.type != "income" or tx.pair_snapshot is not None or tx.destination_account_id is None or tx.ai_source in ("receipt", "casino"):
        return None
    bank = (await session.execute(select(Account).where(Account.id == tx.destination_account_id))).scalar_one_or_none()
    if bank is None or bank.type != "bank":
        return None
    fds = [fd for fd in await _open_funded(session, tx.user_id, tx.currency) if _pays_to(fd, bank)]
    if not fds:
        return None
    day = ist_day(tx.date)
    exact = [fd for fd in fds if Decimal(fd.maturity_amount) == Decimal(tx.total_amount)]
    on_time = [fd for fd in exact if not fd.renew and abs((day - fd.maturity_date).days) <= MATURITY_DAYS]
    if len(on_time) == 1 and auto_ok(tx) and len(exact) == 1:
        fd = on_time[0]
        deposit = (await session.execute(select(Account.name).where(Account.id == fd.account_id))).scalar_one_or_none()
        why = (
            f"A credit of {_money(tx.total_amount, tx.currency)} on {display_date(day)}, the maturity amount of "
            f"{deposit or 'the deposit'}, due {display_date(fd.maturity_date)}"
        )
        try:
            async with session.begin_nested():
                _, record = await mature_with_credit(session, fd, tx.id, auto=True, reason=why)
            return record
        except DepositRefused:
            pass
    # Not an automatic payout. Flag a credit that looks like one deposit closing: the exact maturity amount off its date
    # (or with RENEW), or a narration that says deposit, premature or maturity.
    # An interest credit ("interest credited for FD ...") is income, whatever else it says; so is every credit of a
    # deposit that pays its interest out during the term, unless it is exactly the maturity amount.
    by_words = [
        fd for fd in fds
        if len(fds) == 1 and CLOSE_WORDS.search(text or "") and not INTEREST_WORDS.search(text or "") and not fd.interest_payout
    ]
    pick = exact if len(exact) == 1 else ([] if exact else by_words)
    if len(pick) == 1 and pick[0].closure_tx_id is None and Decimal(tx.total_amount) >= Decimal(pick[0].principal):
        fd = pick[0]
        fd.closure_tx_id = tx.id
        await session.flush()
        return {"closure_of": str(fd.id), "transaction_id": str(tx.id)}
    return None
