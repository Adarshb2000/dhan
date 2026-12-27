"""Send one email through the configured SMTP server (Phase 24.1). No FastAPI types.

stdlib smtplib inside a thread, a 20-second timeout. Nothing here logs or returns SMTP_PASSWORD, and an
EmailFailed message never carries server text beyond the class of the failure.
"""

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr

from app.config import settings

TIMEOUT_SECONDS = 20


class EmailFailed(Exception):
    """The message was not sent. The text is safe to show an admin."""


def _build(to: str, subject: str, text: str, html: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = settings.smtp_from
    msg["To"] = to
    msg["Subject"] = subject
    domain = parseaddr(settings.smtp_from)[1].rpartition("@")[2] or None
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    return msg


def _deliver(msg: EmailMessage) -> None:
    security = settings.smtp_security
    context = ssl.create_default_context()
    if not settings.smtp_verify_cert:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    host, port = settings.smtp_host.strip(), settings.smtp_port
    if security == "tls":
        client = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_SECONDS, context=context)
    else:
        client = smtplib.SMTP(host, port, timeout=TIMEOUT_SECONDS)
    with client:
        if security == "starttls":
            client.starttls(context=context)
        if settings.smtp_user:
            client.login(settings.smtp_user, settings.smtp_password)
        client.send_message(msg)


def _reason(exc: Exception) -> str:
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "The mail server refused the login"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "The mail server refused the recipient"
    if isinstance(exc, smtplib.SMTPResponseException):
        return f"The mail server answered {exc.smtp_code}"
    if isinstance(exc, (TimeoutError, ConnectionError, OSError, smtplib.SMTPServerDisconnected)):
        return "Could not reach the mail server"
    return "The mail server did not accept the message"


async def send(to: str, subject: str, text: str, html: str) -> None:
    """Raises EmailFailed. Callers decide what a failure means."""
    if not settings.email_enabled:
        raise EmailFailed("Email is not set up on this server")
    try:
        msg = _build(to, subject, text, html)
    except (ValueError, TypeError) as exc:  # a header the message format refuses (a line break in an address)
        raise EmailFailed("The address or subject cannot be used") from exc
    try:
        await asyncio.to_thread(_deliver, msg)
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        raise EmailFailed(_reason(exc)) from None
    except ValueError:  # includes UnicodeError: an address or header that cannot be encoded
        raise EmailFailed("The address or subject cannot be used") from None
