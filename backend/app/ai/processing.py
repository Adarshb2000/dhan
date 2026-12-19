"""Processing page support: per-task summary and outcome, retry of failed tasks, queue status.

Nothing here logs or returns message content beyond a short safe preview (SMS: first 80 characters;
receipt: filename; typed email: subject). Mail from the Inbox is sealed, so it shows a fixed label.
"""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Collection
from decimal import Decimal
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import array, insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import numbers
from app.ai import card_statement, debit_notice, deposit_advice, order_mail, reward_credit
from app.ai import duplicates as dup
from app.ai import pipeline, purchase, receipt_evidence, receipt_processor, service
from app.ai import transaction_matcher as matcher
from app.ai.wake_retry import is_local_server
from app.config import settings
from app.mail import service as mail_service
from app.mail.links import inbox_links
from app.models import Account, AITask, Category, InboxMessage, JobRun, Receipt, StatementImport, Transaction, TransactionComponent
from app.review import service as review_service
from app.investments import trades
from app.review.service import REASON_TEXT, task_outcome

SMS_PREVIEW = 80
RETRY_LIMIT = 30
RETRY_WINDOW = timedelta(hours=1)
RECHECK_CAP = 200
RECHECK_BATCH = 25
ORDER_RECHECK_CAP = 2000  # old no-number mail debits one "Check Review again" moves to the order-mail rule (22.21)
RECHECK_REASONS = ("no_account_match", "ambiguous_account_match")
# What a re-check may change a waiting item's reason to (a reading that lacks an amount or type stays as it is).
RECHECK_REWRITES = (*RECHECK_REASONS, "currency_mismatch", "no_income_category")
HEALTH_TTL = 15.0
HEALTH_TIMEOUT = httpx.Timeout(2.0, connect=1.0)
HEALTH_OVERALL = 3.0
_health_lock = asyncio.Lock()
logger = logging.getLogger(__name__)


class RetryError(Exception):
    pass


class NotRetryable(RetryError):
    """The task is not failed (409)."""


class RetryLimited(RetryError):
    """Too many retries this hour (429)."""


class NotOverridable(RetryError):
    """The task cannot be sent to Review or processed again (409)."""


def failure_reason(raw: str | None) -> str:
    """Plain words for a failed task. The raw text stays in error_message for a Details view."""
    head = (raw or "").split(":", 1)[0].strip()
    text = (raw or "").lower()
    # A private task's error is a chain of class names ("LLMError: ConnectError"): look at every one.
    names = [t.strip() for t in (raw or "").split(":") if t.strip().isidentifier()]
    if any(n in ("ConnectError", "ConnectTimeout", "NetworkError", "RemoteProtocolError") for n in names) or "connection attempts failed" in text:
        return "The local model was not reachable. It may still be starting; try again in a few minutes."
    if head == "StatementPageError" and ":" in (raw or ""):
        return (raw or "").split(":", 1)[1].strip()
    if any("timeout" in n.lower() or n == "TimeoutError" for n in names) or "timed out" in text:
        return "The model took too long."
    return "Could not read it."


# ------------------------------------------------------------------ what was read, and what the user may do

# Parsed fields shown in the details view. Never the message body, a mail's sealed content or OCR text.
_DETAIL_FIELDS = ("amount", "type", "last_four", "merchant", "date", "currency", "source", "time", "time_precision")
_RECEIPT_DETAIL_FIELDS = {"total_amount": "amount", "store_name": "merchant", "date": "date", "currency": "currency"}


def _account_added(parsed: dict, accounts: frozenset) -> bool:
    """The message waits for an account ending in its last four, and one exists now."""
    if parsed.get("last_four") not in accounts:
        return False
    if parsed.get("dismissed") is True:
        return parsed.get("dismissed_by") == "auto" and parsed.get("dismiss_reason") == "not_transaction"
    return parsed.get("unlinked_reason") == "no_account_match"


def _tx_deleted(task: AITask, outcome: str | None) -> bool:
    """A read amount, nothing unlinked, no transaction: the user deleted the transaction this made (FK SET NULL)."""
    parsed = task.parsed_result or {}
    return (
        outcome == "none"
        and task.type in ("sms", "email")
        and parsed.get("amount") is not None
        and not parsed.get("unlinked_reason")
        and parsed.get("dismissed") is not True
    )


def duplicate_text(record: dict) -> str:
    """"Same as Swiggy for ₹250.00: same UPI ref 6324...033" for a message that was recognised as a copy."""
    symbol = "₹" if record.get("currency") == "INR" else f"{record.get('currency') or ''} "
    what = f"{record.get('description') or 'a transaction'}"
    amount = f" for {symbol}{record['amount']}" if record.get("amount") else ""
    return f"Same as {what}{amount}: {record.get('reason') or 'the same purchase'}"


def transfer_text(record: dict) -> str:
    """"Paired as a transfer with X for ₹500.00: both sides carry the same reference 1234...012" (Phase 19.1)."""
    from app.ai.transfers import _money  # noqa: PLC0415

    with_ = record.get("with") or "another account"
    amount = f" for {_money(Decimal(record['amount']), record.get('currency') or 'INR')}" if record.get("amount") else ""
    return f"Paired as a transfer with {with_}{amount}: {(record.get('reason') or '').rstrip('.')}"


def deposit_text(deposit: dict) -> str:
    """What became of a fixed deposit advice, in plain words (Phase 19.2)."""
    from app.ai.transfers import _money  # noqa: PLC0415

    cur = deposit.get("currency") or "INR"
    what = f"Fixed deposit of {_money(Decimal(deposit['principal']), cur)}" if deposit.get("principal") else "Fixed deposit advice"
    state = deposit.get("state")
    if state == "duplicate":
        text = f"{deposit.get('reason') or 'The same fixed deposit as one already added.'}"
    elif state == "review":
        text = deposit.get("reason") or "Fixed deposit advice, check the amounts."
        text += " Nothing was booked; it waits in Review."
    elif state == "awaiting_source":
        text = f"{what} read and checked. Waiting in Review: which account paid for it?"
        if deposit.get("reason"):
            text += f" {deposit['reason']}"
    elif state == "renewed":
        text = deposit.get("reason") or "Applied as a renewal."
    elif state == "matured":
        text = f"{what} was paid out."
    elif state == "closed":
        text = f"{what} was closed."
    else:
        funding = deposit.get("funding") or {}
        text = f"{what}, not an expense."
        if funding.get("with"):
            text += f" Paid into {funding['with']}: {(funding.get('reason') or '').rstrip('.')}."
    removed = deposit.get("removed_expense")
    if removed and not removed.get("restored"):
        text += f" The receipt expense of {_money(Decimal(removed['amount']), removed.get('currency') or cur)} was set aside; it was not spending."
    return text


