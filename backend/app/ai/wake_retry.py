"""POST to a local llama-server that may be asleep (--sleep-idle-seconds).

A sleeping server loads its model on the first request: until then it can refuse
connections or answer 503 "loading model". Both are retried with backoff until the
overall deadline, so a cold load does not fail the task.
"""

import asyncio
import time

import httpx

INITIAL_DELAY = 1.0
MAX_DELAY = 10.0

# Raised while the server is not accepting connections yet. Read timeouts and protocol errors
# are not here on purpose: the request was accepted, so retrying could repeat a long generation
# or hide a crash.
_RETRYABLE = (httpx.ConnectError,)

# Compose service name of the bundled local model server (one router, two models). Only it can be asleep.
LOCAL_HOSTS = {"llm"}


def is_local_server(url: str) -> bool:
    return (httpx.URL(url).host or "").lower() in LOCAL_HOSTS


async def post_with_wake_retry(
    url: str,
    *,
    json: dict,
    headers: dict | None = None,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.Response:
    """POST json. For the bundled local servers (host llm), retry connection errors and 503
    until `timeout` seconds in total have passed. Any other URL gets one attempt (fail fast).

    Returns the last response (a 503 included, so the caller's raise_for_status reports it)
    or re-raises the last connection error. Any other status is returned at once.
    """
    retry = is_local_server(url)
    deadline = time.monotonic() + timeout
    delay = INITIAL_DELAY
    while True:
        remaining = max(deadline - time.monotonic(), 0.1)
        kwargs: dict = {"timeout": remaining}
        if transport is not None:
            kwargs["transport"] = transport
        error: Exception | None = None
        resp: httpx.Response | None = None
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.post(url, json=json, headers=headers)
        except _RETRYABLE as exc:
            error = exc
        if resp is not None and (resp.status_code != 503 or not retry):
            return resp
        if error is not None and not retry:
            raise error
        left = deadline - time.monotonic()
        if left <= 0:
            if resp is not None:
                return resp
            assert error is not None
            raise error
        await asyncio.sleep(min(delay, left))
        delay = min(delay * 2, MAX_DELAY)
