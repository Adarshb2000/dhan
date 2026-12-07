"""Request-size guard for POST /ai/email (pure ASGI middleware).

Rejects on a declared oversized Content-Length before the app runs, and counts
actual body bytes as they stream in, so chunked requests (no Content-Length)
are capped too. FastAPI turns exceptions raised while reading the body into a
400, so on overflow we flag it and replace whatever response the app produces
with a 413.
"""

import json

EMAIL_PATH = "/ai/email"
FOUR_MIB = 4 * 1024 * 1024


def email_body_limit() -> int:
    from app.config import settings

    return int(settings.max_attachment_bytes * 1.5) + FOUR_MIB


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
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != EMAIL_PATH:
            await self.app(scope, receive, send)
            return
        limit = email_body_limit()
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
