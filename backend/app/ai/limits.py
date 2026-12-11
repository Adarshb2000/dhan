"""Request-size guard for POST /ai/email and POST /ai/receipt (pure ASGI middleware).

Rejects on a declared oversized Content-Length before the app runs, and counts
actual body bytes as they stream in, so chunked requests (no Content-Length)
are capped too. FastAPI turns exceptions raised while reading the body into a
400, so on overflow we flag it and replace whatever response the app produces
with a 413.
"""

import json
import re

EMAIL_PATH = "/ai/email"
RECEIPT_PATH = "/ai/receipt"
MAIL_IMPORT_CHUNK_MAX = 16 * 1024 * 1024  # one PUT /mail/imports/{id}/files/{n} body
_MAIL_CHUNK_PATH = re.compile(r"^/mail/imports/[0-9a-fA-F-]{36}/files/\d{1,4}$")
FOUR_MIB = 4 * 1024 * 1024
ONE_MIB = 1024 * 1024


def mail_import_max_bytes() -> int:
    """Total of the uploaded export files (MAIL_IMPORT_MAX_BYTES)."""
    from app.config import settings

    return settings.mail_import_max_bytes


def mail_import_max_messages() -> int:
    from app.config import settings

    return settings.mail_import_max_messages


def email_body_limit() -> int:
    from app.config import settings

    return int(settings.max_attachment_bytes * 1.5) + FOUR_MIB


def receipt_body_limit() -> int:
    """Raw multipart body: the file cap plus headroom for boundaries / form fields."""
    from app.config import settings

    return settings.max_attachment_bytes + ONE_MIB


def _limit_for(path: str, method: str = "POST") -> int | None:
    if method == "PUT":
        return MAIL_IMPORT_CHUNK_MAX + ONE_MIB if _MAIL_CHUNK_PATH.match(path) else None
    if path == EMAIL_PATH:
        return email_body_limit()
    if path == RECEIPT_PATH:
        return receipt_body_limit()
    return None


class _TooLarge(Exception):
    pass


async def _send_413(send) -> None:
    body = json.dumps({"detail": "Request body too large"}).encode()
    await send({"type": "http.response.start", "status": 413,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


class EmailBodyLimitMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        limit = (
            _limit_for(scope["path"], scope["method"])
            if scope["type"] == "http" and scope["method"] in ("POST", "PUT")
            else None
        )
        if limit is None:
            await self.app(scope, receive, send)
            return
        for name, value in scope.get("headers", []):
            if name == b"content-length" and value.isdigit() and int(value) > limit:
                await _send_413(send)
                return

        received = 0
        exceeded = False
        responded = False

        async def counting_receive():
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise _TooLarge
            return message

        async def guarded_send(message):
            nonlocal responded
            if exceeded:  # swallow the app's (likely 400) answer; ours goes out instead
                if not responded:
                    responded = True
                    await _send_413(send)
                return
            if message["type"] == "http.response.start":
                responded = True
            await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except _TooLarge:
            if not responded:
                await _send_413(send)
