"""OCR through a vision-language model behind an OpenAI-style endpoint (llama-server).

Sends one /chat/completions request per image. Pillow (already installed through
pdfplumber) is imported lazily, only to downscale large photos before encoding.
"""

import asyncio
import base64
import io
import logging

import httpx

from app.ai.ocr.base import OCRError
from app.ai.receipt_processor import detect_file_type
from app.ai.wake_retry import post_with_wake_retry

logger = logging.getLogger(__name__)

MAX_SIDE = 1600  # longest edge in px; saves vision tokens on CPU
MAX_TOKENS = 2048

_MIME_BY_EXT = {"jpg": "image/jpeg", "png": "image/png"}


def _shrink(data: bytes, mime: str) -> bytes:
    """Blocking. Downscale so the longest side is at most MAX_SIDE; no-op otherwise."""
    from PIL import Image  # noqa: PLC0415 — lazy by design

    with Image.open(io.BytesIO(data)) as image:
        longest = max(image.size)
        if longest <= MAX_SIDE:
            return data
        scale = MAX_SIDE / longest
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        resized = image.resize(size, Image.Resampling.LANCZOS)
        out = io.BytesIO()
        if mime == "image/jpeg":
            resized.convert("RGB").save(out, "JPEG", quality=90)
        else:
            resized.save(out, "PNG")
        return out.getvalue()


def _load_data_url(image_path: str) -> str:
    """Blocking. Read, sniff, downscale and encode the file as a data URL."""
    try:
        with open(image_path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise OCRError(f"Cannot read {image_path}: {exc}") from exc
    detected = detect_file_type(data[:16])  # magic bytes only
    mime = _MIME_BY_EXT.get(detected[0]) if detected else None
    if mime is None:
        raise OCRError(f"Unsupported image type for {image_path}; expected JPEG or PNG")
    try:
        data = _shrink(data, mime)
    except Exception as exc:  # noqa: BLE001 — corrupt image
        raise OCRError(f"Cannot decode image {image_path}: {exc}") from exc
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


class VLMOCRProvider:
    def __init__(
        self,
        base_url: str,
        model: str,
        prompt: str,
        timeout: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._prompt = prompt
        self._timeout = timeout
        self._transport = transport  # tests inject httpx.MockTransport

    async def extract_text(self, image_path: str) -> str:
        data_url = await asyncio.to_thread(_load_data_url, image_path)
        payload = {
            "model": self._model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": data_url}},
                        {"type": "text", "text": self._prompt},
                    ],
                }
            ],
            "temperature": 0,
            "max_tokens": MAX_TOKENS,
        }
        try:
            # The llm router may be loading or swapping to the ocr model (LLM_IDLE_SECONDS): wait for it.
            resp = await post_with_wake_retry(
                f"{self._base_url}/chat/completions",
                json=payload,
                timeout=self._timeout,
                transport=self._transport,
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise OCRError(f"VLM OCR request failed: {exc.__class__.__name__}: {exc}") from exc
        if not isinstance(content, str):
            raise OCRError("VLM OCR response has no text content")
        return content.strip()