def outcome_reason(
    task: AITask, outcome: str | None, accounts: frozenset = frozenset(), order_state: str | None = None
) -> str | None:
    """Why a finished message ended where it did, in plain words. None for failures (see failure_reason),
    statement pages and anything still waiting."""
    if task.status != "completed" or task.type == "statement_page" or outcome is None:
        return None
    parsed = task.parsed_result or {}
    if outcome in ("dismissed", "review") and _account_added(parsed, accounts):
        return (
            f"An account ending {parsed['last_four']} was added later. Process again, or create it in Review."
        )
    if parsed.get("not_receipt") == card_statement.NOT_RECEIPT:
        return card_statement.TEXT
    if parsed.get("unlinked_reason") == card_statement.NOTICE:
        if task.linked_transaction_id is not None:  # swept: its Review transaction was discarded
            return f"{card_statement.NOTICE_TEXT} {card_statement.SWEPT_TEXT}"
        return card_statement.NOTICE_TEXT
    if parsed.get("unlinked_reason") == debit_notice.REASON:
        if task.linked_transaction_id is not None:
            return f"{debit_notice.TEXT}. {debit_notice.SWEPT_TEXT}"
        return debit_notice.TEXT
    if _tx_deleted(task, outcome):
        return "Its transaction was deleted"
    if isinstance(parsed.get("deposit"), dict) and outcome in ("deposit", "review"):
        return deposit_text(parsed["deposit"])
    if parsed.get("deposit_closure") and outcome in ("transaction", "review"):
        return "Looks like a fixed deposit paying out, but the amount or the date does not match. Waiting in Review for your answer."
    if outcome == "duplicate":
        return duplicate_text(parsed["duplicate_of"])
    if parsed.get("transfer_pair") and outcome in ("transaction", "review"):
        return transfer_text(parsed["transfer_pair"])
    order_state = order_state or parsed.get("order_state")  # derived from its child receipt by the caller (22.25)
    if order_state:  # an order mail names no account (22.21): it matches its payment, or waits for it
        return order_mail.state_text(order_state)
    if parsed.get("possible_transfer_reason") and outcome in ("transaction", "review"):
        return f"Possibly a transfer between your own accounts; waiting in Review. {parsed.get('possible_transfer_reason') or ''}".strip()
    if outcome == "dismissed":
        if parsed.get("dismissed_by") == "user":
            return "Dismissed by you"
        if parsed.get("dismiss_reason") == "otp":
            return "OTP message, no money moved"
        if parsed.get("dismissed_by") == "auto":
            return "The model judged it not a transaction"
        return "Dismissed in Review"  # a row from before who/why was recorded
    if parsed.get(purchase.JOINED):
        return purchase.JOINED_TEXT
    last_four = parsed.get("last_four")
    reason = parsed.get("unlinked_reason")
    if outcome == "review" and reason == "possible_duplicate":
        return f"Possibly the same receipt as one already added. {parsed.get('possible_duplicate_reason') or ''}".strip()
    if outcome == "info" and reason == "contract_note" and isinstance(parsed.get("contract_note"), list):
        return trades.processing_text(parsed["contract_note"])
    if outcome in ("review", "info") and reason:
        if reason == "no_account_match":
            text = f"No account ends in {last_four}" if last_four else "No account number was found in the message"
        elif reason == "ambiguous_account_match":
            text = f"More than one account ends in {last_four}" if last_four else REASON_TEXT[reason].rstrip(".")
        else:
            text = REASON_TEXT.get(reason, "Needs a look in Review").rstrip(".")
        return text + ("; the model doubted it was a transaction" if parsed.get("model_said_not_transaction") else "")
    if task.type == "receipt" and outcome in ("review", "merged", "transaction"):
        note = _receipt_note(parsed, outcome)
        if note:
            return note
    if parsed.get("possible_duplicate_of") and outcome == "review":
        return "Possibly the same purchase as another transaction; waiting in Review for your answer"
    if parsed.get("model_said_not_transaction") and outcome in ("transaction", "review"):
        return "The model doubted it was a transaction, so it waits for your check"
    return None


def _receipt_note(parsed: dict, outcome: str) -> str | None:
    """Why a receipt waits as a possible duplicate or possible match, or why it was matched without asking."""
    if parsed.get("possible_duplicate_reason") and outcome == "review":
        return f"Possibly the same receipt as one already added. {parsed['possible_duplicate_reason']}"
    merge = parsed.get("merge") or {}
    why = merge.get("why")
    if not why:
        return None
    if merge.get("merged") and outcome == "merged":
        return f"Matched automatically: {why}" if merge.get("auto") else None
    if merge.get("merged") is False and outcome == "review":
        return f"Possible match with a bank transaction, left for you: {why}"
    return None


def _payment_text(parsed: dict) -> str | None:
    """"Card ending 1234", "UPI" or "Cash": the payment line a receipt printed."""
    method, last_four = parsed.get("payment_method"), parsed.get("card_last_four")
    if method == "card" or (last_four and method in (None, "unknown")):
        return f"Card ending {last_four}" if last_four else "Card"
    return {"upi": "UPI", "cash": "Cash"}.get(method)


def _details(task: AITask, reason: str | None) -> dict | None:
    """Parsed fields only. A whitelist, so no body, subject, attachment name, path or OCR text can leak."""
    if task.status != "completed" or task.type == "statement_page":
        return None
    parsed = task.parsed_result or {}
    out: dict = {}
    if task.type == "receipt":
        for key, name in _RECEIPT_DETAIL_FIELDS.items():
            if parsed.get(key) is not None:
                out[name] = parsed[key]
        if parsed.get("printed_time"):  # the time printed on the receipt (IST), to the minute
            out["time"], out["time_precision"], out["time_source"] = parsed["printed_time"], "minute", "receipt_print"
        if _payment_text(parsed):
            out["payment"] = _payment_text(parsed)
        if parsed.get("rrn"):
            out["reference"] = dup._masked(parsed["rrn"])
    else:
        for key in _DETAIL_FIELDS:
            if parsed.get(key) is not None:
                out[key] = parsed[key]
    if task.confidence is not None and parsed.get("dismiss_reason") != "otp":
        out["confidence"] = float(task.confidence)
    if parsed.get("dismissed_by"):
        out["dismissed_by"] = parsed["dismissed_by"]
    if parsed.get("duplicate_of"):
        out["duplicate_of"] = parsed["duplicate_of"]
    if parsed.get("transfer_pair"):
        out["transfer_pair"] = parsed["transfer_pair"]
    if isinstance(parsed.get("deposit"), dict):
        out["deposit"] = {k: v for k, v in parsed["deposit"].items() if k in ("fd_id", "state", "principal", "maturity_amount", "start_date", "maturity_date", "rate", "currency")}
    if parsed.get("time_source"):
        out["time_source"] = parsed["time_source"]
    out["reason"] = reason
    return out


_CHAINED_KEYS = ("receipt_task_ids", "investment_document", "holdings_statement", "contract_note")


def _has_chained_work(parsed: dict) -> bool:
    return any(parsed.get(k) for k in _CHAINED_KEYS)


def can_to_review(task: AITask, outcome: str | None) -> bool:
    return (
        task.type in ("sms", "email")
        and (task.parsed_result or {}).get("dismiss_reason") != "otp"
        and task.status == "completed"
        and task.linked_transaction_id is None
        and task.matched_transaction_id is None
        and outcome in ("dismissed", "none")
    )


def can_find_payment(task: AITask, outcome: str | None) -> bool:
    """A mail that was dismissed (by the model or by the user) but reports an amount paid and names no card or account:
    an order or receipt mail. "Find its payment" files it as an order mail (Phase 22.23). A mail that names a number is a
    bank mail and keeps "Send to Review"."""
    parsed = task.parsed_result or {}
    try:
        amount = Decimal(str(parsed.get("amount")))
    except ArithmeticError:
        return False
    return (
        task.type == "email"
        and outcome == "dismissed"
        and parsed.get("dismiss_reason") != "otp"
        and task.status == "completed"
        and task.linked_transaction_id is None
        and task.matched_transaction_id is None
        and not _has_chained_work(parsed)
        and not parsed.get("duplicate_of")
        and not parsed.get(order_mail.CHILD)
        and amount.is_finite()
        and amount > 0
        and not parsed.get("last_four")
        # The order path never files these (``order_mail.is_order_read``): the button would always be refused.
        and not parsed.get("has_receipt_attachment")
        and not parsed.get(reward_credit.FLAG)
    )


def can_reprocess(task: AITask, outcome: str | None) -> bool:
    return (
        task.type in ("sms", "email")
        and (task.parsed_result or {}).get("dismiss_reason") != "otp"
        and not _tx_deleted(task, outcome)
        and task.status == "completed"
        and task.linked_transaction_id is None
        and task.matched_transaction_id is None
        and task.raw_input is not None
        and outcome in ("dismissed", "none", "review")
        and not _has_chained_work(task.parsed_result or {})
    )


