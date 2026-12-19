"""Order mails (Phase 22.21): a mail that reports a payment but names no card or account.

A Swiggy or Zomato mail says what was ordered and paid, but not WITH what. It is not a bank alert to book on an account:
it is the story of a payment some bank, card or wallet message already reported (or will). So it is read like a receipt: the
mail files a child receipt task (no file, ``order_mail``) and that task goes through the receipt rules of Phase 22.19 (the
shared ``transaction_matcher.decide``): obvious matches merge on their own, plausible ones wait in Review as possible
matches, and one with no payment yet waits as ``awaiting_payment`` until the debit arrives (``reverse_link`` picks it up
the same way it picks up any receipt that arrived first). The mail itself stays the evidence: Review shows its Inbox message.

A credit (a refund), a read that carries a number no account has, a model that doubted it, and a mail with a receipt
file attached are never filed here: they keep their old path.

Nothing here logs a merchant, an amount or a message.
"""

import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import duplicates as dup
from app.ai import purchase
from app.ai import transaction_matcher as matcher
from app.ai.parsing import IST
from app.models import AITask, Transaction

FLAG = "order_mail"  # on the child receipt task's result
PARENT = "parent_task_id"  # the child's mail task
CHILD = "order_receipt_id"  # the mail task's child
REASON = "awaiting_payment"
WAITING_TEXT = (
    "An order mail with no card or account number. It joins its payment when the bank or wallet message arrives."
)


def state_text(state: str) -> str:
    """One line for an order mail's state (merged | possible | waiting | dismissed), shared by Processing and the Inbox."""
    return {
        "merged": "An order mail: matched to its payment automatically",
        "possible": "An order mail: possibly the payment you made, waiting in Review for your answer",
        "dismissed": "An order mail: not matched to a payment",
        "joined": "An order mail: the same purchase as another mail or receipt, kept with its payment",
    }.get(state, "An order mail with no card or account number. It joins its payment when the bank or wallet message arrives")


async def states(session: AsyncSession, user_id: uuid.UUID, tasks: list[AITask]) -> dict[uuid.UUID, str]:
    """The shown state of each order mail among ``tasks`` (Phase 22.25), keyed by the mail task's id. It is read from the
    child receipt task, which changes as the payment books or the owner answers in Review; the ``order_state`` stored when
    the mail was filed is only the fallback when the child is gone. One query for the whole page, owner-scoped."""
    wanted: dict[uuid.UUID, str] = {}  # child id -> mail task id
    out: dict[uuid.UUID, str] = {}
    for t in tasks:
        parsed = t.parsed_result or {}
        stored = parsed.get("order_state")
        if stored:
            out[t.id] = stored
        try:
            wanted[uuid.UUID(str(parsed[CHILD]))] = t.id
        except (KeyError, ValueError):
            pass
    if not wanted:
        return out
    rows = await session.execute(
        select(
            AITask.id, AITask.matched_transaction_id, AITask.parsed_result["dismissed"].astext,
            AITask.parsed_result["merge"]["merged"].astext,
            AITask.parsed_result["unlinked_reason"].astext, AITask.parsed_result[purchase.JOINED]["to"].astext,
        ).where(AITask.user_id == user_id, AITask.type == "receipt", AITask.id.in_(list(wanted)))
    )
    for child_id, matched, dismissed, merged, reason, joined in rows:
        if dismissed == "true":
            state = "dismissed"
        elif joined is not None:
            state = "joined"
        elif matched is not None and merged == "true":
            state = "merged"
        elif matched is not None and reason is None:  # an undone merge keeps its transaction but waits again
            state = "possible"
        else:
            state = "waiting"
        out[wanted[child_id]] = state
    return out


# What a bank prints where a merchant's name should be: a UPI handle, a rail prefix.
_BANK_WORDS = re.compile(r"@|^\s*(?:UPI|IMPS|NEFT|RTGS|NACH|ACH|POS|ECOM|PUR|ATM|IB)\b|^\s*\d{6,}", re.IGNORECASE)


def is_order_read(
    *, task_type: str, direction: str | None, last_four: str | None, reason: str | None, model_says_no: bool, reward: bool,
    has_receipt_attachment: bool,
) -> bool:
    """A debit mail that names no number and found no account: an order mail."""
    return (
        task_type == "email"
        and direction == "debit"
        and not last_four
        and reason == "no_account_match"
        and not model_says_no
        and not reward
        and not has_receipt_attachment
    )


def describes_bank_words(tx: Transaction, source_merchant_known: bool, *, edited: bool) -> bool:
    """The transaction's description is the bank's words (a UPI handle, a rail prefix), or the fallback a message with
    no merchant got (its subject) on a transaction nobody changed since (``edited``: updated after it was made). Never a
    description the user wrote: a typed one carries no bank mark, and typing it marks the transaction edited."""
    if tx.ai_source not in ("sms", "email", "statement"):
        return False
    if _BANK_WORDS.search(tx.description or ""):
        return True
    return tx.ai_source in ("sms", "email") and not source_merchant_known and not edited


async def source_merchant_known(session: AsyncSession, tx: Transaction) -> bool:
    """Did the message that made this transaction name a merchant? (When it did not, the description is a fallback.)"""
    if tx.ai_task_id is None:
        return True
    parsed = (await session.execute(select(AITask.parsed_result).where(AITask.id == tx.ai_task_id))).scalar_one_or_none()
    return bool((parsed or {}).get("merchant"))


