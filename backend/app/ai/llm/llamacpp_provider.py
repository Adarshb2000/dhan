"""In-process llama.cpp provider (V1 primary).

``llama_cpp`` and ``huggingface_hub`` are imported lazily inside methods, so
the backend container, the dev venv and the test suite never need them. The
model is loaded on first use (or by ``is_healthy()``, which the worker calls at
startup) and then stays in memory for the process lifetime.
"""

import asyncio
import logging
import threading
from pathlib import Path

from app.ai.llm.base import LLMInvalidJSON, json_system_prompt, parse_json_object

logger = logging.getLogger(__name__)

MODEL_REPO = "Qwen/Qwen2.5-3B-Instruct-GGUF"
MODEL_FILE = "qwen2.5-3b-instruct-q4_k_m.gguf"
N_CTX = 4096


class LlamaCppProvider:
    def __init__(self, model_path: str, n_gpu_layers: int = 0) -> None:
        self._model_path = Path(model_path)
        self._n_gpu_layers = n_gpu_layers
        self._llm = None
        self._load_lock = threading.Lock()

    # -- loading (blocking; always run via asyncio.to_thread) ----------------
    def _load(self):
        with self._load_lock:
            if self._llm is not None:
                return self._llm
            if not self._model_path.exists():
                from huggingface_hub import hf_hub_download

                logger.info("Downloading %s/%s to %s", MODEL_REPO, MODEL_FILE, self._model_path.parent)
                self._model_path.parent.mkdir(parents=True, exist_ok=True)
                downloaded = Path(
                    hf_hub_download(
                        repo_id=MODEL_REPO, filename=MODEL_FILE, local_dir=str(self._model_path.parent)
                    )
                )
                if downloaded != self._model_path:  # MODEL_PATH may use a different filename
                    downloaded.replace(self._model_path)
            from llama_cpp import Llama

            self._llm = Llama(
                model_path=str(self._model_path),
                n_gpu_layers=self._n_gpu_layers,
                n_ctx=N_CTX,
                verbose=False,
            )
            return self._llm

    def _complete(self, messages: list[dict], json_mode: bool) -> str:
        llm = self._load()
        kwargs = {"messages": messages, "temperature": 0.0, "max_tokens": 512}
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        result = llm.create_chat_completion(**kwargs)
        return result["choices"][0]["message"]["content"] or ""

    # -- LLMProvider ----------------------------------------------------------
    async def generate(self, prompt: str, system: str = "") -> str:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return await asyncio.to_thread(self._complete, messages, False)

    async def generate_json(self, prompt: str, system: str = "", schema: dict | None = None) -> dict:
        messages = [
            {"role": "system", "content": json_system_prompt(system, schema)},
            {"role": "user", "content": prompt},
        ]
        last_error: Exception | None = None
        for _attempt in range(2):  # one retry on invalid JSON
            text = await asyncio.to_thread(self._complete, messages, True)
            try:
                return parse_json_object(text)
            except ValueError as exc:
                last_error = exc
        raise LLMInvalidJSON(f"model returned invalid JSON twice: {last_error}")

    async def is_healthy(self) -> bool:
        try:
            await asyncio.to_thread(self._load)
        except Exception:  # noqa: BLE001 — any load failure means unhealthy
            logger.exception("llama.cpp model failed to load")
            return False
        return True

    def get_model_info(self) -> dict:
        return {
            "backend": "llamacpp",
            "model": MODEL_FILE,
            "model_path": str(self._model_path),
            "n_gpu_layers": self._n_gpu_layers,
            "n_ctx": N_CTX,
            "loaded": self._llm is not None,
        }
