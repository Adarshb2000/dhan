"""Phase 14.2: /setup-check endpoint, setup.sh question order, instructions and `check`."""

import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import threading
from urllib.parse import parse_qs, urlparse

import pytest

from tests.test_phase_11_1 import ROOT, _env, _run_setup, _setup_dir

# --- endpoint ---------------------------------------------------------------------------


async def test_setup_check_echoes_token_and_client_ip(client):
    resp = await client.get("/setup-check", params={"token": "abc_DEF-123"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["service"] == "paisa" and body["token"] == "abc_DEF-123"
    assert body["client_ip"]
    assert resp.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("token", ["", "a" * 65, "a b", "a/b", "a.b", "x;y"])
async def test_setup_check_rejects_bad_tokens(client, token):
    resp = await client.get("/setup-check", params={"token": token})
    assert resp.status_code == 422


async def test_setup_check_needs_a_token_and_no_auth(client):
    assert (await client.get("/setup-check")).status_code == 422
    assert (await client.get("/setup-check", params={"token": "a" * 64})).status_code == 200


# --- setup.sh questions -----------------------------------------------------------------

BASE = {
    "PAISA_URL": "https://paisa.example.com",
    "PAISA_CLOUDFLARE": "no",
    "PAISA_LLM": "remote",
    "PAISA_LLM_URL": "https://llm.example.com/v1",
    "PAISA_LLM_MODEL": "m",
}


def test_proxy_software_is_stored_for_host_and_docker(tmp_path):
    d = _setup_dir(_mk(tmp_path, "a"))
    assert _run_setup(d, PAISA_PROXY_MODE="host", PAISA_PROXY_SOFTWARE="haproxy", **BASE).returncode == 0
    env = _env(d)
    assert env["PROXY_MODE"] == "host" and env["PROXY_SOFTWARE"] == "haproxy"
    d = _setup_dir(_mk(tmp_path, "b"))
    assert _run_setup(d, PAISA_PROXY_MODE="docker", PAISA_DOCKER_ATTACHED="no", **BASE).returncode == 0
    assert _env(d)["PROXY_SOFTWARE"] == "npm"  # default for docker
    d = _setup_dir(_mk(tmp_path, "c"))
    assert _run_setup(d, PAISA_PROXY_MODE="caddy", PAISA_PROXY_SOFTWARE="nginx", **BASE).returncode == 0
    assert _env(d)["PROXY_SOFTWARE"] == ""  # not asked


def test_invalid_proxy_software_is_rejected(tmp_path):
    d = _setup_dir(tmp_path)
    proc = _run_setup(d, PAISA_PROXY_MODE="host", PAISA_PROXY_SOFTWARE="apache", **BASE)
    assert proc.returncode != 0 and "Choose one of: nginx" in proc.stderr


def test_question_order_is_url_proxy_cloudflare(tmp_path):
    text = (ROOT / "setup.sh").read_text()
    order = [text.index(f"  {q}\n") for q in ("q_url", "q_proxy", "q_cloudflare")]
    assert order == sorted(order)
    assert 'info "1. Public URL"' in text and 'info "2. Reverse proxy"' in text and 'info "3. Cloudflare"' in text


def test_noninteractive_setup_prints_no_instructions_and_skips_the_check(tmp_path):
    d = _setup_dir(tmp_path)
    proc = _run_setup(d, PAISA_PROXY_MODE="none", **BASE)
    assert proc.returncode == 0
    assert "Records and settings" not in proc.stdout and "Checking that" not in proc.stdout


@pytest.mark.parametrize("script", ["setup.sh"])
def test_setup_parses_with_sh_and_dash(script):
    assert subprocess.run(["sh", "-n", str(ROOT / script)]).returncode == 0
    if shutil.which("dash"):
        assert subprocess.run(["dash", "-n", str(ROOT / script)]).returncode == 0


GUIDE_SNIPPETS = {
    "proxy-host.md": ("nginx", "haproxy", "traefik", "caddy"),
}


def test_guides_hold_the_same_snippets_as_setup(tmp_path):
    """Run setup's print_instructions logic via a host-mode .env and compare lines with the guide."""
    guide = (ROOT / "docs/selfhost/proxy-host.md").read_text().replace("paisa.example.com", "DOM")
    for soft in ("nginx", "haproxy", "traefik", "caddy"):
        d = _setup_dir(_mk(tmp_path, soft))
        assert _run_setup(d, PAISA_PROXY_MODE="host", PAISA_PROXY_SOFTWARE=soft,
                          **{**BASE, "PAISA_URL": "https://DOM"}).returncode == 0
        out = _instructions(d)
        lines = [ln.strip() for ln in out.split("Proxy config for", 1)[1].splitlines()[1:] if ln.startswith("     ")]
        assert lines, soft
        for ln in lines:
            assert ln in guide, (soft, ln)


def _mk(tmp_path, name):
    p = tmp_path / name
    p.mkdir()
    return p


def _instructions(d):
    # Interactive path needs a tty; call the function by sourcing the pieces instead.
    script = (d / "setup.sh").read_text()
    script = script.split("if [ \"${PAISA_TEST_CLASSIFY:-0}\"")[0] + "\nprint_instructions\n"
    (d / "probe.sh").write_text(script)
    env = {"PATH": os.environ["PATH"], "HOME": str(d), "PAISA_NONINTERACTIVE": "1", "PAISA_SKIP_UP": "1"}
    return subprocess.run(["sh", "probe.sh"], cwd=d, env=env, capture_output=True, text=True).stdout


def test_instructions_content_per_proxy(tmp_path):
    d = _setup_dir(_mk(tmp_path, "cf"))
    assert _run_setup(d, PAISA_PROXY_MODE="caddy", **{**BASE, "PAISA_CLOUDFLARE": "yes",
                      "PAISA_CF_IPS_FILE": ""}).returncode == 0
    out = _instructions(d)
    assert "Records and settings to create" in out
    assert "orange cloud" in out and "80 and 443" in out
    assert re.search(r"^\s+A\s+paisa\.example\.com\s+this server's public IP\s+Proxied \(orange cloud\)", out, re.M)
    d = _setup_dir(_mk(tmp_path, "none"))
    assert _run_setup(d, PAISA_PROXY_MODE="none", **BASE).returncode == 0
    out = _instructions(d)
    assert "firewall: 3426" in out and "cannot decrypt mail" in out
    d = _setup_dir(_mk(tmp_path, "npm"))
    assert _run_setup(d, PAISA_PROXY_MODE="docker", PAISA_PROXY_SOFTWARE="npm", PAISA_DOCKER_ATTACHED="yes",
                      PAISA_TRUSTED_PROXIES="172.28.255.240", **BASE).returncode == 0
    assert "paisa-frontend" in _instructions(d)


# --- ./setup.sh check against fake servers -----------------------------------------------


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Fake:
    """HTTP server: `mode` is ok:<client_ip>, status:<code> or wrong-body."""

    def __init__(self, mode):
        outer = self
        self.mode = mode

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                tok = parse_qs(urlparse(self.path).query).get("token", [""])[0]
                kind, _, arg = outer.mode.partition(":")
                if kind == "ok":
                    body, code = json.dumps({"service": "paisa", "token": tok, "client_ip": arg}), 200
                elif kind == "redirect":
                    self.send_response(301)
                    self.send_header("Location", arg)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                elif kind == "status":
                    body, code = "bad gateway", int(arg)
                else:
                    body, code = "<html>hello</html>", 200
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

        self.srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _check(tmp_path, public_mode, local_mode="ok:172.28.0.1", public_port=None, mode="host", **extra):
    d = _setup_dir(tmp_path)
    local, public = Fake(local_mode), None
    try:
        if public_mode is not None:
            public = Fake(public_mode)
        pport = public.port if public else public_port or _free_port()
        assert _run_setup(d, PAISA_PROXY_MODE=mode, PAISA_PROXY_SOFTWARE="nginx",
                          **{**BASE, "PAISA_URL": f"http://127.0.0.1:{pport}"}).returncode == 0
        env = {"PATH": os.environ["PATH"], "HOME": str(d), "PAISA_NONINTERACTIVE": "1",
               "PAISA_CHECK_FORCE": "1", "PAISA_PORT": str(local.port), **extra}
        (d / ".env").write_text(re.sub(r"(?m)^PAISA_PORT=.*$", f"PAISA_PORT={local.port}", (d / ".env").read_text()))
        return subprocess.run(["sh", "setup.sh", "check"], cwd=d, env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60)
    finally:
        local.close()
        if public:
            public.close()


def test_check_success_with_a_public_client_ip(tmp_path):
    proc = _check(tmp_path, "ok:203.0.113.7")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Public URL works." in proc.stdout and "Client IP passes through correctly." in proc.stdout


def test_check_warns_when_the_client_ip_is_a_proxy_address(tmp_path):
    proc = _check(tmp_path, "ok:172.28.0.1")
    assert proc.returncode == 0
    assert "Public URL works." in proc.stdout and "X-Forwarded-For does not arrive" in proc.stdout
    assert "proxy_set_header X-Forwarded-For" in proc.stdout and "TRUSTED_PROXIES" in proc.stdout


def test_check_reports_502_with_the_upstream(tmp_path):
    proc = _check(tmp_path, "status:502")
    assert proc.returncode == 1
    assert "proxy cannot reach Paisa" in proc.stdout and "127.0.0.1:" in proc.stdout


def test_check_reports_a_wrong_body(tmp_path):
    proc = _check(tmp_path, "wrong-body")
    assert proc.returncode == 1 and "points to something else" in proc.stdout


def test_check_reports_connection_refused(tmp_path):
    proc = _check(tmp_path, None)
    assert proc.returncode == 1 and "Could not connect" in proc.stdout


def test_check_reports_a_local_failure(tmp_path):
    proc = _check(tmp_path, "ok:203.0.113.7", local_mode="status:500")
    assert proc.returncode == 1 and "not answering locally" in proc.stdout


def test_check_skips_localhost_without_force(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, PAISA_PROXY_MODE="none", **{**BASE, "PAISA_URL": "http://localhost:3426"}).returncode == 0
    env = {"PATH": os.environ["PATH"], "HOME": str(d), "PAISA_NONINTERACTIVE": "1"}
    proc = subprocess.run(["sh", "setup.sh", "check"], cwd=d, env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=30)
    assert proc.returncode == 0 and "nothing to check" in proc.stdout


def test_check_without_env_fails(tmp_path):
    d = _setup_dir(tmp_path)
    proc = subprocess.run(["sh", "setup.sh", "check"], cwd=d, env={"PATH": os.environ["PATH"]},
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert proc.returncode != 0 and ".env not found" in proc.stderr


# --- review fixes ------------------------------------------------------------------------


def _no_curl_path(tmp_path):
    """A PATH with every tool of the normal PATH except curl."""
    d = tmp_path / "nocurl-bin"
    d.mkdir()
    for part in os.environ["PATH"].split(":"):
        if not os.path.isdir(part):
            continue
        for name in os.listdir(part):
            full = os.path.join(part, name)
            if name != "curl" and not (d / name).exists() and os.access(full, os.X_OK):
                os.symlink(full, d / name)
    return str(d)


needs_wget = pytest.mark.skipif(shutil.which("wget") is None, reason="wget not installed")


@pytest.mark.parametrize("code", [521, 525, 526])
def test_caddy_retries_cloudflare_origin_errors(tmp_path, code):
    proc = _check(tmp_path, f"status:{code}", mode="caddy", PAISA_CHECK_WAIT="2")
    assert proc.returncode == 1
    assert "Retrying" in proc.stdout
    if code in (525, 526):
        assert "origin certificate is missing or invalid" in proc.stdout and "Flexible" in proc.stdout


def test_caddy_does_not_retry_a_502(tmp_path):
    proc = _check(tmp_path, "status:502", mode="caddy", PAISA_CHECK_WAIT="30")
    assert "Retrying" not in proc.stdout and "cannot reach Paisa" in proc.stdout


def test_caddy_wait_is_bounded_by_the_clock(tmp_path):
    import time

    t0 = time.time()
    proc = _check(tmp_path, None, mode="caddy", PAISA_CHECK_WAIT="3")
    assert proc.returncode == 1 and "Retrying" in proc.stdout and "Could not connect" in proc.stdout
    assert time.time() - t0 < 30


def test_non_caddy_never_retries(tmp_path):
    proc = _check(tmp_path, None, PAISA_CHECK_WAIT="30")
    assert "Retrying" not in proc.stdout


def test_redirect_is_reported_with_the_https_hint_curl(tmp_path):
    proc = _check(tmp_path, "redirect:https://127.0.0.1/api/setup-check")
    assert proc.returncode == 1
    assert "The URL redirects to https://127.0.0.1/api/setup-check" in proc.stdout
    assert "Set the public URL to https://127.0.0.1" in proc.stdout


@needs_wget
def test_redirect_is_reported_with_the_https_hint_wget(tmp_path):
    proc = _check(tmp_path, "redirect:https://127.0.0.1/api/setup-check", PATH=_no_curl_path(tmp_path))
    assert proc.returncode == 1
    assert "The URL redirects to https://127.0.0.1/api/setup-check" in proc.stdout
    assert "Set the public URL to https://127.0.0.1" in proc.stdout


def test_redirect_to_another_host_has_no_https_hint(tmp_path):
    proc = _check(tmp_path, "redirect:https://other.example.org/x")
    assert "The URL redirects to https://other.example.org/x" in proc.stdout
    assert "Set the public URL" not in proc.stdout


def _mkdirs(tmp_path, name):
    p = tmp_path / name
    p.mkdir()
    return p


@needs_wget
def test_wget_success_and_connection_refused(tmp_path):
    path = _no_curl_path(tmp_path)
    ok = _check(_mkdirs(tmp_path, "ok"), "ok:203.0.113.7", PATH=path)
    assert ok.returncode == 0 and "Public URL works." in ok.stdout
    proc = _check(_mkdirs(tmp_path, "refused"), None, PATH=path)
    assert proc.returncode == 1 and "Could not connect" in proc.stdout


@pytest.mark.parametrize("use_wget", [False, True])
def test_probes_ignore_proxy_environment(tmp_path, use_wget):
    if use_wget and shutil.which("wget") is None:
        pytest.skip("wget not installed")
    dead = "http://127.0.0.1:9"
    extra = {k: dead for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")}
    if use_wget:
        extra["PATH"] = _no_curl_path(tmp_path)
    proc = _check(tmp_path, "ok:203.0.113.7", **extra)
    assert proc.returncode == 0 and "Public URL works." in proc.stdout


def test_missing_client_ip_is_not_reported_as_correct(tmp_path):
    proc = _check(tmp_path, "ok:")
    assert proc.returncode == 0
    assert "could not read the client IP" in proc.stdout and "passes through correctly" not in proc.stdout


def test_no_curl_or_wget_fails_the_check_without_dying(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    for part in os.environ["PATH"].split(":"):
        if os.path.isdir(part):
            for name in os.listdir(part):
                if name not in ("curl", "wget") and not (d / name).exists() and os.access(os.path.join(part, name), os.X_OK):
                    os.symlink(os.path.join(part, name), d / name)
    proc = _check(tmp_path, "ok:203.0.113.7", PATH=str(d))
    assert proc.returncode == 1
    assert "Neither curl nor wget" in proc.stdout


def test_empty_proxy_software_falls_back_to_your_proxy(tmp_path):
    d = _setup_dir(_mk(tmp_path, "e"))
    assert _run_setup(d, PAISA_PROXY_MODE="custom", PAISA_TRUSTED_PROXIES="10.0.0.5", **BASE).returncode == 0
    assert "Proxy config: forward" in _instructions(d)
    d = _setup_dir(_mk(tmp_path, "f"))
    assert _run_setup(d, PAISA_PROXY_MODE="host", PAISA_PROXY_SOFTWARE="nginx", **BASE).returncode == 0
    set_env = (d / ".env").read_text().replace("PROXY_SOFTWARE=nginx", "PROXY_SOFTWARE=")
    (d / ".env").write_text(set_env)
    out = _instructions(d)
    assert "Proxy config for your proxy, forwarding to" in out and "Forward paisa.example.com" in out


def test_nginx_block_listens_per_scheme(tmp_path):
    d = _setup_dir(_mk(tmp_path, "h"))
    assert _run_setup(d, PAISA_PROXY_MODE="host", PAISA_PROXY_SOFTWARE="nginx",
                      **{**BASE, "PAISA_URL": "http://paisa.example.com"}).returncode == 0
    out = _instructions(d)
    assert "listen 80;" in out and "listen 443" not in out and "ssl_certificate" not in out
    d = _setup_dir(_mk(tmp_path, "s"))
    assert _run_setup(d, PAISA_PROXY_MODE="host", PAISA_PROXY_SOFTWARE="nginx", **BASE).returncode == 0
    out = _instructions(d)
    assert "listen 443 ssl;" in out and "# ssl_certificate" in out


def test_cloudflare_wording_and_trusted_hint(tmp_path):
    ranges = tmp_path / "cf.txt"
    ranges.write_text("173.245.48.0/20\n2400:cb00::/32\n")
    BASE = {**globals()["BASE"], "PAISA_CF_IPS_FILE": str(ranges)}
    d = _setup_dir(_mk(tmp_path, "c1"))
    assert _run_setup(d, PAISA_PROXY_MODE="caddy", **{**BASE, "PAISA_CLOUDFLARE": "yes"}).returncode == 0
    out = _instructions(d)
    assert "Never Flexible" in out
    d = _setup_dir(_mk(tmp_path, "c2"))
    assert _run_setup(d, PAISA_PROXY_MODE="host", PAISA_PROXY_SOFTWARE="caddy",
                      **{**BASE, "PAISA_CLOUDFLARE": "yes"}).returncode == 0
    out = _instructions(d)
    assert "Never Flexible" in out and "trusted_proxies static" in out
    assert "never Flexible" in (ROOT / "docs/selfhost/cloudflare.md").read_text()
