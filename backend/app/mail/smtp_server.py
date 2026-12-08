"""SMTP receiver: python -m app.mail.smtp_server

Listens on 0.0.0.0:2525 (compose publishes it as port 25) and hands each accepted message to
app.mail.service.ingest_raw. It runs on the process's own event loop, so the shared database
engine belongs to that loop. Logs name exception classes only; mail content and addresses are private.
"""

import asyncio
import datetime
import logging
import os
import signal
import sys
import ssl
import time
from collections import deque
from pathlib import Path

from aiosmtpd.smtp import SMTP, Envelope, Session
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.mail import service

logger = logging.getLogger("mail-receiver")

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 2525
MAX_RECIPIENTS = 5
RATE_LIMIT = 200  # messages per peer address
RATE_WINDOW = 3600.0
REJECT_LIMIT = 1000  # rejected recipients per peer and hour
SWEEP_AT = 10_000
SWEEP_EVERY = 60.0
MAX_KEYS = 50_000


class TlsConfigError(Exception):
    """MAIL_TLS_CERT and MAIL_TLS_KEY must be set together (or both left empty)."""


class PeerRateLimiter:
    """In-memory sliding window per peer address, bounded like the login limiter."""

    def __init__(self, limit: int = RATE_LIMIT, window: float = RATE_WINDOW) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, deque[float]] = {}
        self._last_sweep = float("-inf")

    def _prune(self, ip: str, now: float) -> deque[float]:
        q = self._hits.get(ip)
        if q is None:
            return deque()
        while q and now - q[0] >= self.window:
            q.popleft()
        if not q:
            self._hits.pop(ip, None)
        return q

    def blocked(self, ip: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        return len(self._prune(ip, now)) >= self.limit

    def hit(self, ip: str, now: float | None = None) -> bool:
        """Count one message. False (and not counted) when the peer is over the limit."""
        now = time.monotonic() if now is None else now
        q = self._prune(ip, now)
        if len(q) >= self.limit:
            return False
        self._hits.setdefault(ip, deque()).append(now)
        if len(self._hits) > SWEEP_AT and now - self._last_sweep >= SWEEP_EVERY:
            self._last_sweep = now  # a full sweep is O(n): do it at most once per SWEEP_EVERY seconds
            for key in list(self._hits):
                self._prune(key, now)
        while len(self._hits) > MAX_KEYS:  # dicts keep insertion order: drop the oldest keys
            self._hits.pop(next(iter(self._hits)))
        return True


class MailHandler:
    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        limiter: PeerRateLimiter | None = None,
        reject_limiter: PeerRateLimiter | None = None,
    ) -> None:
        self.session_maker = session_maker
        # Messages per peer. Peers are keyed by the connecting address; behind Docker's userland
        # proxy (Docker Desktop, some IPv6 setups) every sender can appear as the gateway address
        # and then shares one bucket, so these limits are a coarse safety net, not per-sender.
        self.limiter = limiter or PeerRateLimiter()
        # Rejected recipients (guessing aliases) count separately and more generously.
        self.reject_limiter = reject_limiter or PeerRateLimiter(limit=REJECT_LIMIT)

    @staticmethod
    def _tls_version(session: Session) -> str:
        """Negotiated TLS version of this SMTP session, or "none" for plain SMTP."""
        ssl_object = (session.ssl or {}).get("ssl_object")
        version = ssl_object.version() if ssl_object is not None else None
        return version or "none"

    @staticmethod
    def _peer(session: Session) -> str:
        peer = session.peer
        return str(peer[0]) if isinstance(peer, (tuple, list)) and peer else "unknown"

    async def handle_RCPT(self, server, session: Session, envelope: Envelope, address: str, rcpt_options) -> str:
        peer = self._peer(session)
        if self.limiter.blocked(peer) or self.reject_limiter.blocked(peer):
            return "421 4.7.0 Too many messages, try again later"
        if len(envelope.rcpt_tos) >= MAX_RECIPIENTS:
            return "452 4.5.3 Too many recipients"
        try:
            async with self.session_maker() as db:
                recipient = await service.resolve_recipient(db, address)
        except service.MailDisabled:
            return "421 4.3.2 Mail is not enabled here"
        except service.UnknownRecipient:
            self.reject_limiter.hit(peer)
            return "550 5.1.1 No such user"
        except Exception as exc:  # noqa: BLE001 — a database hiccup is the sender's cue to retry
            logger.warning("recipient check failed: %s", exc.__class__.__name__)
            return "451 4.3.0 Temporary local problem"
        # The same alias addressed twice (or with different +tags) is stored once.
        seen: set = envelope.__dict__.setdefault("paisa_alias_ids", set())
        if recipient.alias_id not in seen:
            seen.add(recipient.alias_id)
            envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session: Session, envelope: Envelope) -> str:
        if not self.limiter.hit(self._peer(session)):
            return "421 4.7.0 Too many messages, try again later"
        temporary = False
        tls_version = self._tls_version(session)
        for rcpt in envelope.rcpt_tos:
            try:
                async with self.session_maker() as db:
                    await service.ingest_raw(db, rcpt, envelope.content, source="smtp", transport_tls=tls_version)
            except service.TooLarge:
                return "552 5.3.4 Message too large"
            except service.MailDisabled:
                return "421 4.3.2 Mail is not enabled here"
            except service.UnknownRecipient:
                logger.info("recipient disappeared before delivery")  # alias rotated mid-session: nothing to store
            except Exception as exc:  # noqa: BLE001
                logger.warning("mail ingest failed: %s", exc.__class__.__name__)
                temporary = True
        if temporary:
            # The sender retries the whole message; the Message-ID check drops copies already stored.
            return "451 4.3.0 Temporary local problem"
        return "250 OK"


