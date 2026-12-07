"""OCR provider factory. The only place a concrete provider is imported."""

from app.ai.ocr.base import OCRProvider


def get_ocr_provider(settings) -> OCRProvider:
    backend = (settings.ocr_backend or "").strip().lower()
    if backend == "paddle":
        from app.ai.ocr.paddle_provider import PaddleOCRProvider

        return PaddleOCRProvider()
    if backend == "mock":
        from app.ai.ocr.mock_provider import MockOCRProvider

        return MockOCRProvider()
    if backend == "vlm":
        from app.ai.ocr.vlm_provider import VLMOCRProvider

        return VLMOCRProvider(
            settings.ocr_vlm_base_url,
            settings.ocr_vlm_model,
            settings.ocr_vlm_prompt,
            float(settings.ocr_vlm_timeout),
        )
    raise ValueError(f"Unknown OCR_BACKEND {settings.ocr_backend!r}; expected paddle, vlm or mock")
