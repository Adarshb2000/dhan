"""Phase 11.1: proxy-aware client IP, nginx trusted-proxy generation, setup.sh answers."""

import os
import pathlib
import shutil
import subprocess

import pytest
from httpx import ASGITransport, AsyncClient

from app.auth import ratelimit
from app.config import settings
from app.database import get_db
from app.main import app
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.test_phase_11 import USER_PW, _client_seen_by, make_user

ROOT = pathlib.Path(__file__).parent.parent.parent
GATEWAY = "172.28.0.1"


# --- limiter: gateway fallback and forwarded IP ------------------------------------------


@pytest.fixture(autouse=True)
def _reset_gateway_warning():
    ratelimit._warned_gateway = False
    yield
    ratelimit._warned_gateway = False


def test_should_limit_skips_only_gateway_without_proxy(monkeypatch, caplog):
    monkeypatch.setattr(settings, "proxy_mode", "none")
    monkeypatch.setattr(settings, "docker_gateway_ip", GATEWAY)
    with caplog.at_level("WARNING"):
        assert ratelimit.should_limit(GATEWAY) is False
        assert ratelimit.should_limit(GATEWAY) is False
    assert len([r for r in caplog.records if "rate limit skipped" in r.message]) == 1  # warned once
    assert ratelimit.should_limit("203.0.113.9") is True
    # The bundled Caddy publishes 80/443 through docker-proxy, so it hides visitors the same way.
    monkeypatch.setattr(settings, "proxy_mode", "caddy")
    assert ratelimit.should_limit(GATEWAY) is False
    assert ratelimit.should_limit("203.0.113.9") is True
    # With a host or Docker proxy the gateway is a real address and stays limited.
    for mode in ("host", "docker", "custom", "legacy"):
        monkeypatch.setattr(settings, "proxy_mode", mode)
        assert ratelimit.should_limit(GATEWAY) is True


async def _client_from(test_engine, peer):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)

    async def override_get_db():
        async with maker() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    return AsyncClient(transport=ASGITransport(app=app, client=(peer, 4321)), base_url="http://test")


async def _fail_logins(http, n):
    last = None
    for _ in range(n):
        last = await http.post("/auth/login", json={"username": "gwuser", "password": "bad-password"})
    return last


async def test_gateway_is_not_rate_limited_in_none_mode(test_engine, session, monkeypatch):
    monkeypatch.setattr(settings, "proxy_mode", "none")
    await make_user(session, "gwuser")
    http = await _client_from(test_engine, GATEWAY)
    async with http:
        last = await _fail_logins(http, ratelimit.MAX_FAILURES + 3)
        assert last.status_code == 401
        # The right password still works: nobody was locked out.
        ok = await http.post("/auth/login", json={"username": "gwuser", "password": USER_PW})
        assert ok.status_code == 200
    app.dependency_overrides.clear()
    assert not ratelimit._failures


async def test_gateway_is_rate_limited_with_a_proxy(test_engine, session, monkeypatch):
    monkeypatch.setattr(settings, "proxy_mode", "host")
    await make_user(session, "gwuser")
    http = await _client_from(test_engine, GATEWAY)
    async with http:
        await _fail_logins(http, ratelimit.MAX_FAILURES)
        blocked = await http.post("/auth/login", json={"username": "gwuser", "password": USER_PW})
        assert blocked.status_code == 429
    app.dependency_overrides.clear()


async def test_limiter_keys_on_forwarded_ip_from_trusted_proxy(test_engine, session, monkeypatch):
    # uvicorn's proxy-headers middleware (as the compose command configures it) rewrites the
    # peer to the forwarded client IP when the peer is trusted. Two clients behind the same
    # proxy therefore have separate buckets.
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    monkeypatch.setattr(settings, "proxy_mode", "caddy")
    await make_user(session, "gwuser")
    wrapped = ProxyHeadersMiddleware(app, trusted_hosts="172.28.0.0/16")
    maker = async_sessionmaker(test_engine, expire_on_commit=False)

    async def override_get_db():
        async with maker() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=wrapped, client=("172.28.0.5", 1))
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        for _ in range(ratelimit.MAX_FAILURES):
            await http.post(
                "/auth/login",
                json={"username": "gwuser", "password": "bad-password"},
                headers={"X-Forwarded-For": "203.0.113.7"},
            )
        blocked = await http.post(
            "/auth/login", json={"username": "gwuser", "password": USER_PW}, headers={"X-Forwarded-For": "203.0.113.7"}
        )
        other = await http.post(
            "/auth/login", json={"username": "gwuser", "password": USER_PW}, headers={"X-Forwarded-For": "203.0.113.8"}
        )
    app.dependency_overrides.clear()
    assert blocked.status_code == 429
    assert other.status_code == 200
    assert ("203.0.113.7", "gwuser") in ratelimit._failures


