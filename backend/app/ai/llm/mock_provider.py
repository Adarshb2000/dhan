"""Deterministic provider for tests and local dev. No inference, no I/O."""

import copy
from typing import Any

DEFAULT_RESPONSE = {
    "amount": "250.00",
    "type": "debit",
    "last_four_digits": "1234",
    "merchant": "Mock Merchant",
    "date": "2025-12-05",
    "currency": "INR",
    "balance_after": None,
}


class MockProvider:
    """Returns canned dicts keyed off the prompt content.

    ``responses`` maps a substring to a dict (returned), a str (returned by
    ``generate`` / invalid JSON for ``generate_json``) or an Exception
    (raised). The first key found in the prompt wins; otherwise a default
    parse is returned (type flips to ``credit`` if the prompt mentions it).
    Every call is recorded in ``calls``.
    """

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses = dict(responses or {})
        self.calls: list[dict] = []

    def _lookup(self, prompt: str) -> Any:
        for key, value in self.responses.items():
            if key in prompt:
                return value
        result = dict(DEFAULT_RESPONSE)
        if "credited" in prompt.lower() or "deposited" in prompt.lower():
            result["type"] = "credit"
        return result

    async def generate(self, prompt: str, system: str = "") -> str:
        self.calls.append({"method": "generate", "prompt": prompt, "system": system})
        value = self._lookup(prompt)
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, str) else "mock response"

    async def generate_json(self, prompt: str, system: str = "", schema: dict | None = None) -> dict:
        self.calls.append({"method": "generate_json", "prompt": prompt, "system": system})
        value = self._lookup(prompt)
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value) if isinstance(value, dict) else value

    async def is_healthy(self) -> bool:
        return True

    def get_model_info(self) -> dict:
        return {"backend": "mock", "model": "mock"}
