"""PaddleOCR provider. paddleocr is imported lazily (first call), so importing
this module needs no heavy library and the dev venv / tests never load it."""

import asyncio
import threading

from app.ai.ocr.base import OCRError


def _lines_from_result(result) -> list[str]:
    """Flatten PaddleOCR output (2.x: [[ [box, (text, conf)], ... ] per page];
    3.x: dicts carrying ``rec_texts``) into text lines."""
    lines: list[str] = []
    for page in result or []:
        if page is None:
            continue
        if isinstance(page, dict):
            lines.extend(str(t) for t in page.get("rec_texts", []) if t)
            continue
        for item in page:
            try:
                text = item[1][0]
            except (IndexError, TypeError, KeyError):
                continue
            if text:
                lines.append(str(text))
    return lines


class PaddleOCRProvider:
    def __init__(self, lang: str = "en") -> None:
        self._lang = lang
        self._engine = None
        self._lock = threading.Lock()  # one model load / inference at a time

    def _run(self, image_path: str) -> str:
        with self._lock:
            if self._engine is None:
                from paddleocr import PaddleOCR  # noqa: PLC0415 — lazy by design

                self._engine = PaddleOCR(use_angle_cls=True, lang=self._lang, show_log=False)
            try:
                result = self._engine.ocr(image_path, cls=True)
            except Exception as exc:  # noqa: BLE001
                raise OCRError(f"PaddleOCR failed on {image_path}: {exc}") from exc
        return "\n".join(_lines_from_result(result))

    async def extract_text(self, image_path: str) -> str:
        return await asyncio.to_thread(self._run, image_path)
