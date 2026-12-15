"""Contract-note trades (Phase 22.22): booking, re-applying after a snapshot, undo.

Holdings stay snapshots (the Console export, the CDSL/NSDL CAS). A contract note fills the gap until the next
snapshot: an applied trade moves its holding, and applying a snapshot replaces the holdings and re-applies the
account's trades dated after it. Trades on or before the snapshot date are already in it (``superseded``).

Every function takes the caller's session and flushes; the caller commits. Every query is scoped by user_id.
"""

import logging
import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.investments import parsing
from app.models import Holding, HoldingImport, HoldingTrade

logger = logging.getLogger(__name__)

SOURCE = "email_contract_note"  # HoldingImport.source of a contract note waiting for its password
COST_QUANT = Decimal("0.0001")
ZERO = Decimal(0)
LIST_CAP = 100

HELD_TEXT = {
    "no_account": "No account matched this note",
    "unknown_security": "The security could not be matched to an ISIN",
    "oversold": "More was sold than your holdings show",
}


class TradeError(Exception):
    pass


class TradeNotFound(TradeError):
    """Mapped to 404."""


class TradeConflict(TradeError):
    """Mapped to 409."""


async def lock_account(session: AsyncSession, account_id: uuid.UUID) -> None:
    """Serialise everything that moves one account's holdings (a trade, an undo, a snapshot)."""
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('trades:' || :aid))"), {"aid": str(account_id)})