def can_reprocess_advice(task: AITask, receipt: Receipt | None) -> bool:
    """A finished receipt task whose stored text is a fixed deposit advice that was booked the old way (as a receipt
    expense): Process again makes the deposit instead and sets that expense aside (Phase 19.2). Never one already
    read as a deposit, never one merged into a bank transaction (undo that merge first)."""
    parsed = task.parsed_result or {}
    return (
        task.type == "receipt"
        and task.status == "completed"
        and receipt is not None
        and bool(receipt.ocr_text)
        and not parsed.get("deposit")
        and not parsed.get("dismissed")
        and (parsed.get("merge") or {}).get("merged") is not True
        and deposit_advice.detect(receipt.ocr_text)
    )


def can_not_statement(task: AITask, receipt: Receipt | None) -> bool:
    """A receipt the card statement rule set aside: "Not a statement: read it as a receipt" reads its text again with
    that rule off for it. Needs the stored text."""
    parsed = task.parsed_result or {}
    return (
        task.type == "receipt"
        and task.status == "completed"
        and parsed.get("not_receipt") == card_statement.NOT_RECEIPT
        and receipt is not None
        and bool(receipt.ocr_text)
    )


def can_not_notice(task: AITask) -> bool:
    """A mail or SMS the notice rule set aside (Phase 22.11). Its stored fields are enough: no text is needed."""
    parsed = task.parsed_result or {}
    return (
        task.type in ("sms", "email")
        and task.status == "completed"
        and parsed.get("unlinked_reason") in (card_statement.NOTICE, debit_notice.REASON)
        and task.linked_transaction_id is None
        and parsed.get("dismissed") is not True
    )


def _actions(task: AITask, outcome: str | None, accounts: frozenset = frozenset(), receipt: Receipt | None = None) -> list[str]:
    actions = []
    deposit = (task.parsed_result or {}).get("deposit")
    if isinstance(deposit, dict) and deposit.get("removed_expense") and not deposit["removed_expense"].get("restored"):
        actions.append("restore_expense")
    if can_reprocess_advice(task, receipt):
        actions.append("reprocess")
    if can_not_statement(task, receipt) or can_not_notice(task):
        actions.append("not_statement")
    if outcome == "duplicate":
        actions.append("undo_duplicate")
    if (task.parsed_result or {}).get("transfer_pair") and task.linked_transaction_id is not None and not (task.parsed_result or {}).get("transfer_undone"):
        actions.append("undo_transfer")
    if can_to_review(task, outcome):
        actions.append("to_review")
    if can_find_payment(task, outcome):
        actions.append("find_payment")
    if can_reprocess(task, outcome):
        actions.append("reprocess")
    parsed = task.parsed_result or {}
    if (
        task.type in ("sms", "email")
        and task.status == "completed"
        and task.linked_transaction_id is None
        and parsed.get("last_four")
        and parsed["last_four"] not in accounts
        and (
            parsed.get("unlinked_reason") == "no_account_match"
            or (parsed.get("dismissed_by") == "auto" and parsed.get("dismiss_reason") == "not_transaction")
        )
    ):
        actions.append("add_account")
    return actions


def _short(text: str, limit: int = SMS_PREVIEW) -> str:
    return "".join(ch if ch.isprintable() else " " for ch in text).strip()[:limit]


def _summary(task: AITask, filename: str | None, from_inbox: bool, chained_from_inbox: bool = False) -> str:
    if task.type == "statement_page":
        return f"Statement page {(task.parsed_result or {}).get('page', '?')}: {filename or 'statement'}"
    if task.type == "receipt":
        name = filename or "Receipt"
        return f"Attachment from Inbox: {name}" if chained_from_inbox else name
    if task.type == "email":
        if from_inbox or service.is_mail_origin(task):
            return "Email from Inbox"
        try:
            subject = str(service.load_raw_input(task.raw_input).get("subject") or "")
        except Exception:  # noqa: BLE001 — a preview must never fail the list
            subject = ""
        return _short(subject) or "Email"
    try:
        body = str(service.load_raw_input(task.raw_input).get("body") or "")
    except Exception:  # noqa: BLE001
        body = ""
    return _short(body) or "SMS"


def _public_result(task: AITask) -> dict | None:
    """A statement page's rows are statement content: they belong to the import, not to this list."""
    if task.type == "statement_page" and task.parsed_result:
        return {k: v for k, v in task.parsed_result.items() if k != "rows"}
    return task.parsed_result


def _stage(task: AITask) -> str | None:
    """A queued receipt or scanned statement page: 'ocr' (waiting to be read) or 'text' (read, waiting for the
    text model). A statement page with a text layer never needs the OCR model: no stage."""
    if task.status != "queued":
        return None
    if task.type == "receipt":
        return task.model
    if task.type == "statement_page" and (task.model == "ocr" or (task.parsed_result or {}).get("ocr")):
        return task.model
    return None


async def decorate(session: AsyncSession, user_id: uuid.UUID, tasks: list[AITask]) -> list[dict]:
    """Dicts ready for AITaskItem: the task columns plus summary, outcome and transaction_id.
    A fixed number of queries however many tasks."""
    if not tasks:
        return []
    ids = [t.id for t in tasks]
    receipts = {
        r.ai_task_id: r
        for r in (
            await session.execute(
                select(Receipt).join(AITask, AITask.id == Receipt.ai_task_id).where(
                    AITask.user_id == user_id, Receipt.ai_task_id.in_(ids)
                )
            )
        ).scalars()
    }
    inbox = set(
        (
            await session.execute(
                select(InboxMessage.ai_task_id).where(InboxMessage.user_id == user_id, InboxMessage.ai_task_id.in_(ids))
            )
        ).scalars()
    )
    # Receipt tasks that were chained from a sealed Inbox mail: the mail lists them in receipt_task_ids.
    receipt_ids = [str(t.id) for t in tasks if t.type == "receipt"]
    chained: set[str] = set()
    if receipt_ids:
        lists = await session.execute(
            select(AITask.parsed_result["receipt_task_ids"])
            .join(InboxMessage, InboxMessage.ai_task_id == AITask.id)
            .where(
                AITask.user_id == user_id,
                InboxMessage.user_id == user_id,
                AITask.parsed_result["receipt_task_ids"].has_any(array(receipt_ids)),
            )
        )
        chained = {str(i) for ids in lists.scalars() for i in (ids or [])} & set(receipt_ids)
    statement_ids = {t.statement_import_id for t in tasks if t.statement_import_id is not None}
    statement_names = {}
    if statement_ids:
        statement_names = dict(
            (
                await session.execute(
                    select(StatementImport.id, StatementImport.filename).where(
                        StatementImport.user_id == user_id, StatementImport.id.in_(statement_ids)
                    )
                )
            ).all()
        )
    tx_ids = {t.linked_transaction_id for t in tasks if t.linked_transaction_id is not None}
    tx_status = {}
    if tx_ids:
        rows = await session.execute(
            select(Transaction.id, Transaction.status).where(Transaction.user_id == user_id, Transaction.id.in_(tx_ids))
        )
        tx_status = {i: s for i, s in rows}
    done = [t for t in tasks if t.status == "completed"]
    locked = await mail_service.locked_receipt_task_ids(session, user_id, done)
    accounts = frozenset(
        four
        for row in (
            await session.execute(
                select(Account.last_four_digits, Account.other_last_fours).where(
                    Account.user_id == user_id,
                    Account.type != "splits",
                    Account.is_active.is_(True),
                )
            )
        ).all()
        for four in numbers.combine(*row)
    )
    order_states = await order_mail.states(session, user_id, [t for t in tasks if t.status == "completed"])
    out = []
    for t in tasks:
        receipt = receipts.get(t.id)
        needs_pw = bool(receipt is not None and receipt.needs_password) or mail_service._needs_password(t, locked)
        outcome = task_outcome(
            t, needs_password=needs_pw, tx_confirmed=tx_status.get(t.linked_transaction_id, "confirmed") == "confirmed"
        )
        reason = outcome_reason(t, outcome, accounts, order_states.get(t.id))
        actions = _actions(t, outcome, accounts, receipt)
        out.append(
            {
                "id": t.id,
                "type": t.type,
                "status": t.status,
                "parsed_result": _public_result(t),
                "confidence": t.confidence,
                "linked_transaction_id": t.linked_transaction_id,
                "matched_transaction_id": t.matched_transaction_id,
                "error_message": t.error_message,
                "created_at": t.created_at,
                "processed_at": t.processed_at,
                "summary": _summary(
                    t,
                    receipt.original_filename if receipt else statement_names.get(t.statement_import_id),
                    t.id in inbox,
                    str(t.id) in chained,
                ),
                "reason": failure_reason(t.error_message) if t.status == "failed" else reason,
                "details": _details(t, reason or ("Nothing in it looked like a transaction" if outcome == "none" else None)),
                "actions": actions,
                "add_account_last_four": (t.parsed_result or {}).get("last_four") if "add_account" in actions else None,
                "outcome": outcome,
                "stage": _stage(t),
                "transaction_id": t.linked_transaction_id or t.matched_transaction_id,
            }
        )
    return out


