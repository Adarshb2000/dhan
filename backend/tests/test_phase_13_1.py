"""Phase 13.1: wake-up retry for a sleeping local model server, GPU answer in setup.sh, compose files."""

import shutil
import subprocess

import httpx
import pytest

from app.ai import wake_retry
from app.ai.llm.base import LLMError
from app.ai.llm.openai_compat_provider import OpenAICompatProvider
from app.ai.ocr.base import OCRError
from app.ai.ocr.vlm_provider import VLMOCRProvider
from tests.test_phase_8_1 import png_bytes
from tests.test_phase_11_1 import ROOT, _env, _run_setup, _setup_dir

CHAT_OK = {"choices": [{"message": {"content": "hello"}}]}


@pytest.fixture
def fast_backoff(monkeypatch):
    monkeypatch.setattr(wake_retry, "INITIAL_DELAY", 0.01)
    monkeypatch.setattr(wake_retry, "MAX_DELAY", 0.02)


async def test_llm_retries_503_then_succeeds(monkeypatch, fast_backoff):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(503, json={"error": {"message": "Loading model"}})
        return httpx.Response(200, json=CHAT_OK)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert await OpenAICompatProvider("http://llm:8080/v1", "", "m").generate("p") == "hello"
    assert len(calls) == 3


async def test_llm_retries_connection_error_then_succeeds(monkeypatch, fast_backoff):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json=CHAT_OK)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert await OpenAICompatProvider("http://llm:8080/v1", "", "m").generate("p") == "hello"
    assert len(calls) == 2


async def test_llm_persistent_503_gives_up_after_timeout(monkeypatch, fast_backoff):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    with pytest.raises(LLMError):
        await OpenAICompatProvider("http://llm:8080/v1", "", "m", timeout=0.2).generate("p")
    assert len(calls) > 1


async def test_llm_other_errors_are_not_retried(monkeypatch, fast_backoff):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    with pytest.raises(LLMError):
        await OpenAICompatProvider("http://llm:8080/v1", "", "m").generate("p")
    assert len(calls) == 1


async def test_vlm_retries_503_then_succeeds(tmp_path, fast_backoff):
    path = tmp_path / "r.png"
    path.write_bytes(png_bytes())
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(503, text="Loading model")
        return httpx.Response(200, json=CHAT_OK)

    provider = VLMOCRProvider("http://llm:8080/v1", "ocr", "p", 5, transport=httpx.MockTransport(handler))
    assert await provider.extract_text(str(path)) == "hello"
    assert len(calls) == 3


async def test_vlm_persistent_503_is_ocr_error(tmp_path, fast_backoff):
    path = tmp_path / "r.png"
    path.write_bytes(png_bytes())
    provider = VLMOCRProvider(
        "http://llm:8080/v1", "ocr", "p", 0.2, transport=httpx.MockTransport(lambda r: httpx.Response(503))
    )
    with pytest.raises(OCRError):
        await provider.extract_text(str(path))


async def test_remote_llm_is_not_retried(monkeypatch, fast_backoff):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json=CHAT_OK)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    with pytest.raises(LLMError):
        await OpenAICompatProvider("https://openrouter.ai/api/v1", "", "m").generate("p")
    assert len(calls) == 1

    calls.clear()

    def refuse(request):
        calls.append(1)
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(refuse), **kw))
    with pytest.raises(LLMError):
        await OpenAICompatProvider("http://10.0.0.5:8080/v1", "", "m").generate("p")
    assert len(calls) == 1


async def test_remote_vlm_is_not_retried(tmp_path, fast_backoff):
    path = tmp_path / "r.png"
    path.write_bytes(png_bytes())
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    provider = VLMOCRProvider("https://ocr.example.com/v1", "m", "p", 5, transport=httpx.MockTransport(handler))
    with pytest.raises(OCRError):
        await provider.extract_text(str(path))
    assert len(calls) == 1


async def test_protocol_error_is_not_retried(monkeypatch, fast_backoff):
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.RemoteProtocolError("server disconnected")

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    with pytest.raises(LLMError):
        await OpenAICompatProvider("http://llm:8080/v1", "", "m").generate("p")
    assert len(calls) == 1


def test_llm_timeout_default_covers_cold_load():
    from app.config import Settings

    assert Settings.model_fields["llm_timeout"].default >= 180
    assert Settings.model_fields["ocr_vlm_timeout"].default >= 180


# --- setup.sh GPU answer ---------------------------------------------------------------

LOCAL = dict(PAISA_URL="https://p.example.com", PAISA_CLOUDFLARE="no", PAISA_PROXY_MODE="none", PAISA_LLM="local")