# --------------------------------------------------------------------------- TLS


def _cert_name() -> str:
    """Name on the self-signed certificate: the MX host when set, else the mail domain."""
    return (settings.mail_mx_host.strip() or settings.mail_domain.strip()).lower().rstrip(".") or "localhost"


def _generate_self_signed(domain: str, cert_path: Path, key_path: Path) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(domain)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cert_path.parent.chmod(0o700)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # never world-readable, even briefly
    with os.fdopen(fd, "wb") as fh:
        fh.write(pem)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def build_tls_context() -> ssl.SSLContext:
    """MAIL_TLS_CERT/MAIL_TLS_KEY when both are set, else a self-signed certificate named
    MAIL_MX_HOST (or MAIL_DOMAIN) kept in DATA_DIR/mail/ and remade when that name changes.
    Senders use it opportunistically, so a self-signed one is enough."""
    if bool(settings.mail_tls_cert) != bool(settings.mail_tls_key):
        raise TlsConfigError("Set both MAIL_TLS_CERT and MAIL_TLS_KEY, or neither")
    if settings.mail_tls_cert and settings.mail_tls_key:
        cert_path, key_path = Path(settings.mail_tls_cert), Path(settings.mail_tls_key)
        logger.info("TLS certificate: configured files (MAIL_TLS_CERT/MAIL_TLS_KEY)")
    else:
        folder = Path(settings.data_dir) / "mail"
        cert_path, key_path = folder / "selfsigned.crt", folder / "selfsigned.key"
        name_path = folder / "selfsigned.name"
        name = _cert_name()
        current = name_path.read_text().strip() if name_path.is_file() else None
        if not (cert_path.is_file() and key_path.is_file()) or current != name:
            _generate_self_signed(name, cert_path, key_path)
            name_path.write_text(name)
        logger.info("TLS certificate: self-signed, name %s", name)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(cert_path), str(key_path))
    return context


# --------------------------------------------------------------------------- server


async def start_server(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    host: str = LISTEN_HOST,
    port: int = LISTEN_PORT,
    limiter: PeerRateLimiter | None = None,
    tls_context: ssl.SSLContext | None = None,
) -> asyncio.AbstractServer:
    """Start listening on the running loop. STARTTLS is offered, never required."""
    # aiosmtpd logs every command (MAIL FROM / RCPT TO addresses) at INFO on "mail.log". Addresses are private.
    logging.getLogger("mail.log").setLevel(logging.WARNING)
    handler = MailHandler(session_maker, limiter)
    loop = asyncio.get_running_loop()
    tls = tls_context if tls_context is not None else build_tls_context()

    def factory() -> SMTP:
        return SMTP(
            handler,
            data_size_limit=settings.mail_max_bytes,
            tls_context=tls,
            require_starttls=False,
            hostname=(settings.mail_mx_host.strip() or settings.mail_domain.strip()).rstrip(".") or None,
            ident="paisa",
        )

    return await loop.create_server(factory, host, port)


async def main() -> None:
    from app.database import async_session_maker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if not service.mail_enabled():
        logger.warning("MAIL_DOMAIN or SECRETS_KEY is not set: every message will be answered with 421")
    try:
        server = await start_server(async_session_maker)
    except TlsConfigError as exc:
        logger.error("%s", exc)
        sys.exit(1)
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_: shutdown.set())
    logger.info("mail receiver listening on %s:%d", LISTEN_HOST, LISTEN_PORT)
    await shutdown.wait()
    server.close()
    await server.wait_closed()
    logger.info("mail receiver stopped")


if __name__ == "__main__":
    asyncio.run(main())