async def list_items(
    session, user_id, status, task_type, limit, offset, stage=None, batch=None, cursor=None
) -> list[dict]:
    """One page. ``stage`` and ``batch`` filter in SQL (see ai.pipeline); ``batch`` raises pipeline.BadBatch."""
    conditions = []
    if stage:
        conditions.append(pipeline.stage_expr() == stage)
    if batch:
        conditions.append(pipeline.batch_condition(batch))
    tasks = await service.list_tasks(session, user_id, status, task_type, limit, offset, tuple(conditions), cursor)
    items = await decorate(session, user_id, tasks)
    for item, task in zip(items, tasks):
        item["batch"] = _batch_id(task)
    return items


def _batch_id(task: AITask) -> str:
    if task.mail_import_id is not None:
        return f"mail_import:{task.mail_import_id}"
    if task.statement_import_id is not None:
        return f"statement:{task.statement_import_id}"
    kind = "mail" if task.type == "email" else "sms" if task.type == "sms" else "upload"
    day = task.created_at.astimezone(timezone(timedelta(hours=5, minutes=30))).date()
    return f"day:{kind}:{day.isoformat()}"


async def _panel(session: AsyncSession, user_id: uuid.UUID, task: AITask, item: dict) -> dict:
    """What the item panel shows beyond the list row: the mail it came from, the account and category it was booked
    to, and where the category came from. Names and ids only, never message text."""
    parsed = task.parsed_result or {}
    panel: dict = {"inbox_message_id": None, "mail_gone": False, "account": None, "category": None, "category_source": None}
    if task.type in ("email", "receipt"):
        links = await inbox_links(
            session,
            user_id,
            mail_task_ids=[task.id] if task.type == "email" and service.is_mail_origin(task) else [],
            receipt_task_ids=[task.id] if task.type == "receipt" else [],
        )
        if str(task.id) in links:
            panel["inbox_message_id"] = links[str(task.id)]
            panel["mail_gone"] = links[str(task.id)] is None
    account_id = parsed.get("account_id")
    try:
        account_uuid = uuid.UUID(str(account_id)) if account_id else None
    except ValueError:
        account_uuid = None
    if account_uuid is not None:
        panel["account"] = (
            await session.execute(select(Account.name).where(Account.id == account_uuid, Account.user_id == user_id))
        ).scalar_one_or_none()
    tx_id = task.linked_transaction_id
    if tx_id is not None:
        panel["category"] = (
            await session.execute(
                select(Category.name)
                .join(TransactionComponent, TransactionComponent.category_id == Category.id)
                .join(Transaction, Transaction.id == TransactionComponent.transaction_id)
                .where(Transaction.id == tx_id, Transaction.user_id == user_id)
                .order_by(TransactionComponent.amount.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        # What the linked transaction says (22.13); the task's own note only when there is no transaction.
        panel["category_source"] = (
            await session.execute(select(Transaction.category_source).where(Transaction.id == tx_id, Transaction.user_id == user_id))
        ).scalar_one_or_none()
    if panel["category_source"] is None and tx_id is None:
        panel["category_source"] = parsed.get("category_source")
    return panel


async def get_item(session, user_id, task_id) -> dict:
    task = await service.get_task(session, user_id, task_id)
    item = (await decorate(session, user_id, [task]))[0]
    item["batch"] = _batch_id(task)
    item["panel"] = await _panel(session, user_id, task, item)
    return item


# ------------------------------------------------------------------ retry


async def _claim_retry_slot(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> bool:
    """Sliding window of RETRY_LIMIT per hour: each retry takes one expired slot (same pattern as unlock)."""
    not_after = now - RETRY_WINDOW
    for slot in range(RETRY_LIMIT):
        stmt = pg_insert(JobRun).values(name=f"retry:{user_id}:{slot}", last_run_at=now)
        stmt = stmt.on_conflict_do_update(
            index_elements=["name"], set_={"last_run_at": stmt.excluded.last_run_at}, where=JobRun.last_run_at < not_after
        ).returning(JobRun.name)
        if (await session.execute(stmt)).first() is not None:
            return True
    return False


async def retry_task(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> dict:
    # A statement page: the import is locked before the task, as statements.service.refresh_processing does.
    import_id = (
        await session.execute(select(AITask.statement_import_id).where(AITask.id == task_id, AITask.user_id == user_id))
    ).scalar_one_or_none()
    if import_id is not None:
        await session.execute(
            select(StatementImport.id).where(StatementImport.id == import_id, StatementImport.user_id == user_id).with_for_update()
        )
    task = (
        await session.execute(
            select(AITask).where(AITask.id == task_id, AITask.user_id == user_id).with_for_update()
        )
    ).scalar_one_or_none()
    if task is None:
        raise service.AITaskNotFound("Task not found")
    if task.status != "failed":
        await session.rollback()
        raise NotRetryable("Only a failed task can be retried")
    if not await _claim_retry_slot(session, user_id, datetime.now(timezone.utc)):
        await session.rollback()
        raise RetryLimited("Too many retries. Try again later.")
    task.status = "queued"
    task.queued_at = func.now()  # the DB clock, the one claim_next compares against
    task.ocr_text = None
    if task.type == "receipt":  # a retried receipt reads the file again from the OCR model
        task.model = "ocr"
    elif task.type == "statement_page" and (task.parsed_result or {}).get("ocr"):  # so does a scanned page
        task.model, task.raw_input = "ocr", None
    task.error_message = None
    task.claimed_by = None
    task.processed_at = None
    await session.execute(
        update(InboxMessage).where(InboxMessage.ai_task_id == task.id, InboxMessage.user_id == user_id).values(status="queued")
    )
    if task.statement_import_id is not None:  # the import waits for this page again
        await session.execute(
            update(StatementImport)
            .where(
                StatementImport.id == task.statement_import_id,
                StatementImport.user_id == user_id,
                StatementImport.status == "pending_review",
            )
            .values(status="processing")
        )
    await session.commit()
    await session.refresh(task, ["queued_at"])  # set by the DB; load it before anyone reads it
    return (await decorate(session, user_id, [task]))[0]


# ------------------------------------------------------------------ overrides


async def _lock_overridable(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> AITask:
    task = (
        await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user_id).with_for_update())
    ).scalar_one_or_none()
    if task is None:
        raise service.AITaskNotFound("Task not found")
    return task


async def find_payment_flags(session: AsyncSession, user_id: uuid.UUID, tasks: list[AITask]) -> set[uuid.UUID]:
    """Ids of these tasks that offer "Find its payment" (the Inbox list). Same outcome as Processing, one batch."""
    return {item["id"] for item in await decorate(session, user_id, tasks) if "find_payment" in item["actions"]}


async def _outcome_of(session: AsyncSession, user_id: uuid.UUID, task: AITask) -> str | None:
    return (await decorate(session, user_id, [task]))[0]["outcome"]


_DISMISS_KEYS = ("dismissed", "dismissed_at", "dismissed_by", "dismiss_reason", "dismissed_with")


async def send_to_review(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID, *, commit: bool = True) -> dict:
    """Undo a dismissal (or surface a 'no transaction found' message): it appears in Review as unlinked, where
    the user picks the account. Only the task row changes. ``commit=False`` is for a caller holding its own savepoint."""
    task = await _lock_overridable(session, user_id, task_id)
    if not can_to_review(task, await _outcome_of(session, user_id, task)):
        if commit:
            await session.rollback()
        raise NotOverridable("This item cannot be sent to Review")
    parsed = {k: v for k, v in (task.parsed_result or {}).items() if k not in _DISMISS_KEYS}
    parsed.setdefault("unlinked_reason", "not_transaction")
    if parsed.get("last_four"):  # Review should say what is really missing, and recheck can pick it up
        _, why = await service._match_account(session, user_id, parsed["last_four"])
        if why is not None:
            parsed["unlinked_reason"] = why
    task.parsed_result = parsed
    # The other documents of its purchase that were dismissed with it come back too (Phase 22.27).
    for other in (
        await session.execute(
            select(AITask).where(AITask.user_id == user_id, AITask.parsed_result["dismissed_with"].astext == str(task.id)).with_for_update()
        )
    ).scalars():
        other.parsed_result = {k: v for k, v in (other.parsed_result or {}).items() if k not in _DISMISS_KEYS}
    if commit:
        await session.commit()
    else:
        await session.flush()
    return (await decorate(session, user_id, [task]))[0]


class _NotFiled(Exception):
    """The stored read did not file as an order mail."""


async def find_payment(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> dict:
    """A dismissed order or receipt mail is read as an order mail after all (Phase 22.23): the dismissal goes, the read
    is a debit that names no account, and the stored-field path files it (matched to its payment, a possible match, or
    waiting for it). No model call. Where it does not file as an order mail, nothing changes and the call is refused."""
    await dup.lock_user(session, user_id)  # first, before the row lock, as every booking actor does
    task = await _lock_overridable(session, user_id, task_id)
    if not can_find_payment(task, await _outcome_of(session, user_id, task)):
        await session.rollback()
        raise NotOverridable("This item cannot be matched to a payment")
    original = dict(task.parsed_result or {})
    stored = {k: v for k, v in original.items() if k not in (*_DISMISS_KEYS, "model_said_not_transaction")}
    stored.update(type="debit", is_transaction=True, unlinked_reason="no_account_match", order_by_user=True)
    try:
        async with session.begin_nested():
            task.parsed_result = stored
            outcome = await service.rematch_task(session, task)
            if not (isinstance(outcome, tuple) and outcome[1] is None and outcome[0].get(order_mail.CHILD)):
                # A tuple with a transaction: an account was found (a sender link) and it would book, not file as an order.
                raise _NotFiled(outcome if isinstance(outcome, str) else ("account_found" if outcome else "not_transaction"))
            task.parsed_result = outcome[0]
        await session.commit()
    except _NotFiled as exc:
        await session.rollback()
        reason = (
            "its sender is linked to an account, send it to Review to book it there" if str(exc) == "account_found"
            else REASON_TEXT.get(str(exc), "it did not read as an order")
        )
        raise NotOverridable(f"This item cannot be matched to a payment: {reason}") from exc
    except BaseException:
        await session.rollback()
        raise
    return (await decorate(session, user_id, [task]))[0]


_REQUEUE = dict(
    status="queued", model="text", parsed_result=None, confidence=None, error_message=None, claimed_by=None,
    processed_at=None, ocr_text=None,
)


async def undo_duplicate(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> dict:
    """Separate a message that was recognised as a copy: its own transaction exists again (pending Review)."""
    from app.review import duplicates as review_duplicates  # noqa: PLC0415

    task = (await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user_id))).scalar_one_or_none()
    if task is None:
        raise service.AITaskNotFound("Task not found")
    evidence_id = ((task.parsed_result or {}).get("duplicate_of") or {}).get("evidence_id")
    if not evidence_id:
        raise NotOverridable("This item is not a duplicate")
    try:
        await review_duplicates.undo(session, user_id, uuid.UUID(evidence_id))
    except review_duplicates.ReviewNotFound as exc:
        raise NotOverridable(str(exc)) from exc
    except review_duplicates.ReviewConflict as exc:
        raise NotOverridable(str(exc)) from exc
    await session.refresh(task)
    return (await decorate(session, user_id, [task]))[0]


async def undo_transfer(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> dict:
    """Take a message back out of the transfer it was paired into: its own transaction exists again (Phase 19.1)."""
    from app.review import transfers as review_transfers  # noqa: PLC0415

    task = (await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user_id))).scalar_one_or_none()
    if task is None:
        raise service.AITaskNotFound("Task not found")
    if not (task.parsed_result or {}).get("transfer_pair") or task.linked_transaction_id is None:
        raise NotOverridable("This item is not paired as a transfer")
    try:
        await review_transfers.undo(session, user_id, task.linked_transaction_id)
    except (review_transfers.ReviewNotFound, review_transfers.ReviewConflict) as exc:
        raise NotOverridable(str(exc)) from exc
    await session.refresh(task)
    return (await decorate(session, user_id, [task]))[0]


async def reprocess_task(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> dict:
    """Run a finished SMS/email through the pipeline again from its stored input. Priority stays as it was.
    Same hourly limit as retry. Refused when it already has a transaction, or the input was erased."""
    task = await _lock_overridable(session, user_id, task_id)
    receipt = None
    if task.type == "receipt":
        receipt = (await session.execute(select(Receipt).where(Receipt.ai_task_id == task.id))).scalar_one_or_none()
        allowed = can_reprocess_advice(task, receipt)
    else:
        allowed = can_reprocess(task, await _outcome_of(session, user_id, task))
    if not allowed:
        await session.rollback()
        raise NotOverridable("This item cannot be processed again")
    if not await _claim_retry_slot(session, user_id, datetime.now(timezone.utc)):
        await session.rollback()
        raise RetryLimited("Too many retries. Try again later.")
    values = dict(_REQUEUE)
    if receipt is not None:  # the stored text is read again by the text model: no second OCR pass
        # (and "Not a fixed deposit" / "Not a renewal" no longer apply: the user may change their mind)
        values.update(ocr_text=receipt.ocr_text, matched_transaction_id=None, raw_input=None)
    elif task.raw_input and not service.is_mail_origin(task):
        try:
            raw = service.load_raw_input(task.raw_input)
            for flag in ("skip_deposit", "not_renewal"):
                raw.pop(flag, None)
            values["raw_input"] = json.dumps(raw)
        except Exception:  # noqa: BLE001 - leave the input as it is
            pass
    for key, value in values.items():
        setattr(task, key, value)
    task.queued_at = func.now()  # the DB clock, the one claim_next compares against
    await session.commit()
    await session.refresh(task, ["queued_at"])  # set by the DB; load it before anyone reads it
    return (await decorate(session, user_id, [task]))[0]


async def not_a_statement(session: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> dict:
    """"Not a statement: read it as a receipt": the stored text goes through the receipt reader again with the card
    statement rule switched off for this one task."""
    await dup.lock_user(session, user_id)  # first, before any row lock: a mail or SMS read is booked below
    task = await _lock_overridable(session, user_id, task_id)
    if task.type in ("sms", "email"):
        return await _not_a_notice(session, user_id, task)
    receipt = (await session.execute(select(Receipt).where(Receipt.ai_task_id == task.id))).scalar_one_or_none()
    if not can_not_statement(task, receipt):
        await session.rollback()
        raise NotOverridable("This item is not a card statement set aside")
    if not await _claim_retry_slot(session, user_id, datetime.now(timezone.utc)):
        await session.rollback()
        raise RetryLimited("Too many retries. Try again later.")
    values = dict(_REQUEUE)
    values.update(ocr_text=receipt.ocr_text, matched_transaction_id=None, raw_input=json.dumps({**service.stored_flags(task.raw_input), card_statement.FLAG: True}))
    for key, value in values.items():
        setattr(task, key, value)
    task.queued_at = func.now()
    await session.commit()
    await session.refresh(task, ["queued_at"])
    return (await decorate(session, user_id, [task]))[0]


async def _not_a_notice(session: AsyncSession, user_id: uuid.UUID, task: AITask) -> dict:
    """A mail or SMS set aside as a card statement notice is read as a purchase after all: booked from its stored
    fields as a Review re-check books them (no message text, no model). Where it cannot be booked it goes to Review
    with the reason."""
    if not can_not_notice(task):
        await session.rollback()
        raise NotOverridable("This item is not a card statement notice")
    try:
        async with session.begin_nested():
            # The owner's choice sticks: the daily notice sweep never discards what this task books (Phase 22.11).
            task.parsed_result = {**(task.parsed_result or {}), card_statement.FLAG: True}
            outcome = await service.rematch_task(session, task)
            parsed = dict(task.parsed_result or {})
            if isinstance(outcome, tuple):
                task.parsed_result, task.linked_transaction_id = outcome
            else:
                parsed["unlinked_reason"] = outcome or "not_transaction"
                task.parsed_result = parsed
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return (await decorate(session, user_id, [task]))[0]


async def recheck_review(session: AsyncSession, user_id: uuid.UUID, last_fours: Collection[str] | None = None) -> int:
    """Every SMS/email that waits in Review because no account (or more than one) matched is matched again from its
    stored fields (last four, amount, direction, date, merchant): no message text, no model, no time limit. When an
    account now resolves, the message is booked as a fresh read would be (confidence and trust rules, duplicates,
    transfers, deposits). ``last_fours`` limits it to messages with those digits (an account number was just added).

    Bounded (RECHECK_CAP per run, RECHECK_BATCH per database transaction, newest first) and idempotent: a booked
    message leaves Review, one that still does not match is left exactly as it is. Approved transactions, other users'
    items and auto-dismissed messages are never touched. Returns how many were booked. Never raises: the account save
    that triggered it already committed and must not fail because of this."""
    try:
        parsed = AITask.parsed_result
        # A mail debit with no number that found no account (Phase 22.21): an order mail read before order mails existed.
        # It has its own pass (below), so a backlog of reads that still find no account never crowds it out of RECHECK_CAP.
        order_read = and_(
            AITask.type == "email",
            parsed["type"].astext.is_not_distinct_from("debit"),  # never NULL: the main pass takes ``~order_read``
            parsed["unlinked_reason"].astext.is_not_distinct_from("no_account_match"),
            parsed["last_four"].astext.is_(None),
        )
        eligible = [
            *review_service._unlinked_where(user_id),
            AITask.type.in_(("sms", "email")),
            AITask.matched_transaction_id.is_(None),
            parsed["unlinked_reason"].astext.in_(RECHECK_REASONS),
            # a number to look up, or a verified sender a link may now name (Phase 22.16)
            or_(parsed["last_four"].astext.is_not(None), parsed.has_key("verified_sender")),
            ~or_(*(parsed.has_key(k) for k in (*_CHAINED_KEYS, "duplicate_of"))),
            ~order_read,
        ]
        if last_fours is not None:
            if not last_fours:
                return 0
            eligible.append(parsed["last_four"].astext.in_(list(last_fours)))
        ids = (
            await session.execute(select(AITask.id).where(*eligible).order_by(AITask.created_at.desc(), AITask.id).limit(RECHECK_CAP))
        ).scalars().all()
        await session.commit()  # end the read's transaction (nothing is written, nothing expires); each batch starts its own
        booked = 0
        for at in range(0, len(ids), RECHECK_BATCH):
            booked += await _recheck_batch(session, user_id, ids[at : at + RECHECK_BATCH], eligible)
        if last_fours is None:
            booked += await _recheck_order_reads(session, user_id, order_read)
            booked += await _recheck_purchases(session, user_id)
            booked += await _recheck_receipts(session, user_id)
        return booked
    except Exception:  # noqa: BLE001 - a recheck is a convenience
        logger.warning("recheck of Review items failed", exc_info=True)
        await session.rollback()
        return 0


async def _recheck_order_reads(session: AsyncSession, user_id: uuid.UUID, order_read) -> int:
    """The one-off of Phase 22.21, run by "Check Review again": old no-number mail debits in Needs account go through the
    order-mail rule (matched to their payment, a possible match, or waiting for it). Walked newest first by keyset, so a
    read that stays where it was is passed over, never picked again in this run; ORDER_RECHECK_CAP reads per click at
    most, RECHECK_BATCH per database transaction. Each one filed leaves the set, so the next click goes on from there."""
    parsed = AITask.parsed_result
    eligible = [
        *review_service._unlinked_where(user_id),
        AITask.matched_transaction_id.is_(None),
        order_read,
        ~or_(*(parsed.has_key(k) for k in (*_CHAINED_KEYS, "duplicate_of"))),
    ]
    booked = seen = 0
    after: tuple | None = None
    while seen < ORDER_RECHECK_CAP:
        query = select(AITask.id, AITask.created_at).where(*eligible)
        if after is not None:
            query = query.where(or_(AITask.created_at < after[0], and_(AITask.created_at == after[0], AITask.id > after[1])))
        rows = (
            await session.execute(query.order_by(AITask.created_at.desc(), AITask.id).limit(min(RECHECK_BATCH, ORDER_RECHECK_CAP - seen)))
        ).all()
        await session.commit()
        if not rows:
            break
        seen += len(rows)
        after = (rows[-1][1], rows[-1][0])
        booked += await _recheck_batch(session, user_id, [r[0] for r in rows], eligible)
    return booked


async def _recheck_purchases(session: AsyncSession, user_id: uuid.UUID) -> int:
    """Waiting documents are compared with each other again (Phase 22.27), newest RECEIPT_RECHECK_CAP: the order and invoice
    numbers of receipts read before they were kept; a receipt held back as a copy of a mail about the same purchase is none;
    one whose purchase already has its transaction joins it; and a tie between documents of one purchase is no tie. No
    transaction is made or changed here."""
    found = 0
    try:
        await dup.lock_user(session, user_id)
        tasks = (
            await session.execute(
                select(AITask).where(*purchase.waiting_where(user_id)).order_by(AITask.created_at.desc(), AITask.id).limit(RECEIPT_RECHECK_CAP)
                .with_for_update(skip_locked=True).execution_options(populate_existing=True)
            )
        ).scalars().all()
        ids = [t.id for t in tasks if t.type == "receipt" and purchase.REFS not in (t.parsed_result or {})]
        for task_id, text in (await session.execute(select(Receipt.ai_task_id, Receipt.ocr_text).where(Receipt.ai_task_id.in_(ids)))).all() if ids else []:
            task = next(t for t in tasks if t.id == task_id)
            if refs := purchase.references(text):
                task.parsed_result = {**(task.parsed_result or {}), purchase.REFS: refs}
        await session.flush()
        for task in tasks:
            parsed = task.parsed_result or {}
            if parsed.get(purchase.JOINED) or task.matched_transaction_id is not None or "merge" in parsed or purchase.node_of(task) is None:
                continue
            placed = await purchase.place(session, task, parsed)
            twin_id = parsed.get("possible_duplicate_task")
            if not twin_id and parsed.get("possible_duplicate_of") and placed.transaction is not None:
                twin_id = str(placed.leader.id) if parsed["possible_duplicate_of"] == str(placed.transaction.id) else None
            if parsed.get("unlinked_reason") == "possible_duplicate" and twin_id in {str(i) for i in placed.mails}:
                drop = ("possible_duplicate_reason", "possible_duplicate_of", "possible_duplicate_task")
                task.parsed_result = parsed = {**{k: v for k, v in parsed.items() if k not in drop}, "unlinked_reason": "no_account"}
            if parsed.get("possible_duplicate_reason"):
                continue
            node = purchase.node_of(task)
            candidates = [] if node.day is None else await matcher.find_candidates(session, user_id, node.total, node.day, currency=node.currency)
            free = any(abs(c.total_amount - node.total) < matcher.ROUNDING for c in candidates)
            found += await purchase.join_settled(session, task, parsed, placed, free_payment=free)
        waiting = [t for t in tasks if t.matched_transaction_id is not None and not (t.parsed_result or {}).get(purchase.JOINED)]
        for ids in purchase.group([n for t in waiting if (n := purchase.node_of(t)) is not None]).sure:
            await untie(session, [t for t in waiting if t.id in ids])
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return found


async def untie(session: AsyncSession, tasks: list[AITask]) -> None:
    """Possible matches of one purchase that tied with each other, and with nothing else, fit their payment alone."""
    targets = {t.matched_transaction_id for t in tasks}
    if len(targets) != 1 or None in targets:
        return
    rivals = (
        await session.execute(
            select(AITask.id).where(
                AITask.matched_transaction_id.in_(targets), AITask.parsed_result["dismissed"].as_boolean().is_not(True),
                AITask.parsed_result[purchase.JOINED].is_(None),
            )
        )
    ).scalars()
    purchase.untie(tasks, set(rivals))


async def _recheck_receipts(session: AsyncSession, user_id: uuid.UUID) -> int:
    """Receipts that wait with no account are compared with the bank transactions again, from their stored fields, by the
    rules a new receipt meets, the check of its date against its text included. Only ever as a possible match: nothing
    merges from here. Newest RECEIPT_RECHECK_CAP."""
    parsed = AITask.parsed_result
    found = 0
    try:
        await dup.lock_user(session, user_id)
        tasks = (
            await session.execute(
                select(AITask).where(
                    *review_service._unlinked_where(user_id), AITask.type == "receipt", AITask.matched_transaction_id.is_(None),
                    parsed["unlinked_reason"].astext == "no_account",
                ).order_by(AITask.created_at.desc(), AITask.id).limit(RECEIPT_RECHECK_CAP)
                .with_for_update(skip_locked=True).execution_options(populate_existing=True)
            )
        ).scalars().all()
        for task in tasks:
            stored = dict(task.parsed_result or {})
            day = receipt_evidence._day_of(stored)
            try:
                total = Decimal(str(stored["total_amount"]))
            except (KeyError, ArithmeticError):
                continue
            seen = matcher.seen_day(task)
            text = (await session.execute(select(Receipt.ocr_text).where(Receipt.ai_task_id == task.id))).scalar_one_or_none()
            if text and seen is not None:
                # Read before the text had the last word on the date: check it now, as a new receipt's is. One with no date
                # at all is checked too: the text model's "18-12-26" used to be thrown away.
                claimed = day if stored.get("date") else None
                checked = receipt_processor.verified_date(claimed, text, currency=stored.get("currency"))
                if checked != claimed:
                    stored["date_read"], stored["date"] = stored.get("date"), None if checked is None else checked.isoformat()
                    if checked is None:
                        stored["date_assumed"] = seen.isoformat()
                        stored.pop("printed_time", None)  # no printed time is trusted without its date
                    else:
                        stored.pop("date_assumed", None)
                    day = checked or seen
                    task.parsed_result = stored = dict(stored)
            if day is None:
                continue
            candidates = await matcher.find_candidates(session, user_id, total, day, currency=stored.get("currency"), seen_on=seen)
            decision = matcher.decide(matcher.facts_from_result(stored, total, day, seen), candidates)
            if decision.action == "none":
                continue
            task.parsed_result = {**{k: v for k, v in stored.items() if k != "unlinked_reason"}, "merge": matcher.potential_record(decision)}
            task.matched_transaction_id = decision.candidate.transaction_id
            found += 1
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return found


async def _recheck_batch(session: AsyncSession, user_id: uuid.UUID, ids: list[uuid.UUID], eligible: list) -> int:
    booked = 0
    try:
        await dup.lock_user(session, user_id)  # first, before any row lock, as every booking actor does
        tasks = (
            await session.execute(
                select(AITask).where(AITask.id.in_(ids), *eligible).order_by(AITask.created_at.desc(), AITask.id)
                .with_for_update(skip_locked=True).execution_options(populate_existing=True)
            )
        ).scalars().all()
        for task in tasks:
            if (task.parsed_result or {}).get(purchase.JOINED):
                continue  # it joined one booked a moment ago: the same purchase (Phase 22.27)
            try:
                async with session.begin_nested():  # one item failing never loses the others
                    outcome = await service.rematch_task(session, task)
                    if isinstance(outcome, tuple):
                        task.parsed_result, task.linked_transaction_id = outcome
                    elif outcome in RECHECK_REWRITES and outcome != (task.parsed_result or {}).get("unlinked_reason"):
                        task.parsed_result = {**(task.parsed_result or {}), "unlinked_reason": outcome}
            except Exception as exc:  # noqa: BLE001 - logged without any message content (a DB error's text carries row values)
                logger.warning("recheck of one Review item failed (%s)", exc.__class__.__name__)
                continue
            booked += isinstance(outcome, tuple)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return booked


RECEIPT_RECHECK_CAP = 200  # a few small queries each
SENDER_CAP = 5000  # reads one new link books in one go, taken in parts of SENDER_PART
SENDER_PART = 500


class _NotReleased(Exception):
    """An order mail that did not book after its sender was linked: its savepoint is undone, it waits as it was."""


async def recheck_sender(session: AsyncSession, user_id: uuid.UUID, link) -> int:
    """A sender was just linked to an account (Phase 22.21): the reads that wait for it book to that account through the
    normal path (duplicate check, ``linked_twin``, receipts). Those are the mail and SMS in Needs account and the order mails
    that wait for their payment (the mail is read again, with its waiting receipt set aside), whose sender key the link
    holds and that carry no number (a number always wins). Bounded: SENDER_CAP reads, in parts of SENDER_PART, newest first.
    Returns how many were booked. Never raises: the link already committed and must not fail because of this."""
    parsed = AITask.parsed_result
    mail_keys = []
    if link.group_hash:
        # the group key applies to imported mail and to live mail that carries its DKIM proof, never to an unsigned live one
        mail_keys.append(
            and_(
                parsed["sender_group"]["hash"].astext == link.group_hash,
                or_(AITask.mail_import_id.is_not(None), parsed.has_key("verified_sender")),
            )
        )
    if link.sender_hash:
        mail_keys.append(and_(parsed["verified_sender"]["kind"].astext == link.kind, parsed["verified_sender"]["hash"].astext == link.sender_hash))
    if not mail_keys:
        return 0
    try:
        waiting = [
            *review_service._unlinked_where(user_id),
            AITask.type.in_(("sms", "email")),
            AITask.matched_transaction_id.is_(None),
            parsed["unlinked_reason"].astext == "no_account_match",
            parsed["last_four"].astext.is_(None),
            or_(*mail_keys),
            ~or_(*(parsed.has_key(k) for k in (*_CHAINED_KEYS, "duplicate_of"))),
        ]
        orders = [
            AITask.user_id == user_id,
            AITask.type == "receipt",
            AITask.status == "completed",
            AITask.matched_transaction_id.is_(None),
            AITask.linked_transaction_id.is_(None),
            parsed["order_mail"].astext == "true",
            parsed["unlinked_reason"].astext == "awaiting_payment",
            parsed["dismissed"].astext.is_(None),
            or_(*mail_keys),
        ]
        mail_ids = (
            await session.execute(select(AITask.id).where(*waiting).order_by(AITask.created_at.desc(), AITask.id).limit(SENDER_CAP))
        ).scalars().all()
        order_ids = (
            await session.execute(select(AITask.id).where(*orders).order_by(AITask.created_at.desc(), AITask.id).limit(SENDER_CAP))
        ).scalars().all()
        await session.commit()
        booked = 0
        for at in range(0, len(mail_ids), SENDER_PART):
            for start in range(at, min(at + SENDER_PART, len(mail_ids)), RECHECK_BATCH):
                booked += await _recheck_batch(session, user_id, mail_ids[start : min(start + RECHECK_BATCH, at + SENDER_PART)], waiting)
        for at in range(0, len(order_ids), SENDER_PART):
            for start in range(at, min(at + SENDER_PART, len(order_ids)), RECHECK_BATCH):
                booked += await _release_orders(session, user_id, order_ids[start : min(start + RECHECK_BATCH, at + SENDER_PART)], orders)
        return booked
    except Exception as exc:  # noqa: BLE001 - a recheck is a convenience
        logger.warning("recheck of a linked sender failed (%s)", exc.__class__.__name__)  # a DB error's text carries row values
        await session.rollback()
        return 0


async def _release_orders(session: AsyncSession, user_id: uuid.UUID, ids: list[uuid.UUID], eligible: list) -> int:
    """Order mails waiting for their payment, whose sender is now linked to an account: each one's waiting receipt is set
    aside and its mail is read again from the stored fields, so it books as a mail of that account."""
    booked = 0
    try:
        await dup.lock_user(session, user_id)
        children = (
            await session.execute(
                select(AITask).where(AITask.id.in_(ids), *eligible).order_by(AITask.created_at.desc(), AITask.id)
                .with_for_update(skip_locked=True).execution_options(populate_existing=True)
            )
        ).scalars().all()
        for child in children:
            if child.matched_transaction_id is not None or child.linked_transaction_id is not None:
                continue  # it joined, or fits, the payment just booked from another mail of this sender
            try:
                async with session.begin_nested():
                    parent_id = uuid.UUID(str((child.parsed_result or {}).get("parent_task_id")))
                    parent = (
                        await session.execute(
                            select(AITask).where(AITask.id == parent_id, AITask.user_id == user_id)
                            .with_for_update(skip_locked=True).execution_options(populate_existing=True)
                        )
                    ).scalar_one_or_none()
                    if parent is None or parent.type != "email" or parent.status != "completed" or parent.linked_transaction_id is not None:
                        raise _NotReleased
                    stored = {
                        k: v for k, v in (parent.parsed_result or {}).items()
                        if k not in ("receipt_task_ids", "order_receipt_id", "order_state")
                    }
                    stored["unlinked_reason"] = "no_account_match"
                    parent.parsed_result = stored
                    await session.delete(child)
                    await session.flush()
                    outcome = await service.rematch_task(session, parent)
                    if not isinstance(outcome, tuple) or outcome[1] is None:  # not booked to the account: it waits as it was
                        raise _NotReleased
                    parent.parsed_result, parent.linked_transaction_id = outcome
                    booked += 1
            except _NotReleased:
                continue
            except Exception as exc:  # noqa: BLE001 - logged without any message content
                logger.warning("release of one order mail failed (%s)", exc.__class__.__name__)
                continue
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return booked


# ------------------------------------------------------------------ status

_health_cache: tuple[float, dict[str, str]] | None = None


def reset_health_cache() -> None:
    global _health_cache
    _health_cache = None


def _local_targets() -> dict[str, str]:
    """Health URL of the bundled local model server this install uses (one router serves both
    the text and the OCR model, so one probe). Remote or in-process models: none."""
    urls = []
    if settings.llm_backend.strip().lower() == "openai_compat" and is_local_server(settings.openai_compat_base_url):
        urls.append(settings.openai_compat_base_url)
    if settings.ocr_backend.strip().lower() == "vlm" and is_local_server(settings.ocr_vlm_base_url):
        urls.append(settings.ocr_vlm_base_url)
    return {"llm": _health_url(urls[0])} if urls else {}


def _health_url(base: str) -> str:
    url = httpx.URL(base)
    return str(url.copy_with(path="/health", query=None))


async def _probe(url: str) -> str:
    """ready | idle | down. Neither request loads a model or wakes a sleeping one.
    A 503 (loading or sleeping) is idle, not down. The router answers /health as soon as it runs,
    so a healthy answer is followed by GET /models: a model that is loading (first download or a
    swap) is idle, a model whose last load failed (no network, out of memory) is down."""
    try:
        async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT) as client:
            resp = await asyncio.wait_for(client.get(url), HEALTH_OVERALL)
            if resp.status_code == 200:
                models = await asyncio.wait_for(client.get(str(httpx.URL(url).copy_with(path="/models"))), HEALTH_OVERALL)
    except (httpx.HTTPError, asyncio.TimeoutError):
        return "down"
    if resp.status_code == 503:
        return "idle"
    if resp.status_code != 200:
        return "down"
    return _router_state(models)


def _router_state(resp: httpx.Response) -> str:
    """State from the router's GET /models, for the models text and ocr. Anything unreadable: ready."""
    try:
        entries = resp.json()["data"]
        states = [e["status"] for e in entries if e.get("id") in ("text", "ocr")]
    except (ValueError, KeyError, TypeError):
        return "ready"
    if any(isinstance(st, dict) and st.get("failed") for st in states):
        return "down"
    if any(isinstance(st, dict) and st.get("value") == "loading" for st in states):
        return "idle"
    return "ready"


def _fresh() -> dict[str, str] | None:
    if _health_cache is not None and time.monotonic() - _health_cache[0] < HEALTH_TTL:
        return _health_cache[1]
    return None


async def model_health() -> dict[str, str]:
    """Probes run together; concurrent callers at cache expiry share one probe round."""
    global _health_cache
    cached = _fresh()
    if cached is not None:
        return cached
    async with _health_lock:
        cached = _fresh()
        if cached is not None:
            return cached
        targets = _local_targets()
        states = await asyncio.gather(*(_probe(url) for url in targets.values()))
        result = dict(zip(targets, states))
        _health_cache = (time.monotonic(), result)
        return result


async def get_status(session: AsyncSession, user_id: uuid.UUID) -> dict:
    counts = dict(
        (
            await session.execute(
                select(AITask.status, func.count())
                .where(AITask.user_id == user_id, AITask.status.in_(("queued", "processing")))
                .group_by(AITask.status)
            )
        ).all()
    )
    oldest = (
        await session.execute(
            select(func.min(AITask.created_at)).where(AITask.user_id == user_id, AITask.status == "queued")
        )
    ).scalar_one()
    age = None if oldest is None else max(int((datetime.now(timezone.utc) - oldest).total_seconds()), 0)
    models = await model_health()
    return {
        "queued": counts.get("queued", 0),
        "processing": counts.get("processing", 0),
        "oldest_queued_age_seconds": age,
        "models": models,
        "models_healthy": all(v != "down" for v in models.values()),
    }
