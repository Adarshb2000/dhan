"""OCR seam: factory, mock provider, lazy heavy imports."""

import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.ai.ocr import get_ocr_provider
from app.ai.ocr.base import OCRProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.ocr.paddle_provider import PaddleOCRProvider, _lines_from_result


def test_factory_selects_backend():
    assert isinstance(get_ocr_provider(SimpleNamespace(ocr_backend="mock")), MockOCRProvider)
    paddle = get_ocr_provider(SimpleNamespace(ocr_backend=" Paddle "))
    assert isinstance(paddle, PaddleOCRProvider) and paddle._engine is None  # nothing loaded yet
    assert isinstance(paddle, OCRProvider)
    with pytest.raises(ValueError):
        get_ocr_provider(SimpleNamespace(ocr_backend="nope"))


def test_default_backend_is_paddle():
    from app.config import Settings

    assert Settings.model_fields["ocr_backend"].default == "paddle"


async def test_mock_is_deterministic_and_recorded():
    mock = MockOCRProvider("default", {"a.jpg": "text A", "boom": RuntimeError("x")})
    assert await mock.extract_text("/x/a.jpg") == "text A"
    assert await mock.extract_text("/x/b.jpg") == "default"
    with pytest.raises(RuntimeError):
        await mock.extract_text("/x/boom.jpg")
    assert mock.calls == ["/x/a.jpg", "/x/b.jpg", "/x/boom.jpg"]


def test_paddle_result_flattening():
    v2 = [[[[[0, 0], [1, 0], [1, 1], [0, 1]], ("Total 10", 0.99)], [[[0, 0]] * 4, ("Tax", 0.9)]], None]
    assert _lines_from_result(v2) == ["Total 10", "Tax"]
    assert _lines_from_result([{"rec_texts": ["a", "", "b"]}]) == ["a", "b"]
    assert _lines_from_result(None) == [] and _lines_from_result([[None]]) == []


def test_importing_worker_loads_no_heavy_library():
    code = (
        "import os; os.environ.setdefault('JWT_SECRET','x');"
        "import app.ai.worker_main, app.main, sys;"
        "bad=[m for m in ('paddleocr','paddle','pdf2image','pillow_heif','llama_cpp','huggingface_hub') if m in sys.modules];"
        "print(bad); sys.exit(1 if bad else 0)"
    )
    proc = subprocess.run([sys.executable, "-W", "ignore", "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
