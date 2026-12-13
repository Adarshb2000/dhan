"""Accounts linked to senders (Phases 22.16 and 22.21): a wallet's mails carry no account number, so the sender decides.

A link ties one sender to one account of the user. A sender is a keyed hash, never the address (the same family the trusted
senders use). A mail link holds up to two keys: ``sender_hash``, the DKIM-verified key of 22.16, and ``group_hash``, the Review
group key every read of that address carries. A link is used only when a read has no account or card number (a number always
wins), and never for a non-linkable account. Such a read is booked to the linked account at once. The card or bank debit that
paid for it is found by the ``linked_twin`` rule of ``app.ai.duplicates``.

* Live mail: only when its DKIM proof checked out (a spoofed From never books).
* Imported mail: by its From address, unsigned. The owner uploaded their own mailbox export, and the link is explicit.
* SMS: the operator-prefixed sender ID, as before.

Adding a link books the reads that wait for it (``app.ai.processing.recheck_sender``). Nothing here logs a sender or a message.
"""

import uuid
from email.utils import parseaddr

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.mail import dkim_check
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


async def account_for(
    session: AsyncSession, user_id: uuid.UUID, sender: trusted.Sender | None, group: trusted.Sender | None = None, *,
    imported: bool = False,
) -> Account | None:
    """The user's active account this sender is linked to, else None. ``sender`` is the DKIM-verified sender of a live read
    (or an SMS operator ID); ``group`` is the Review group key of the From address, used for a verified live mail and for an
    imported mail (``imported``), never for an unsigned live one."""
    clauses = []
    if sender is not None:
        clauses.append(and_(AccountSender.kind == sender.kind, AccountSender.sender_hash == sender.hash))
    if group is not None and group.kind == "mail" and (sender is not None or imported):
        clauses.append(AccountSender.group_hash == group.hash)
    if not clauses:
        return None
    found = (
        (
            await session.execute(
                select(Account)
                .join(AccountSender, AccountSender.account_id == Account.id)
                .where(
                    AccountSender.user_id == user_id,
                    or_(*clauses),
                    Account.user_id == user_id,
                    Account.is_active.is_(True),
                    Account.type.in_(LINKABLE),
                )
            )
        )
        .scalars()
        .unique()
        .all()
    )
    return found[0] if len(found) == 1 else None  # two accounts claim it: never guess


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


async def linkable_account(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID) -> Account:
    account = await _owned_account(session, user_id, account_id)
    if account.type not in LINKABLE:
        raise LinkInvalid("This kind of account cannot be linked to a sender")
    return account


async def _existing(
    session: AsyncSession, user_id: uuid.UUID, *, sender: trusted.Sender | None, group: trusted.Sender | None
) -> list[AccountSender]:
    clauses = []
    if sender is not None:
        clauses.append(and_(AccountSender.kind == sender.kind, AccountSender.sender_hash == sender.hash))
    if group is not None:
        clauses.append(AccountSender.group_hash == group.hash)
    if not clauses:
        return []
    return list((await session.execute(select(AccountSender).where(AccountSender.user_id == user_id, or_(*clauses)))).scalars())


async def make_link(
    session: AsyncSession, user_id: uuid.UUID, account: Account, *, sender: trusted.Sender | None, group: trusted.Sender | None
) -> AccountSender:
    """Link a sender to the account (flush only: the caller commits). Idempotent for the same account, and it fills in a
    key the existing link lacks; another account holding the sender is a conflict."""
    label = (group or sender).label[:100]
    rows = await _existing(session, user_id, sender=sender, group=group)
    if any(r.account_id != account.id for r in rows):
        raise LinkConflict("This sender is already linked to another account")
    if len(rows) > 1:  # one link holds the verified key, another the group key, both on this account: nothing to add
        return rows[0]
    if rows:
        link = rows[0]
        if sender is not None and link.sender_hash is None:
            link.sender_hash = sender.hash
        if group is not None and link.group_hash is None:
            link.group_hash = group.hash
        try:
            async with session.begin_nested():
                await session.flush()
        except IntegrityError as exc:  # the other key was linked elsewhere at the same moment
            raise LinkConflict("This sender is already linked to another account") from exc
        return link
    link = AccountSender(
        user_id=user_id, account_id=account.id, kind=(sender or group).kind,
        sender_hash=None if sender is None else sender.hash, group_hash=None if group is None else group.hash, label=label,
    )
    session.add(link)
    try:
        async with session.begin_nested():
            await session.flush()
    except IntegrityError as exc:  # linked to an account at the same moment
        raise LinkConflict("This sender is already linked to another account") from exc
    return link


async def _commit(session: AsyncSession, link: AccountSender) -> AccountSender:
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise LinkConflict("This sender is already linked to another account") from exc
    return link


async def add_link(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, task_id: uuid.UUID) -> AccountSender:
    """Link the verified sender of a Review item to the account. The sender comes from the item itself (what Paisa checked when
    it read the message), never from the request. Idempotent for the same account; another account holding it is a conflict."""
    account = await linkable_account(session, user_id, account_id)
    task = (await session.execute(select(AITask).where(AITask.id == task_id, AITask.user_id == user_id))).scalar_one_or_none()
    if task is None:
        raise LinkNotFound("Item not found")
    parsed = task.parsed_result or {}
    sender = trusted.sender_in({"sender": parsed.get("verified_sender")})
    if sender is None:
        raise LinkInvalid("This message has no verified sender")
    group = trusted.sender_in({"sender": parsed.get("sender_group")}) if sender.kind == "mail" else None
    link = await make_link(session, user_id, account, sender=sender, group=group)
    return await _commit(session, link)


def mail_address(address: str) -> tuple[trusted.Sender, trusted.Sender]:
    """The two keys of a typed mail address: (DKIM-verified key, Review group key). The address is lower-cased and keyed
    exactly as a read's From is; it is never stored. A webmail address (many people share the domain) is refused."""
    parsed = parseaddr((address or "").strip())[1].strip().lower()
    local, at, domain = parsed.rpartition("@")
    domain = domain.rstrip(".")
    if not at or not local or "." not in domain or " " in parsed:
        raise LinkInvalid("Enter a mail address such as no-reply@example.com")
    if dkim_check.is_webmail(domain):
        raise LinkInvalid("A webmail address is shared by many people and cannot be linked")
    sender = trusted.mail_sender(parsed)
    group = trusted.group_sender_of("email", {"from": parsed})
    if sender is None or group is None:
        raise LinkInvalid("Enter a mail address such as no-reply@example.com")
    return sender, group


async def add_address(session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, address: str) -> AccountSender:
    account = await linkable_account(session, user_id, account_id)
    sender, group = mail_address(address)
    link = await make_link(session, user_id, account, sender=sender, group=group)
    return await _commit(session, link)


def group_from_key(key: str, label: str) -> trusted.Sender:
    """A Review sender group (``"<kind>:<hash>"``) as a sender. Only mail groups can be linked."""
    kind, _, digest = (key or "").partition(":")
    if kind != "mail" or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise LinkInvalid("Only a mail sender can be linked to an account")
    return trusted.Sender("mail", digest, (label or "")[:100])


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