def _printed_time(moment: datetime, precision: str) -> str | None:
    if precision not in matcher.TIMED:
        return None
    return moment.astimezone(IST).strftime("%H:%M")


async def file(
    session: AsyncSession, task: AITask, result: dict, *, store: str, amount: Decimal, currency: str, moment: datetime,
    precision: str, rrn: str | None, category_path: str, category_id: uuid.UUID, category_source: str, confidence: float,
    shop_known: bool = True, doubted_number: str | None = None,
) -> dict | None:
    """File the order mail's child receipt and match it. Returns the fields to add to the mail's own result:
    ``receipt_task_ids``, ``order_receipt_id`` and ``order_state`` (merged | possible | waiting). Flushes only. The caller
    holds the user's duplicate lock and a savepoint.

    ``doubted_number``: an old read gave a card number no account has, and its text is sealed, so nobody can check that the
    mail printed it (22.27). Such a mail is only ever offered beside a payment of the same amount at the same shop. With none
    it is not filed (None): it keeps waiting for an account, as a real card's mail must."""
    if task.status != "completed":  # a re-check from Review holds the user's lock already
        await dup.lock_task(session, task)
    day = moment.astimezone(IST).date()
    child_result: dict = {
        FLAG: True,
        PARENT: str(task.id),
        "store_name": store[:500],
        "date": day.isoformat(),
        "total_amount": str(amount),
        "currency": currency,
        "confidence": confidence,
        "category_source": category_source,
        "items": [{"description": store[:255], "category_path": category_path, "category_id": str(category_id), "amount": str(amount)}],
    }
    printed = _printed_time(moment, precision)
    if printed is not None:
        child_result["printed_time"] = printed
    if rrn:
        child_result["rrn"] = rrn
    for key in ("sender_group", "verified_sender", purchase.REFS, purchase.APART, purchase.TOKEN):
        if result.get(key):
            child_result[key] = result[key]
    if not shop_known:
        child_result["shop_unknown"] = True  # ``store`` is the mail's subject: it names no shop
    candidates = await matcher.find_candidates(session, task.user_id, amount, day, currency=currency)
    if doubted_number is not None:
        child_result["card_last_four"] = doubted_number
        candidates = [c for c in candidates if abs(c.total_amount - amount) < matcher.ROUNDING and shop_known and matcher.same_shop(store, c.name)]
        if not candidates:
            return None

    child = AITask(
        id=uuid.uuid4(), user_id=task.user_id, type="receipt", status="completed", model="text", priority=task.priority,
        confidence=confidence, processed_at=datetime.now(timezone.utc), mail_import_id=task.mail_import_id,
        parsed_result=dict(child_result),  # a copy: the dict below is changed in place, and the task must see that as a change
    )
    session.add(child)
    await session.flush()

    placed = await purchase.place(session, child, child_result)
    free = any(abs(c.total_amount - amount) < matcher.ROUNDING for c in candidates)
    if doubted_number is None and await purchase.join_settled(session, child, child_result, placed, free_payment=free):
        return {"receipt_task_ids": [str(child.id)], CHILD: str(child.id), "order_state": "joined"}
    decision = matcher.decide(matcher.facts_from_result(child_result, amount, day), candidates)
    decision = matcher.for_group(decision, child, placed.mates, candidates)
    if doubted_number is not None and decision.action == "auto_merge":
        decision = matcher.only_possible(decision, "other_card", "the card number read from the mail is not one of yours")
    if decision.action == "none" and placed.ask is not None and not placed.mates and not free:
        child_result["merge"] = matcher.same_purchase_record(amount, day, placed.ask)
        child.parsed_result, child.matched_transaction_id = dict(child_result), placed.ask.id
        await session.flush()
        return {"receipt_task_ids": [str(child.id)], CHILD: str(child.id), "order_state": "possible"}
    state = "waiting"
    if decision.action == "auto_merge":
        target = (await session.execute(select(Transaction).where(Transaction.id == decision.candidate.transaction_id))).scalar_one()
        try:
            await matcher.merge_receipt_into(session, child, target, auto=True, score=decision.score)
            _note_why(child.parsed_result, decision)
            child.confidence = float(decision.score)
            state = "merged"
        except matcher.MergeConflict:  # lost a race: the owner decides
            decision = matcher.MatchDecision(
                "potential", decision.candidate, decision.score, code="race", why="the transaction changed", diff=decision.diff,
                day_gap=decision.day_gap,
            )
    if decision.action == "potential":
        child.matched_transaction_id = decision.candidate.transaction_id
        child_result["merge"] = {
            "merged": False,
            "score": str(decision.score),
            "tie": bool(decision.tied_ids),
            "candidate_ids": [str(i) for i in decision.tied_ids],
            "has_splits": decision.candidate.has_splits,
        }
        _note_why(child_result, decision)
        child.parsed_result = dict(child_result)
        child.confidence = float(decision.score)
        state = "possible"
    elif decision.action == "none":
        child.parsed_result = {**child_result, "unlinked_reason": REASON}
    await session.flush()
    return {"receipt_task_ids": [str(child.id)], CHILD: str(child.id), "order_state": state}


def _note_why(result: dict | None, decision: matcher.MatchDecision) -> None:
    merge = (result or {}).get("merge")
    if isinstance(merge, dict) and decision.code:
        merge["why_code"], merge["why"] = decision.code, decision.why
    if isinstance(merge, dict) and decision.candidate is not None:
        merge["diff"], merge["day_gap"] = str(decision.diff), decision.day_gap
