"""LLMProvider protocol and helpers shared by every backend.

Nothing here imports a heavy library or a concrete provider.
"""

import asyncio
import json
import re
from typing import Protocol, runtime_checkable

JSON_SYSTEM_PROMPT = (
    "You are a data extraction engine. Respond with a single valid JSON object "
    "and nothing else: no prose, no markdown fences."
)


class LLMError(Exception):
    """The provider could not produce a usable response."""


class LLMInvalidJSON(LLMError):
    """The model returned something that is not a JSON object (after one retry)."""


@runtime_checkable
class LLMProvider(Protocol):
    async def generate(self, prompt: str, system: str = "") -> str: ...

    async def generate_json(self, prompt: str, system: str = "", schema: dict | None = None) -> dict: ...

    async def is_healthy(self) -> bool: ...

    def get_model_info(self) -> dict: ...


def parse_json_object(text: str) -> dict:
    """Parse a model reply into a dict; tolerate fences / surrounding prose.

    Raises ValueError if no JSON object can be recovered.
    """
    text = text.strip()
    candidates = [text]
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        candidates.append(fenced.group(1).strip())
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError("response is not a JSON object")


def json_system_prompt(system: str, schema: dict | None) -> str:
    parts = [JSON_SYSTEM_PROMPT]
    if system:
        parts.append(system)
    if schema:
        parts.append("The JSON must follow this schema: " + json.dumps(schema))
    return "\n".join(parts)


class SerializedLLM:
    """Wraps a provider so at most one call is in flight per process (single GPU)."""

    def __init__(self, inner: LLMProvider) -> None:
        self._inner = inner
        self._semaphore = asyncio.Semaphore(1)

    async def generate(self, prompt: str, system: str = "") -> str:
        async with self._semaphore:
            return await self._inner.generate(prompt, system)

    async def generate_json(self, prompt: str, system: str = "", schema: dict | None = None) -> dict:
        async with self._semaphore:
            return await self._inner.generate_json(prompt, system, schema)

    async def is_healthy(self) -> bool:
        async with self._semaphore:
            return await self._inner.is_healthy()

    def get_model_info(self) -> dict:
        return self._inner.get_model_info()