async def latest_snapshot(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> HoldingImport | None:
    """The snapshot the account's holdings now come from: the last one applied (a holdings file, a statement or a CAS;
    never a contract note). An older snapshot applied with force replaces a newer one, so this is by applied time."""
    return (
        await session.execute(
            select(HoldingImport)
            .where(
                HoldingImport.user_id == user_id,
                HoldingImport.account_id == account_id,
                HoldingImport.status == "applied",
                HoldingImport.source != SOURCE,
            )
            .order_by(HoldingImport.applied_at.desc().nulls_last(), HoldingImport.as_of.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _holding(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, isin: str) -> Holding | None:
    return (
        await session.execute(
            select(Holding)
            .where(Holding.user_id == user_id, Holding.account_id == account_id, Holding.isin == isin)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def _cost(value: Decimal) -> Decimal:
    return value.quantize(COST_QUANT, rounding=ROUND_HALF_UP)


async def _book(session: AsyncSession, trade: HoldingTrade) -> str | None:
    """Move the holding by ``trade``. Returns a held reason ("oversold") when it cannot, else None."""
    assert trade.account_id is not None and trade.isin is not None
    held = await _holding(session, trade.user_id, trade.account_id, trade.isin)
    qty, price = trade.quantity, trade.price
    if trade.side == "buy":
        if held is None:
            trade.prev_avg_cost = None
            session.add(
                Holding(
                    user_id=trade.user_id,
                    account_id=trade.account_id,
                    isin=trade.isin,
                    symbol=trade.symbol,
                    name=trade.name,
                    asset_class=parsing.classify(trade.isin, trade.name, "text"),
                    quantity=qty,
                    avg_cost=price,
                    as_of=trade.trade_date,
                )
            )
        else:
            trade.prev_avg_cost = held.avg_cost
            if held.avg_cost is not None and held.quantity > 0:  # a holding with no known cost keeps none
                held.avg_cost = _cost((held.quantity * held.avg_cost + qty * price) / (held.quantity + qty))
            held.quantity = held.quantity + qty
            held.as_of = trade.trade_date
    else:
        if held is None or held.quantity < qty:
            return "oversold"
        trade.prev_avg_cost = held.avg_cost
        remaining = held.quantity - qty
        if remaining == 0:
            await session.delete(held)
        else:
            held.quantity = remaining
            held.as_of = trade.trade_date
    await session.flush()
    return None


async def place(session: AsyncSession, trade: HoldingTrade, snapshot_as_of: date | None) -> str:
    """Decide and apply one trade; sets its status and reason. Returns the status."""
    if trade.account_id is None:
        trade.status, trade.reason = "held", "no_account"
    elif trade.isin is None:
        trade.status, trade.reason = "held", "unknown_security"
    elif snapshot_as_of is not None and trade.trade_date <= snapshot_as_of:
        trade.status, trade.reason = "superseded", "in_snapshot"
    else:
        why = await _book(session, trade)
        trade.status, trade.reason = ("held", why) if why else ("applied", None)
    return trade.status


async def reapply_after_snapshot(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, as_of: date) -> dict:
    """A snapshot just replaced the account's holdings: trades dated after ``as_of`` are re-applied in trade-date order
    (an applied trade, an oversold one the snapshot may now cover, and one a newer snapshot had covered before this
    older one was forced in); the rest are in the snapshot already."""
    rows = list(
        (
            await session.execute(
                select(HoldingTrade)
                .where(
                    HoldingTrade.user_id == user_id,
                    HoldingTrade.account_id == account_id,
                    (HoldingTrade.status.in_(("applied", "superseded")))
                    | ((HoldingTrade.status == "held") & (HoldingTrade.reason == "oversold")),
                )
                .order_by(HoldingTrade.trade_date, HoldingTrade.created_at, HoldingTrade.id)
            )
        ).scalars().all()
    )
    counts = {"reapplied": 0, "superseded": 0, "held": 0}
    for trade in rows:
        if trade.trade_date <= as_of:
            if trade.status != "superseded":
                trade.status, trade.reason = "superseded", "in_snapshot"
                counts["superseded"] += 1
            continue
        status = await place(session, trade, None)
        counts["reapplied" if status == "applied" else "held"] += 1
    await session.flush()
    return counts


async def get_trade(session: AsyncSession, user_id: uuid.UUID, trade_id: uuid.UUID) -> HoldingTrade:
    trade = (
        await session.execute(select(HoldingTrade).where(HoldingTrade.id == trade_id, HoldingTrade.user_id == user_id))
    ).scalar_one_or_none()
    if trade is None:
        raise TradeNotFound("Trade not found")
    return trade


async def _moved_later(session: AsyncSession, item: HoldingTrade) -> bool:
    """Whether another applied trade may have moved the same holding after ``item`` (in the order trades are applied).
    Notes read in one transaction share created_at, so a tie on the same day counts as later."""
    later = (HoldingTrade.trade_date > item.trade_date) | (
        (HoldingTrade.trade_date == item.trade_date) & (HoldingTrade.created_at >= item.created_at)
    )
    hit = (
        await session.execute(
            select(HoldingTrade.id)
            .where(
                HoldingTrade.user_id == item.user_id,
                HoldingTrade.account_id == item.account_id,
                HoldingTrade.isin == item.isin,
                HoldingTrade.status == "applied",
                HoldingTrade.id != item.id,
                later,
            )
            .limit(1)
        )
    ).first()
    return hit is not None


async def undo(session: AsyncSession, user_id: uuid.UUID, trade_id: uuid.UUID) -> dict:
    """Undo a whole note on its account: its applied trades are reversed exactly, or none are. A held trade is dismissed."""
    trade = await get_trade(session, user_id, trade_id)
    if trade.status == "held":
        trade.status, trade.reason = "undone", "dismissed"
        await session.flush()
        return {"undone": 1}
    if trade.status != "applied" or trade.account_id is None:
        raise TradeConflict(f"This trade is already {trade.status}")
    await lock_account(session, trade.account_id)
    group = list(
        (
            await session.execute(
                select(HoldingTrade)
                .where(
                    HoldingTrade.user_id == user_id,
                    HoldingTrade.account_id == trade.account_id,
                    HoldingTrade.contract_note_no == trade.contract_note_no,
                    HoldingTrade.status == "applied",
                )
                .order_by(HoldingTrade.trade_date.desc(), HoldingTrade.created_at.desc(), HoldingTrade.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
    )
    if not group:  # a snapshot or another undo got there first
        raise TradeConflict("This note is no longer applied")
    for item in group:
        assert item.isin is not None and item.account_id is not None
        held = await _holding(session, user_id, item.account_id, item.isin)
        if item.side == "buy":
            if held is None or held.quantity < item.quantity:
                raise TradeConflict(
                    f"Cannot undo: you have sold some of the {item.symbol} bought in this note. Undo or fix that first."
                )
            remaining = held.quantity - item.quantity
            if remaining == 0:
                await session.delete(held)
            else:
                if not await _moved_later(session, item):  # nothing changed the cost since: restore it exactly
                    held.avg_cost = item.prev_avg_cost
                elif held.avg_cost is not None:
                    reverted = (held.quantity * held.avg_cost - item.quantity * item.price) / remaining
                    held.avg_cost = _cost(reverted) if reverted > 0 else item.prev_avg_cost
                held.quantity = remaining
        else:
            if held is None:
                session.add(
                    Holding(
                        user_id=user_id,
                        account_id=item.account_id,
                        isin=item.isin,
                        symbol=item.symbol,
                        name=item.name,
                        asset_class=parsing.classify(item.isin, item.name, "text"),
                        quantity=item.quantity,
                        avg_cost=item.prev_avg_cost,
                        as_of=item.trade_date,
                    )
                )
            else:
                held.quantity = held.quantity + item.quantity
        item.status, item.reason = "undone", "undone"
        await session.flush()
    return {"undone": len(group)}


async def assign_account(session: AsyncSession, user_id: uuid.UUID, trade_id: uuid.UUID, account_id: uuid.UUID) -> dict:
    """Give a note's unassigned trades an account and book them under the usual rules. The account has already been
    checked as the caller's active brokerage account."""
    trade = await get_trade(session, user_id, trade_id)
    if trade.status != "held" or trade.reason != "no_account":
        raise TradeConflict("This trade already has an account")
    await lock_account(session, account_id)
    group = list(
        (
            await session.execute(
                select(HoldingTrade)
                .where(
                    HoldingTrade.user_id == user_id,
                    HoldingTrade.account_id.is_(None),
                    HoldingTrade.contract_note_no == trade.contract_note_no,
                    HoldingTrade.status == "held",
                    HoldingTrade.reason == "no_account",
                )
                .order_by(HoldingTrade.trade_date, HoldingTrade.id)
                .with_for_update()  # two requests naming different accounts must not both book the note
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
    )
    if not group:
        raise TradeConflict("This trade already has an account")
    snapshot = await latest_snapshot(session, user_id, account_id)
    out = {"applied": 0, "held": 0, "superseded": 0}
    for item in group:
        clash = (
            await session.execute(
                select(HoldingTrade.id).where(
                    HoldingTrade.user_id == user_id,
                    HoldingTrade.account_id == account_id,
                    HoldingTrade.contract_note_no == item.contract_note_no,
                    HoldingTrade.symbol == item.symbol,
                    HoldingTrade.side == item.side,
                )
            )
        ).first()
        if clash is not None:  # the same note was already read for this account
            item.status, item.reason = "undone", "duplicate"
            continue
        item.account_id = account_id
        status = await place(session, item, snapshot.as_of if snapshot else None)
        out[status if status in out else "held"] += 1
    await session.flush()
    return out


def _trade_view(t: HoldingTrade) -> dict:
    return {
        "id": t.id,
        "account_id": t.account_id,
        "trade_date": t.trade_date,
        "symbol": t.symbol,
        "name": t.name,
        "side": t.side,
        "quantity": t.quantity,
        "price": t.price,
        "contract_note_no": t.contract_note_no,
        "status": t.status,
        "reason": t.reason,
        "reason_text": HELD_TEXT.get(t.reason or "") if t.status == "held" else None,
    }


async def portfolio_trades(session: AsyncSession, user_id: uuid.UUID, account_ids: list[uuid.UUID]) -> dict:
    """Per account: the last snapshot, the applied trades dated after it and the held ones; plus the held trades that
    have no account yet."""
    out: dict = {"unassigned": []}
    snapshots: dict[uuid.UUID, HoldingImport | None] = {}
    for account_id in account_ids:
        snapshots[account_id] = await latest_snapshot(session, user_id, account_id)
    rows = list(
        (
            await session.execute(
                select(HoldingTrade)
                .where(
                    HoldingTrade.user_id == user_id,
                    HoldingTrade.status.in_(("applied", "held")),
                    (HoldingTrade.account_id.in_(account_ids)) | (HoldingTrade.account_id.is_(None)),
                )
                .order_by(HoldingTrade.trade_date.desc(), HoldingTrade.created_at.desc(), HoldingTrade.id)
                .limit(LIST_CAP * (len(account_ids) + 1))
            )
        ).scalars().all()
    )
    for account_id in account_ids:
        snap = snapshots[account_id]
        mine = [t for t in rows if t.account_id == account_id]
        out[account_id] = {
            "last_snapshot": None if snap is None else {"source": snap.source, "as_of": snap.as_of},
            "trades": [
                _trade_view(t)
                for t in mine
                if t.status == "applied" and (snap is None or t.trade_date > snap.as_of)
            ][:LIST_CAP],
            "held_trades": [_trade_view(t) for t in mine if t.status == "held"][:LIST_CAP],
        }
    out["unassigned"] = [_trade_view(t) for t in rows if t.account_id is None and t.status == "held"][:LIST_CAP]
    return out


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def processing_text(summaries: list[dict]) -> str:
    """The Processing line for a mail's contract notes: "Contract note: 3 trades applied to Zerodha"."""
    applied = sum(int(s.get("applied") or 0) for s in summaries)
    held = sum(int(s.get("held") or 0) for s in summaries)
    superseded = sum(int(s.get("superseded") or 0) for s in summaries)
    duplicate = sum(int(s.get("duplicate") or 0) for s in summaries)
    unreadable = sum(1 for s in summaries if s.get("state") == "unreadable")
    empty = sum(1 for s in summaries if s.get("state") == "no_trades")
    accounts = list(dict.fromkeys(s["account"] for s in summaries if s.get("account")))
    parts: list[str] = []
    if applied:
        parts.append(f"{_plural(applied, 'trade')} applied" + (f" to {', '.join(accounts)}" if accounts else ""))
    if held:
        why = list(
            dict.fromkeys(HELD_TEXT.get(r, r).rstrip(".").lower() for s in summaries for r in s.get("held_reasons", []) if r)
        )
        parts.append(f"{_plural(held, 'trade')} held" + (f" ({'; '.join(why)})" if why else ""))
    if superseded:
        parts.append(f"{_plural(superseded, 'trade')} already in your holdings snapshot")
    if duplicate:
        parts.append(f"{_plural(duplicate, 'trade')} already read")
    if empty and not (applied or held or superseded or duplicate):
        parts.append("no equity delivery trades")
    if unreadable:
        parts.append("could not be read")
    return "Contract note: " + ("; ".join(parts) if parts else "nothing to apply")