def test_setup_local_nvidia_writes_compose_file(tmp_path):
    d = _setup_dir(tmp_path)
    proc = _run_setup(d, PAISA_LLM_GPU="nvidia", **LOCAL)
    assert proc.returncode == 0, proc.stderr
    env = _env(d)
    assert env["LLM_GPU"] == "nvidia"
    assert env["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.gpu.yml"
    assert env["COMPOSE_PROFILES"] == "llm"
    assert "llm-gpu.md" in proc.stdout


def test_setup_local_default_is_no_gpu(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, **LOCAL).returncode == 0
    env = _env(d)
    assert env["LLM_GPU"] == "none"
    assert "COMPOSE_FILE" not in env


def test_setup_remote_llm_clears_gpu(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, PAISA_LLM_GPU="nvidia", **LOCAL).returncode == 0
    remote = dict(LOCAL, PAISA_LLM="remote", PAISA_LLM_URL="https://llm.example.com/v1", PAISA_LLM_MODEL="m")
    proc = _run_setup(d, PAISA_ACTION="change", PAISA_LLM_GPU="nvidia", **remote)
    assert proc.returncode == 0, proc.stderr
    env = _env(d)
    assert env["LLM_GPU"] == "none"
    assert "COMPOSE_FILE" not in env


def test_setup_rerun_keeps_and_shows_gpu(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, PAISA_LLM_GPU="nvidia", **LOCAL).returncode == 0
    proc = _run_setup(d, PAISA_ACTION="keep")
    assert proc.returncode == 0, proc.stderr
    assert "NVIDIA GPU: yes" in proc.stdout
    assert _env(d)["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.gpu.yml"
    # Changing without a new answer keeps the stored one as the default.
    proc = _run_setup(d, PAISA_ACTION="change", **LOCAL)
    assert proc.returncode == 0, proc.stderr
    assert _env(d)["LLM_GPU"] == "nvidia"
    # Answering no switches back.
    assert _run_setup(d, PAISA_ACTION="change", PAISA_LLM_GPU="none", **LOCAL).returncode == 0
    env = _env(d)
    assert env["LLM_GPU"] == "none"
    assert "COMPOSE_FILE" not in env


def test_setup_rerun_rewrites_old_two_server_layout(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, **LOCAL).returncode == 0
    text = (d / ".env").read_text()
    for new, old in (
        ("OCR_VLM_BASE_URL=http://llm:8080/v1", "OCR_VLM_BASE_URL=http://ocr:8080/v1"),
        ("OCR_VLM_MODEL=ocr", "OCR_VLM_MODEL=glm-ocr"),
        ("OPENAI_COMPAT_MODEL=text", "OPENAI_COMPAT_MODEL=qwen3.5-2b"),
    ):
        assert new in text
        text = text.replace(new, old)
    (d / ".env").write_text(text)
    proc = _run_setup(d, PAISA_ACTION="change", **LOCAL)
    assert proc.returncode == 0, proc.stderr
    env = _env(d)
    assert env["OCR_VLM_BASE_URL"] == "http://llm:8080/v1"
    assert env["OCR_VLM_MODEL"] == "ocr"
    assert env["OPENAI_COMPAT_MODEL"] == "text"


def test_setup_keep_migrates_old_local_values(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, **LOCAL).returncode == 0
    text = (d / ".env").read_text()
    text = text.replace("OCR_VLM_TIMEOUT=300", "OCR_VLM_TIMEOUT=900").replace(
        "OCR_VLM_PROMPT=Text Recognition:", "OCR_VLM_PROMPT=Read it:"
    )
    text = text.replace("OCR_VLM_BASE_URL=http://llm:8080/v1", "OCR_VLM_BASE_URL=http://ocr:8080/v1")
    text = text.replace("OCR_VLM_MODEL=ocr", "OCR_VLM_MODEL=glm-ocr").replace("OPENAI_COMPAT_MODEL=text", "OPENAI_COMPAT_MODEL=qwen3.5-2b")
    (d / ".env").write_text(text)
    proc = _run_setup(d, PAISA_ACTION="keep")
    assert proc.returncode == 0, proc.stderr
    env = _env(d)
    assert env["OCR_VLM_BASE_URL"] == "http://llm:8080/v1"
    assert env["OCR_VLM_MODEL"] == "ocr" and env["OPENAI_COMPAT_MODEL"] == "text"
    assert env["OCR_VLM_TIMEOUT"] == "900" and env["OCR_VLM_PROMPT"].strip("'") == "Read it:"


def test_setup_keep_leaves_remote_alone(tmp_path):
    d = _setup_dir(tmp_path)
    remote = dict(LOCAL, PAISA_LLM="remote", PAISA_LLM_URL="https://llm.example.com/v1", PAISA_LLM_MODEL="m")
    assert _run_setup(d, **remote).returncode == 0
    assert _run_setup(d, PAISA_ACTION="keep").returncode == 0
    env = _env(d)
    assert env["OPENAI_COMPAT_BASE_URL"].strip("'") == "https://llm.example.com/v1" and env["OPENAI_COMPAT_MODEL"].strip("'") == "m"


def test_setup_remote_switch_does_not_offer_old_local_model_name(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, **LOCAL).returncode == 0
    text = (d / ".env").read_text().replace("OPENAI_COMPAT_MODEL=text", "OPENAI_COMPAT_MODEL=qwen3.5-2b")
    (d / ".env").write_text(text)
    remote = dict(LOCAL, PAISA_LLM="remote", PAISA_LLM_URL="https://x.example/v1")
    proc = _run_setup(d, PAISA_ACTION="change", **remote)
    # The old name is not the default, so with no answer a model name is required.
    assert proc.returncode != 0 and "model name is required" in proc.stdout + proc.stderr


def test_setup_removes_orphans_on_up():
    assert "up -d --wait --remove-orphans" in (ROOT / "setup.sh").read_text()


def test_setup_rejects_bad_gpu_answer(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, PAISA_LLM_GPU="maybe", **LOCAL).returncode != 0


# --- compose files ---------------------------------------------------------------------


def test_gpu_override_text():
    gpu = (ROOT / "docker-compose.gpu.yml").read_text()
    assert "server-cuda@sha256:" in gpu
    assert "driver: nvidia" in gpu and "count: all" in gpu and "capabilities: [gpu]" in gpu
    # Forcing every layer onto the GPU disables llama.cpp --fit and crashed a 4 GB card.
    assert "LLAMA_ARG_N_GPU_LAYERS:" not in gpu
    assert "llm:" in gpu and "ocr:" not in gpu


def test_compose_one_router_service_for_both_models():
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "\n  ocr:" not in compose and "paisa-ocr" not in compose
    assert compose.count("container_name: paisa-llm") == 1
    assert "--models-preset" in compose and "--models-max 1" in compose
    assert compose.count("--sleep-idle-seconds") == 1
    assert "[text]" in compose or "'[text]'" in compose
    assert "'[ocr]'" in compose and "no-mmproj = true" in compose
    assert "enable_thinking" in compose and "ctx-size = 8192" in compose
    assert "${LLM_HF_MODEL:-" in compose and "${OCR_HF_MODEL:-" in compose
    assert compose.count("LLM_IDLE_SECONDS: ${LLM_IDLE_SECONDS:-300}") == 1
    assert compose.count("OCR_VLM_BASE_URL: ${OCR_VLM_BASE_URL:-http://llm:8080/v1}") == 2
    assert compose.count("OCR_VLM_MODEL: ${OCR_VLM_MODEL:-ocr}") == 2
    assert "http://ocr:" not in compose


def test_compose_llm_healthy_only_after_prefetch():
    compose = (ROOT / "docker-compose.yml").read_text()
    # Both models are loaded once at start; the marker file gates the healthcheck.
    assert "/models/load" in compose and "touch /tmp/models-ready" in compose
    assert "prefetch &" in compose
    assert '"test -f /tmp/models-ready && curl -fsS http://localhost:8080/health"' in compose
    llm = compose[compose.index("  llm:\n") : compose.index("  frontend:", compose.index("  llm:\n"))]
    assert "start_period: 600s" in llm
    # Prefetch never gives up (it backs off to 120s) and prints no token.
    assert "-lt 30" not in llm and "giving up" not in llm and "HF_TOKEN" not in llm.split("environment:")[0]


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
@pytest.mark.parametrize("files", [["docker-compose.yml"], ["docker-compose.yml", "docker-compose.gpu.yml"]])
def test_compose_config_valid(tmp_path, files):
    env = tmp_path / "t.env"
    env.write_text("DATABASE_URL=x\nJWT_SECRET=x\nPAISA_VERSION=v0.0.0\n")
    cmd = ["docker", "compose", "--env-file", str(env)]
    for f in files:
        cmd += ["-f", str(ROOT / f)]
    proc = subprocess.run(cmd + ["--profile", "llm", "config", "-q"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def _compose_dir(tmp_path):
    d = _setup_dir(tmp_path)
    for name in ("docker-compose.yml", "docker-compose.gpu.yml", "Caddyfile"):
        shutil.copy(ROOT / name, d / name)
    (d / "VERSION").write_text("v0.0.0\n")  # the deploy bundle's VERSION file: setup.sh copies it to PAISA_VERSION
    return d


def test_setup_repairs_empty_compose_file(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, **LOCAL).returncode == 0
    (d / ".env").write_text((d / ".env").read_text() + "COMPOSE_FILE=\n")
    assert _run_setup(d, PAISA_ACTION="keep").returncode == 0
    assert "COMPOSE_FILE" not in _env(d)


def test_env_example_has_no_active_compose_file():
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert not [ln for ln in lines if ln.startswith("COMPOSE_FILE")]


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
@pytest.mark.parametrize("gpu", ["none", "nvidia"])
def test_compose_config_from_setup_env_without_f_flags(tmp_path, gpu):
    import os

    d = _compose_dir(tmp_path)
    assert _run_setup(d, PAISA_LLM_GPU=gpu, **LOCAL).returncode == 0
    env = {k: v for k, v in os.environ.items() if k not in ("HUGGING_FACE_TOKEN", "COMPOSE_FILE")}
    proc = subprocess.run(
        ["docker", "compose", "--env-file", ".env", "--profile", "llm", "config", "--images"],
        cwd=d,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    # --images prints image names only, never environment values.
    assert ("server-cuda@sha256" in proc.stdout) == (gpu == "nvidia")
