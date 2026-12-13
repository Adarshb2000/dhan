"""Accounts linked to senders (Phase 22.16): a wallet's mails carry no account number, so the verified sender decides.

A link ties one sender to one account of the user: a mail address whose DKIM proof Paisa checked itself (22.5), or an SMS
operator-prefixed sender ID. The sender is the same keyed hash the trusted senders use; the address is never stored. A
link is used only when a read has no account or card number (a number always wins), and never for an unverified From. Such a
read is booked to the linked account at once. The card or bank debit that paid for it is found by the ``linked_twin`` rule
of ``app.ai.duplicates`` (a possible duplicate, never merged on its own).

Nothing here logs a sender or a message.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Account, AccountSender, AITask
from app.trusted import service as trusted

LINKABLE = ("wallet", "bank", "credit_card")  # money that a sender's payment mail can move; never derived balances


class LinkError(Exception):
    """Base for link failures; the router maps subclasses to HTTP codes."""


class LinkNotFound(LinkError):
    pass


class LinkInvalid(LinkError):
    pass


class LinkConflict(LinkError):
    pass


async def account_for(session: AsyncSession, user_id: uuid.UUID, sender: trusted.Sender | None) -> Account | None:
    """The user's active account this verified sender is linked to, else None."""
    if sender is None:
        return None
    return (
        await session.execute(
            select(Account)
            .join(AccountSender, AccountSender.account_id == Account.id)
            .where(
                AccountSender.user_id == user_id,
                AccountSender.kind == sender.kind,
                AccountSender.sender_hash == sender.hash,
                Account.user_id == user_id,
                Account.is_active.is_(True),
                Account.type.in_(LINKABLE),
            )
        )
    ).scalar_one_or_none()


# --------------------------------------------------------------------------- the links themselves


async def list_links(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> list[AccountSender]:
    await _owned_account(session, user_id, account_id)
    return list(
        (
            await session.execute(
                select(AccountSender)
                .where(AccountSender.user_id == user_id, AccountSender.account_id == account_id)
                .order_by(AccountSender.created_at, AccountSender.id)
            )
        ).scalars()
    )


async def _owned_account(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> Account:
    account = (
        await session.execute(select(Account).where(Account.id == account_id, Account.user_id == user_id, Account.is_active.is_(True)))
    ).scalar_one_or_none()
    if account is None:
        raise LinkNotFound("Account not found")
    return account


async def add_link(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, task_id: uuid.UUID) -> AccountSender:
    """Link the verified sender of a Review item to the account. The sender comes from the item itself (what Paisa checked when
    it read the message), never from the request. Idempotent for the same account; another account holding it is a conflict."""
    account = await _owned_account(session, user_id, account_id)
    if account.type not in LINKABLE:
        raise LinkInvalid("This kind of account cannot be linked to a sender")
    task = (await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user_id))).scalar_one_or_none()
    if task is None:
        raise LinkNotFound("Item not found")
    ref = (task.parsed_result or {}).get("verified_sender")
    sender = trusted.sender_in({"sender": ref})
    if sender is None:
        raise LinkInvalid("This message has no verified sender")
    existing = (
        await session.execute(
            select(AccountSender).where(
                AccountSender.user_id == user_id, AccountSender.kind == sender.kind, AccountSender.sender_hash == sender.hash
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.account_id != account.id:
            raise LinkConflict("This sender is already linked to another account")
        return existing
    link = AccountSender(user_id=user_id, account_id=account.id, kind=sender.kind, sender_hash=sender.hash, label=sender.label[:100])
    session.add(link)
    try:
        await session.commit()
    except IntegrityError as exc:  # linked to an account at the same moment
        await session.rollback()
        raise LinkConflict("This sender is already linked to another account") from exc
    return link


async def remove_link(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, link_id: uuid.UUID) -> None:
    row = (
        await session.execute(
            select(AccountSender).where(
                AccountSender.id == link_id, AccountSender.user_id == user_id, AccountSender.account_id == account_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise LinkNotFound("Link not found")
    await session.delete(row)
    await session.commit()