# --- nginx trusted proxy generator -------------------------------------------------------


def _run_real_ip(tmp_path, **env):
    out = tmp_path / "real-ip.conf"
    full = {"PATH": os.environ["PATH"], "REAL_IP_CONF": str(out), **env}
    proc = subprocess.run(["sh", str(ROOT / "nginx-real-ip.sh")], env=full, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    lines = [ln for ln in out.read_text().splitlines() if ln.startswith("set_real_ip_from")]
    return lines, proc.stderr


def test_real_ip_script_writes_valid_entries(tmp_path):
    lines, err = _run_real_ip(
        tmp_path,
        TRUSTED_PROXIES="172.28.255.250, 10.1.2.3/24",
        TRUSTED_PROXIES_CF="173.245.48.0/20,2400:cb00::/32",
    )
    assert lines == [
        "set_real_ip_from 172.28.255.250;",
        "set_real_ip_from 10.1.2.3/24;",
        "set_real_ip_from 173.245.48.0/20;",
        "set_real_ip_from 2400:cb00::/32;",
    ]
    assert err == ""


def test_real_ip_script_skips_invalid_entries(tmp_path):
    bad = [
        "999.1.1.1", "1.2.3.4/33", "abc", "1.2.3", "::g/10", "2001::1/129", "1.2.3.4;evil", "a::b::c",
        "1.2.3.4/", ":", ":::", "1:2", "1:2:3:4:5:6:7:8:9", "12345::1", "01.2.3.4", "*", "::ffff:1.2.3.4",
    ]
    lines, err = _run_real_ip(tmp_path, TRUSTED_PROXIES=",".join(bad + ["192.168.0.1"]), TRUSTED_PROXIES_CF="")
    assert lines == ["set_real_ip_from 192.168.0.1;"]
    assert err.count("ignoring invalid") == len(bad)


def test_real_ip_script_accepts_wellformed_ipv6(tmp_path):
    good = ["::", "::1", "2400:cb00::/32", "1:2:3:4:5:6:7:8", "1:2:3:4:5:6:7::", "fe80::1/128"]
    lines, err = _run_real_ip(tmp_path, TRUSTED_PROXIES=",".join(good), TRUSTED_PROXIES_CF="")
    assert lines == [f"set_real_ip_from {g};" for g in good]
    assert err == ""


def test_real_ip_script_empty_list_trusts_nothing(tmp_path):
    lines, err = _run_real_ip(tmp_path)
    assert lines == []
    assert err == ""
    lines, _ = _run_real_ip(tmp_path, TRUSTED_PROXIES="", TRUSTED_PROXIES_CF="")
    assert lines == []


def test_nginx_conf_keeps_recursive_forwarded_for():
    nginx = (ROOT / "nginx.conf").read_text()
    assert "real_ip_header X-Forwarded-For;" in nginx
    assert "real_ip_recursive on;" in nginx


# --- setup.sh --------------------------------------------------------------------------


def _setup_dir(tmp_path):
    for name in ("setup.sh", "nginx-real-ip.sh", ".env.example"):
        shutil.copy(ROOT / name, tmp_path / name)
    return tmp_path


def _run_setup(d, **env):
    base = {
        "PATH": os.environ["PATH"],
        "HOME": str(d),
        "PAISA_NONINTERACTIVE": "1",
        "PAISA_SKIP_UP": "1",
    }
    proc = subprocess.run(
        ["sh", "setup.sh"], cwd=d, env={**base, **env}, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    return proc


def _env(d):
    out = {}
    for line in (d / ".env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k] = v
    return out


def test_setup_none_no_cloudflare_remote_llm(tmp_path):
    d = _setup_dir(tmp_path)
    proc = _run_setup(
        d,
        PAISA_URL="https://paisa.example.com/",
        PAISA_CLOUDFLARE="no",
        PAISA_PROXY_MODE="none",
        PAISA_LLM="remote",
        PAISA_LLM_URL="https://llm.example.com/v1",
        PAISA_LLM_KEY="sk-test-secret-value",
        PAISA_LLM_MODEL="my-model",
        PAISA_ADMIN_PASSWORD="correct-horse-1",
    )
    assert proc.returncode == 0, proc.stderr
    assert "sk-test-secret-value" not in proc.stdout + proc.stderr
    assert "correct-horse-1" not in proc.stdout + proc.stderr
    env = _env(d)
    assert env["CORS_ORIGINS"] == "'https://paisa.example.com'"
    assert env["PAISA_DOMAIN"] == "'paisa.example.com'"
    assert env["BEHIND_CLOUDFLARE"] == "false"
    assert env["PROXY_MODE"] == "none"
    assert env["TRUSTED_PROXIES"] == ""
    assert env["TRUSTED_PROXIES_CF"] == ""
    assert env["COMPOSE_PROFILES"] == ""
    assert env["PAISA_BIND"] == "0.0.0.0"
    assert env["LLM_BACKEND"] == "openai_compat"
    assert env["OPENAI_COMPAT_BASE_URL"] == "'https://llm.example.com/v1'"
    assert env["OPENAI_COMPAT_API_KEY"] == "'sk-test-secret-value'"
    assert env["OPENAI_COMPAT_MODEL"] == "'my-model'"
    assert env["OCR_BACKEND"] == "paddle"
    assert env["ADMIN_PASSWORD"] == "'correct-horse-1'"
    assert (d / ".env").stat().st_mode & 0o777 == 0o600


def test_setup_caddy_cloudflare_local_llm(tmp_path):
    d = _setup_dir(tmp_path)
    cf = tmp_path / "cf.txt"
    cf.write_text("173.245.48.0/20\n103.21.244.0/22\n2400:cb00::/32\n")
    proc = _run_setup(
        d,
        PAISA_URL="https://paisa.example.com",
        PAISA_CLOUDFLARE="yes",
        PAISA_PROXY_MODE="caddy",
        PAISA_LLM="local",
        PAISA_CF_IPS_FILE=str(cf),
    )
    assert proc.returncode == 0, proc.stderr
    env = _env(d)
    assert env["PROXY_MODE"] == "caddy"
    assert env["TRUSTED_PROXIES"] == "172.28.255.250"
    assert env["BEHIND_CLOUDFLARE"] == "true"
    assert env["TRUSTED_PROXIES_CF"] == "173.245.48.0/20,103.21.244.0/22,2400:cb00::/32"
    assert env["CADDY_TRUSTED_PROXIES"] == "'173.245.48.0/20 103.21.244.0/22 2400:cb00::/32'"
    assert env["COMPOSE_PROFILES"] == "caddy,llm"
    assert env["PAISA_BIND"] == "127.0.0.1"
    assert env["LLM_BACKEND"] == "openai_compat"
    assert env["OPENAI_COMPAT_BASE_URL"] == "http://llm:8080/v1"
    assert env["OPENAI_COMPAT_MODEL"] == "qwen3.5-2b"
    assert env["OCR_BACKEND"] == "vlm"
    assert env["OCR_VLM_BASE_URL"] == "http://ocr:8080/v1"


def test_setup_host_and_custom_modes(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, PAISA_URL="http://localhost:3000", PAISA_PROXY_MODE="host", PAISA_LLM="remote",
                      PAISA_LLM_MODEL="m").returncode == 0
    env = _env(d)
    assert env["TRUSTED_PROXIES"] == "172.28.0.1" and env["PAISA_BIND"] == "127.0.0.1"
    assert env["PAISA_DOMAIN"] == "'localhost'"
    d2 = tmp_path / "two"
    d2.mkdir()
    _setup_dir(d2)
    proc = _run_setup(d2, PAISA_URL="http://localhost:3000", PAISA_PROXY_MODE="custom", PAISA_LLM="local",
                      PAISA_TRUSTED_PROXIES="10.0.0.0/8, 192.168.1.5")
    assert proc.returncode == 0, proc.stderr
    assert _env(d2)["TRUSTED_PROXIES"] == "10.0.0.0/8,192.168.1.5"
    # Invalid entries are refused, not written.
    d3 = tmp_path / "three"
    d3.mkdir()
    _setup_dir(d3)
    proc = _run_setup(d3, PAISA_URL="http://localhost:3000", PAISA_PROXY_MODE="custom", PAISA_LLM="local",
                      PAISA_TRUSTED_PROXIES="10.0.0.0/8, nope")
    assert proc.returncode != 0


def test_setup_cloudflare_falls_back_to_builtin_ranges(tmp_path):
    d = _setup_dir(tmp_path)
    empty = tmp_path / "empty.txt"
    empty.write_text("")
    proc = _run_setup(d, PAISA_URL="https://p.example.com", PAISA_CLOUDFLARE="yes", PAISA_PROXY_MODE="none",
                      PAISA_LLM="local", PAISA_CF_IPS_FILE=str(empty))
    assert proc.returncode == 0, proc.stderr
    assert "built into setup.sh" in proc.stderr
    assert "173.245.48.0/20" in _env(d)["TRUSTED_PROXIES_CF"].split(",")


def test_setup_requires_llm_answer_without_terminal(tmp_path):
    d = _setup_dir(tmp_path)
    proc = _run_setup(d, PAISA_URL="http://localhost:3000", PAISA_PROXY_MODE="none")
    assert proc.returncode != 0
    assert "PAISA_LLM" in proc.stderr


def test_setup_rerun_keeps_database_password_and_secrets(tmp_path):
    d = _setup_dir(tmp_path)
    answers = dict(PAISA_URL="https://p.example.com", PAISA_PROXY_MODE="none", PAISA_LLM="local")
    assert _run_setup(d, **answers).returncode == 0
    first = _env(d)
    # Re-run with the default action (keep): nothing changes.
    assert _run_setup(d).returncode == 0
    assert _env(d) == first
    # Re-run changing answers: the answers change, the database credentials do not.
    proc = _run_setup(d, PAISA_ACTION="change", PAISA_URL="https://other.example.com", PAISA_PROXY_MODE="caddy",
                      PAISA_LLM="local")
    assert proc.returncode == 0, proc.stderr
    second = _env(d)
    assert second["CORS_ORIGINS"] == "'https://other.example.com'"
    assert second["PROXY_MODE"] == "caddy"
    for key in ("POSTGRES_PASSWORD", "DATABASE_URL", "JWT_SECRET", "SECRETS_KEY"):
        assert second[key] == first[key]


def test_setup_rejects_quote_in_values(tmp_path):
    d = _setup_dir(tmp_path)
    proc = _run_setup(d, PAISA_URL="https://p.example.com", PAISA_PROXY_MODE="none", PAISA_LLM="remote",
                      PAISA_LLM_MODEL="bad'model")
    assert proc.returncode != 0


# --- static checks ---------------------------------------------------------------------


@pytest.mark.parametrize("script", ["setup.sh", "install.sh", "nginx-real-ip.sh"])
def test_scripts_parse_with_sh_and_dash(script):
    path = str(ROOT / script)
    assert subprocess.run(["sh", "-n", path]).returncode == 0
    dash = shutil.which("dash")
    if dash:
        assert subprocess.run([dash, "-n", path]).returncode == 0


def test_compose_has_caddy_profile_and_healthchecks():
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "ipv4_address: 172.28.255.250" in compose
    assert 'profiles: ["caddy"]' in compose
    assert "caddy:2.8-alpine" in compose
    assert compose.count("healthcheck:") >= 4  # postgres, backend, frontend (+ llm/ocr)
    assert "TRUSTED_PROXIES: ${TRUSTED_PROXIES-172.28.0.1}" in compose
    assert "{$CADDY_TRUSTED_PROXIES" in (ROOT / "Caddyfile").read_text()


# --- setup.sh Cloudflare detection (I9) -------------------------------------------------


def _detect(tmp_path, resolver, url="https://paisa.example.com", **extra):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # setup.sh uses getent first when it exists, so this stub is the only resolver consulted.
    stub = bin_dir / "getent"
    stub.write_text("#!/bin/sh\n" + resolver + "\n")
    stub.chmod(0o755)
    cf = tmp_path / "cf.txt"
    cf.write_text("104.16.0.0/13\n2606:4700::/32\n")
    d = tmp_path / "app"
    d.mkdir()
    _setup_dir(d)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(d),
        "PAISA_NONINTERACTIVE": "1",
        "PAISA_SKIP_UP": "1",
        "PAISA_DETECT": "1",
        "PAISA_URL": url,
        "PAISA_PROXY_MODE": "none",
        "PAISA_LLM": "local",
        "PAISA_CF_IPS_FILE": str(cf),
        **extra,
    }
    proc = subprocess.run(["sh", "setup.sh"], cwd=d, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert proc.returncode == 0, proc.stderr
    return _env(d), proc


def test_detect_cloudflare_address_defaults_to_yes(tmp_path):
    out, _ = _detect(tmp_path, 'echo "104.16.1.2 STREAM paisa.example.com"\necho "2606:4700::1 STREAM paisa.example.com"')
    assert out["BEHIND_CLOUDFLARE"] == "true"
    assert out["TRUSTED_PROXIES_CF"] == "104.16.0.0/13,2606:4700::/32"


def test_detect_non_cloudflare_address_defaults_to_no(tmp_path):
    out, _ = _detect(tmp_path, 'echo "203.0.113.5 STREAM paisa.example.com"')
    assert out["BEHIND_CLOUDFLARE"] == "false"
    # One address outside the ranges is enough to answer no.
    two = tmp_path / "two"
    two.mkdir()
    out2, _ = _detect(two, 'echo "104.16.1.2 STREAM h"\necho "203.0.113.5 STREAM h"')
    assert out2["BEHIND_CLOUDFLARE"] == "false"


def test_detect_unresolvable_host_warns_and_continues(tmp_path):
    out, proc = _detect(tmp_path, "exit 2", url="https://paisa.invalid")
    assert "does not resolve yet" in proc.stdout
    assert out["BEHIND_CLOUDFLARE"] == "false"


def test_explicit_cloudflare_answer_beats_detection(tmp_path):
    out, _ = _detect(tmp_path, 'echo "104.16.1.2 STREAM paisa.example.com"', PAISA_CLOUDFLARE="no")
    assert out["BEHIND_CLOUDFLARE"] == "false"


# --- review fixes -----------------------------------------------------------------------


def test_nginx_sends_a_single_resolved_client_address_to_the_backend():
    nginx = (ROOT / "nginx.conf").read_text()
    api = nginx[nginx.index("location /api/"):nginx.index("# Hashed build output")]
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in api
    assert "proxy_set_header X-Real-IP $remote_addr;" in api
    code = "\n".join(ln for ln in api.splitlines() if not ln.strip().startswith("#"))
    assert "$proxy_add_x_forwarded_for" not in code


async def test_uvicorn_trusts_only_the_last_untrusted_hop():
    # Why nginx must send a single address: uvicorn walks X-Forwarded-For from the right and
    # skips trusted hosts, and the gateway is inside the trusted subnet.
    assert await _client_seen_by("172.28.0.5", "203.0.113.9") == "203.0.113.9"
    assert await _client_seen_by("172.28.0.5", "9.9.9.9, 172.28.0.1") == "9.9.9.9"


def test_compose_defaults_keep_phase_11_behaviour_for_old_env_files():
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "TRUSTED_PROXIES: ${TRUSTED_PROXIES-172.28.0.1}" in compose
    assert "PROXY_MODE: ${PROXY_MODE-legacy}" in compose
    example = (ROOT / ".env.example").read_text().splitlines()
    assert "PROXY_MODE=none" in example and "TRUSTED_PROXIES=" in example


def test_setup_legacy_env_forces_the_proxy_questions(tmp_path):
    d = _setup_dir(tmp_path)
    legacy = [
        ln
        for ln in (ROOT / ".env.example").read_text().splitlines()
        if not ln.startswith(("PROXY_MODE=", "TRUSTED_PROXIES", "BEHIND_CLOUDFLARE=", "CADDY_TRUSTED", "COMPOSE_PROFILES=", "PAISA_DOMAIN="))
    ]
    (d / ".env").write_text("\n".join(legacy) + "\nPOSTGRES_PASSWORD=keepme\nJWT_SECRET=abc\nSECRETS_KEY=zzz\n")
    proc = _run_setup(d, PAISA_URL="https://p.example.com", PAISA_PROXY_MODE="host")
    assert proc.returncode == 0, proc.stderr
    assert "no proxy settings yet" in proc.stdout
    env = _env(d)
    assert env["PROXY_MODE"] == "host" and env["TRUSTED_PROXIES"] == "172.28.0.1"
    assert env["POSTGRES_PASSWORD"] == "keepme"
    assert env["LLM_BACKEND"] == "llamacpp"  # the LLM answers were not touched


def test_setup_docker_mode_attached_and_published(tmp_path):
    d = _setup_dir(tmp_path)
    proc = _run_setup(d, PAISA_URL="https://p.example.com", PAISA_PROXY_MODE="docker", PAISA_LLM="local",
                      PAISA_DOCKER_ATTACHED="yes", PAISA_TRUSTED_PROXIES="172.28.255.240")
    assert proc.returncode == 0, proc.stderr
    env = _env(d)
    assert env["TRUSTED_PROXIES"] == "172.28.255.240" and env["PAISA_BIND"] == "127.0.0.1"
    d2 = tmp_path / "two"
    d2.mkdir()
    _setup_dir(d2)
    proc = _run_setup(d2, PAISA_URL="https://p.example.com", PAISA_PROXY_MODE="docker", PAISA_LLM="local",
                      PAISA_DOCKER_ATTACHED="no")
    assert proc.returncode == 0, proc.stderr
    assert _env(d2)["TRUSTED_PROXIES"] == "172.28.0.1"
    assert "port 3000 must not be reachable" in proc.stdout
    # A range is not accepted for the attached case.
    d3 = tmp_path / "three"
    d3.mkdir()
    _setup_dir(d3)
    proc = _run_setup(d3, PAISA_URL="https://p.example.com", PAISA_PROXY_MODE="docker", PAISA_LLM="local",
                      PAISA_DOCKER_ATTACHED="yes", PAISA_TRUSTED_PROXIES="172.28.0.0/16")
    assert proc.returncode != 0


def test_setup_rejects_bad_hosts_and_accepts_bracketed_ipv6(tmp_path):
    for bad in ("https://exa mple.com", "https://user@host.com", "https://exa_mple.com", "https://[::g]"):
        d = tmp_path / str(abs(hash(bad)))
        d.mkdir()
        _setup_dir(d)
        proc = _run_setup(d, PAISA_URL=bad, PAISA_PROXY_MODE="none", PAISA_LLM="local")
        assert proc.returncode != 0, bad
    d = tmp_path / "ok"
    d.mkdir()
    _setup_dir(d)
    assert _run_setup(d, PAISA_URL="http://[::1]:3000", PAISA_PROXY_MODE="none", PAISA_LLM="local").returncode == 0
    assert _env(d)["PAISA_DOMAIN"] == "'[::1]'"


def test_setup_warns_for_cloudflare_without_proxy(tmp_path):
    d = _setup_dir(tmp_path)
    cf = tmp_path / "cf.txt"
    cf.write_text("173.245.48.0/20\n")
    proc = _run_setup(d, PAISA_URL="https://p.example.com", PAISA_CLOUDFLARE="yes", PAISA_PROXY_MODE="none",
                      PAISA_LLM="local", PAISA_CF_IPS_FILE=str(cf))
    assert proc.returncode == 0, proc.stderr
    assert "does not proxy port 3000" in proc.stdout


def test_setup_records_the_installed_ref(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, PAISA_URL="https://p.example.com", PAISA_PROXY_MODE="none", PAISA_LLM="local",
                      PAISA_REF="v1.2.3").returncode == 0
    assert _env(d)["PAISA_REF"] == "v1.2.3"


# --- second review round ------------------------------------------------------------------


def _legacy_env(d):
    legacy = [
        ln
        for ln in (ROOT / ".env.example").read_text().splitlines()
        if not ln.startswith(("PROXY_MODE=", "TRUSTED_PROXIES", "BEHIND_CLOUDFLARE=", "CADDY_TRUSTED", "COMPOSE_PROFILES=", "PAISA_DOMAIN="))
    ]
    (d / ".env").write_text("\n".join(legacy) + "\nPOSTGRES_PASSWORD=keepme\nJWT_SECRET=abc\nSECRETS_KEY=zzz\n")


def test_setup_legacy_env_defaults_to_host_never_none(tmp_path):
    d = _setup_dir(tmp_path)
    _legacy_env(d)
    # Non-interactive and no proxy answer: the previous behaviour is kept, with a note.
    proc = _run_setup(d, PAISA_URL="https://p.example.com")
    assert proc.returncode == 0, proc.stderr
    env = _env(d)
    assert env["PROXY_MODE"] == "host" and env["TRUSTED_PROXIES"] == "172.28.0.1"
    assert env["PAISA_BIND"] == "0.0.0.0"  # the legacy binding is kept
    assert "Re-run ./setup.sh interactively" in proc.stdout
    # An explicit answer still wins.
    d2 = tmp_path / "two"
    d2.mkdir()
    _setup_dir(d2)
    _legacy_env(d2)
    assert _run_setup(d2, PAISA_URL="https://p.example.com", PAISA_PROXY_MODE="none").returncode == 0
    assert _env(d2)["PROXY_MODE"] == "none"


def test_legacy_proxy_mode_warns_at_startup_and_in_nginx(tmp_path, monkeypatch, caplog):
    from app.main import warn_if_proxy_settings_missing

    monkeypatch.setattr(settings, "proxy_mode", "legacy")
    with caplog.at_level("WARNING"):
        warn_if_proxy_settings_missing()
    assert "Proxy settings are missing from .env; run ./setup.sh" in caplog.text
    caplog.clear()
    monkeypatch.setattr(settings, "proxy_mode", "none")
    warn_if_proxy_settings_missing()
    assert caplog.text == ""
    lines, err = _run_real_ip(tmp_path, TRUSTED_PROXIES="172.28.0.1", PROXY_MODE="legacy")
    assert lines == ["set_real_ip_from 172.28.0.1;"]
    assert "proxy settings are missing" in err


def _classify(rows):
    proc = subprocess.run(
        ["sh", str(ROOT / "setup.sh")],
        input="\n".join(rows) + "\n",
        env={"PATH": os.environ["PATH"], "PAISA_TEST_CLASSIFY": "1"},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.split("\n")[:-1]


def test_service_classification():
    healthy = ["postgres|running|healthy", "backend|running|healthy", "frontend|running|healthy", "ai-worker|running|"]
    assert _classify(healthy) == []
    # Models downloading: benign, together with the worker waiting for them.
    out = _classify(healthy[:3] + ["llm|running|starting", "ocr|running|unhealthy", "ai-worker|created|"])
    assert sorted(out) == ["benign ai-worker", "benign llm", "benign ocr"]
    # Real failures.
    assert _classify(["llm|exited|"]) == ["fail llm"]
    assert _classify(["ocr|restarting|"]) == ["fail ocr"]
    assert _classify(["ai-worker|restarting|"]) == ["fail ai-worker"]
    assert _classify(["ai-worker|exited|"]) == ["fail ai-worker"]
    assert _classify(["backend|running|unhealthy"]) == ["fail backend"]
    assert _classify(["frontend|exited|"]) == ["fail frontend"]
    assert _classify(["backend|running|starting"]) == ["fail backend"]


def test_setup_docker_attached_ip_must_be_a_usable_paisa_network_address(tmp_path):
    for i, bad in enumerate(["172.28.0.0", "172.28.0.1", "172.28.255.250", "172.28.255.255", "10.0.0.5", "172.29.0.5"]):
        d = tmp_path / f"b{i}"
        d.mkdir()
        _setup_dir(d)
        proc = _run_setup(d, PAISA_URL="https://p.example.com", PAISA_PROXY_MODE="docker", PAISA_LLM="local",
                          PAISA_DOCKER_ATTACHED="yes", PAISA_TRUSTED_PROXIES=bad)
        assert proc.returncode != 0, bad
    d = tmp_path / "good"
    d.mkdir()
    _setup_dir(d)
    proc = _run_setup(d, PAISA_URL="https://p.example.com", PAISA_PROXY_MODE="docker", PAISA_LLM="local",
                      PAISA_DOCKER_ATTACHED="yes", PAISA_TRUSTED_PROXIES="172.28.255.240")
    assert proc.returncode == 0, proc.stderr
