"""Known devices and the new sign-in alert (Phase 24.1). No FastAPI types here.

A device is a browser's random id (never an IP address). The alert text holds the time and a short browser/system
name from the user agent, nothing else about the sign-in.
"""

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.email import sender, templates
from app.models import KnownDevice, User

logger = logging.getLogger(__name__)

# At most one alert per user in this time, so a burst of new devices sends one message.
ALERT_EVERY = timedelta(minutes=10)
IST = timezone(timedelta(hours=5, minutes=30))
_AGENT_MAX = 200


@dataclass
class Alert:
    to: str
    name: str
    when: str
    device: str


def describe_agent(agent: str | None) -> str:
    """"Safari on iPhone". Order matters: most browsers also say "Safari" and "Chrome"."""
    agent = agent or ""
    browser = next(
        (name for pattern, name in (
            (r"Edg(e|A|iOS)?/", "Edge"), (r"OPR/|Opera", "Opera"), (r"Firefox/|FxiOS/", "Firefox"),
            (r"Chrome/|CriOS/", "Chrome"), (r"Safari/", "Safari"),
        ) if re.search(pattern, agent)),
        "A browser",
    )
    system = next(
        (name for pattern, name in (
            (r"iPhone", "iPhone"), (r"iPad", "iPad"), (r"Android", "Android"), (r"Windows", "Windows"),
            (r"Macintosh|Mac OS X", "Mac"), (r"CrOS", "ChromeOS"), (r"Linux", "Linux"),
        ) if re.search(pattern, agent)),
        None,
    )
    return f"{browser} on {system}" if system else browser


def _hash(user: User, device_id: str) -> str:
    return hashlib.sha256(f"{user.id}:{device_id}".encode()).hexdigest()


async def record(
    session: AsyncSession, user: User, device_id: str | None, user_agent: str | None, *, alert: bool = True
) -> Alert | None:
    """Remember this browser for the user. Returns an Alert to send when it is new, the user already has another
    device and an address, and no alert went out in the last ALERT_EVERY. Commits. Does nothing when email is off."""
    if not device_id or not settings.email_enabled:
        return None
    device_hash = _hash(user, device_id)
    address, name, user_id = user.email, user.name, user.id  # read now: the commit below expires the row
    agent = (user_agent or "")[:_AGENT_MAX] or None
    inserted = (
        await session.execute(
            insert(KnownDevice)
            .values(user_id=user_id, device_hash=device_hash, user_agent=agent)
            .on_conflict_do_nothing(constraint="uq_known_devices_user_device")
            .returning(KnownDevice.id)
        )
    ).scalar_one_or_none()
    if inserted is None:
        await session.execute(
            update(KnownDevice)
            .where(KnownDevice.user_id == user_id, KnownDevice.device_hash == device_hash)
            .values(last_seen=func.now(), user_agent=agent)
        )
        await session.commit()
        return None
    # One alert decision per user at a time: a concurrent sign-in waits here, then sees this one's alerted_at.
    await session.execute(select(User.id).where(User.id == user_id).with_for_update())
    other = exists().where(KnownDevice.user_id == user_id, KnownDevice.id != inserted)
    recent = exists().where(KnownDevice.user_id == user_id, KnownDevice.alerted_at > func.now() - ALERT_EVERY)
    send = bool(alert and address and (await session.execute(select(other & ~recent))).scalar_one())
    if send:
        await session.execute(update(KnownDevice).where(KnownDevice.id == inserted).values(alerted_at=func.now()))
    await session.commit()
    if not send:
        return None
    return Alert(
        to=address,
        name=name,
        when=datetime.now(IST).strftime("%-d %b %Y, %H:%M"),
        device=describe_agent(agent),
    )


async def send_alert(alert: Alert) -> None:
    """Runs after the response. A failure is logged without the address or any secret, never shown."""
    subject, text, html = templates.new_sign_in(
        name=alert.name, when=alert.when, device=alert.device, site=settings.public_url.strip().rstrip("/")
    )
    try:
        await sender.send(alert.to, subject, text, html)
    except sender.EmailFailed as exc:
        logger.warning("new sign-in alert not sent: %s", exc)
    except Exception as exc:  # noqa: BLE001 - nothing here may reach the person who signed in
        logger.warning("new sign-in alert not sent (%s)", type(exc).__name__)
