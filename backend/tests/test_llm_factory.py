"""LLM provider factory: class selection, unknown backend, lazy heavy imports."""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.ai.llm import get_llm_provider
from app.ai.llm.llamacpp_provider import LlamaCppProvider
from app.ai.llm.mock_provider import MockProvider
from app.ai.llm.openai_compat_provider import OpenAICompatProvider


def cfg(backend):
    return SimpleNamespace(
        llm_backend=backend,
        model_path="/nonexistent/model.gguf",
        n_gpu_layers=0,
        openai_compat_base_url="http://localhost:9/v1",
        openai_compat_api_key="k",
        openai_compat_model="m",
        llm_timeout=180,
    )


def test_factory_selects_provider():
    assert isinstance(get_llm_provider(cfg("mock")), MockProvider)
    assert isinstance(get_llm_provider(cfg("openai_compat")), OpenAICompatProvider)
    llama = get_llm_provider(cfg("llamacpp"))  # constructing must NOT load a model
    assert isinstance(llama, LlamaCppProvider)
    assert llama.get_model_info()["loaded"] is False


def test_unknown_backend_raises():
    with pytest.raises(ValueError, match="Unknown LLM_BACKEND"):
        get_llm_provider(cfg("bogus"))


def test_importing_ai_modules_does_not_import_heavy_libs():
    code = (
        "import sys, app.ai.llm, app.ai.llm.llamacpp_provider, app.ai.llm.openai_compat_provider, "
        "app.ai.worker_main, app.ai.service; "
        "bad = [m for m in ('llama_cpp', 'huggingface_hub') if m in sys.modules]; "
        "sys.exit(1 if bad else 0)"
    )
    env = {"JWT_SECRET": "x", "PATH": "/usr/bin:/bin"}
    assert subprocess.run([sys.executable, "-c", code], env=env, cwd=Path(__file__).resolve().parents[1]).returncode == 0


async def test_mock_provider_is_deterministic_and_injectable():
    mock = MockProvider({"special": {"amount": 1}})
    assert await mock.generate_json("a special thing") == {"amount": 1}
    first = await mock.generate_json("plain")
    assert first == await mock.generate_json("plain")
    assert (await mock.generate_json("it was credited"))["type"] == "credit"
    assert await mock.is_healthy() and mock.get_model_info()["backend"] == "mock"


async def test_openai_compat_json_retry_and_http(monkeypatch):
    import httpx

    replies = iter(["not json", '```json\n{"amount": 5}\n```'])
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    provider = OpenAICompatProvider("http://x/v1/", "secret", "model-1")
    assert await provider.generate_json("p") == {"amount": 5}  # one retry recovered it
    assert len(seen) == 2
    assert seen[0].url.path == "/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer secret"


async def test_openai_compat_invalid_json_twice_raises(monkeypatch):
    import httpx

    from app.ai.llm.base import LLMInvalidJSON

    handler = lambda request: httpx.Response(200, json={"choices": [{"message": {"content": "nope"}}]})  # noqa: E731
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    with pytest.raises(LLMInvalidJSON):
        await OpenAICompatProvider("http://x/v1", "", "m").generate_json("p")


async def test_openai_compat_non_dict_body_is_llm_error(monkeypatch):
    import httpx

    from app.ai.llm.base import LLMError

    handler = lambda request: httpx.Response(200, json=["not", "a", "dict"])  # noqa: E731
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    with pytest.raises(LLMError):
        await OpenAICompatProvider("http://x/v1", "", "m").generate("p")


@pytest.mark.parametrize("code,healthy", [(200, True), (401, False), (403, False), (500, False)])
async def test_openai_compat_health_status_codes(monkeypatch, code, healthy):
    import httpx

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(lambda r: httpx.Response(code)), **kw),
    )
    assert await OpenAICompatProvider("http://x/v1", "", "m").is_healthy() is healthy


async def test_llamacpp_downloads_to_model_path_filename(tmp_path, monkeypatch):
    import sys
    import types

    from app.ai.llm import llamacpp_provider as lp

    calls = {}

    def fake_download(repo_id, filename, local_dir):
        calls["download"] = (repo_id, filename, local_dir)
        target = tmp_path / filename
        target.write_bytes(b"gguf")
        return str(target)

    class FakeLlama:
        def __init__(self, model_path, n_gpu_layers, n_ctx, verbose):
            calls["llama"] = (model_path, n_gpu_layers, n_ctx)

    monkeypatch.setitem(sys.modules, "huggingface_hub", types.SimpleNamespace(hf_hub_download=fake_download))
    monkeypatch.setitem(sys.modules, "llama_cpp", types.SimpleNamespace(Llama=FakeLlama))
    custom = tmp_path / "custom-name.gguf"
    provider = lp.LlamaCppProvider(str(custom), n_gpu_layers=3)
    assert await provider.is_healthy() is True
    assert calls["download"] == (lp.MODEL_REPO, lp.MODEL_FILE, str(tmp_path))
    assert custom.read_bytes() == b"gguf" and not (tmp_path / lp.MODEL_FILE).exists()
    assert calls["llama"] == (str(custom), 3, 4096)
