"""Provider for any OpenAI-compatible /chat/completions endpoint."""

import logging

import httpx

from app.ai.llm.base import LLMError, LLMInvalidJSON, json_system_prompt, parse_json_object
from app.ai.wake_retry import post_with_wake_retry

logger = logging.getLogger(__name__)


class OpenAICompatProvider:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 180.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._timeout = timeout

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def _chat(self, messages: list[dict], json_mode: bool) -> str:
        payload: dict = {"model": self._model, "messages": messages, "temperature": 0.0}
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        try:
            # A local server may be asleep (LLM_IDLE_SECONDS): wait for its model to load.
            resp = await post_with_wake_retry(
                f"{self._base_url}/chat/completions",
                json=payload,
                headers=self._headers(),
                timeout=self._timeout,
            )
            resp.raise_for_status()
            body = resp.json()
            if not isinstance(body, dict):
                raise LLMError("openai_compat response body is not a JSON object")
            return body["choices"][0]["message"]["content"] or ""
        except LLMError:
            raise
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMError(f"openai_compat request failed: {exc.__class__.__name__}: {exc}") from exc

    async def generate(self, prompt: str, system: str = "") -> str:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return await self._chat(messages, False)

    async def generate_json(self, prompt: str, system: str = "", schema: dict | None = None) -> dict:
        messages = [
            {"role": "system", "content": json_system_prompt(system, schema)},
            {"role": "user", "content": prompt},
        ]
        last_error: Exception | None = None
        for _attempt in range(2):  # one retry on invalid JSON
            text = await self._chat(messages, True)
            try:
                return parse_json_object(text)
            except ValueError as exc:
                last_error = exc
        raise LLMInvalidJSON(f"model returned invalid JSON twice: {last_error}")

    async def is_healthy(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(f"{self._base_url}/models", headers=self._headers())
            return resp.status_code < 500 and resp.status_code not in (401, 403)
        except httpx.HTTPError:
            return False

    def get_model_info(self) -> dict:
        return {"backend": "openai_compat", "model": self._model, "base_url": self._base_url}
