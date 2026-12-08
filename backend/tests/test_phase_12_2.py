"""Phase 12.2: browser crypto and MIME checks (run in Node), the mail question in setup.sh."""

import base64
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_phase_11_1 import ROOT, _env, _run_setup, _setup_dir

BASE = dict(PAISA_URL="https://paisa.example.com", PAISA_CLOUDFLARE="no", PAISA_PROXY_MODE="none", PAISA_LLM="remote",
            PAISA_LLM_URL="https://llm.example.com/v1", PAISA_LLM_MODEL="m")


def _sub(tmp_path, name):
    (tmp_path / name).mkdir()
    return tmp_path / name


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_browser_crypto_opens_the_backend_vector_and_parses_mime():
    proc = subprocess.run(
        ["node", str(ROOT / "frontend" / "scripts" / "test-mail-crypto.mjs")], capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "passed" in proc.stdout


def test_vector_public_key_is_a_raw_x25519_key():
    vector = json.loads((Path(__file__).parent / "fixtures" / "mail_crypto_vector.json").read_text())
    assert len(base64.b64decode(vector["public_key"])) == 32


# --------------------------------------------------------------------------- setup.sh mail question


def test_setup_mail_local(tmp_path):
    d = _setup_dir(tmp_path)
    proc = _run_setup(d, PAISA_MAIL="local", PAISA_MAIL_SMTP_PORT="2526", **BASE)
    assert proc.returncode == 0, proc.stderr
    env = _env(d)
    assert env["MAIL_DOMAIN"] == "paisa.example.com"  # defaults to the host of the public URL
    assert env["MAIL_SMTP_PORT"] == "2526"
    assert env["MAIL_INBOUND_TOKEN"] == ""
    assert "mail" in env["COMPOSE_PROFILES"].split(",")
    assert re.search(r"^\s+MX\s+paisa\.example\.com\s+paisa\.example\.com\s+-\s+10$", proc.stdout, re.M)
    assert env["MAIL_MX_HOST"] == "paisa.example.com"  # no Cloudflare: the app host is the MX target
    assert "mail-local.md" in proc.stdout


def test_setup_mail_local_with_own_domain_and_default_port(tmp_path):
    d = _setup_dir(tmp_path)
    proc = _run_setup(d, PAISA_MAIL="local", PAISA_MAIL_DOMAIN="Mail.Example.com", **BASE)
    assert proc.returncode == 0, proc.stderr
    env = _env(d)
    assert env["MAIL_DOMAIN"] == "mail.example.com"
    assert env["MAIL_SMTP_PORT"] == "25"
    assert re.search(r"^\s+MX\s+mail\.example\.com\s+paisa\.example\.com\s+-\s+10$", proc.stdout, re.M)


def test_setup_mail_cloudflare_token_is_generated_kept_and_never_printed(tmp_path):
    d = _setup_dir(tmp_path)
    proc = _run_setup(d, PAISA_MAIL="cloudflare", PAISA_MAIL_DOMAIN="mail.example.com", **BASE)
    assert proc.returncode == 0, proc.stderr
    env = _env(d)
    token = env["MAIL_INBOUND_TOKEN"]
    assert re.fullmatch(r"[0-9a-f]{64}", token)
    assert env["MAIL_DOMAIN"] == "mail.example.com"
    assert "mail" not in env["COMPOSE_PROFILES"].split(",")
    assert token not in proc.stdout + proc.stderr
    assert "https://paisa.example.com/api/mail/inbound" in proc.stdout
    assert "wrangler secret put PAISA_INBOUND_TOKEN" in proc.stdout
    assert "mail-cloudflare.md" in proc.stdout

    # Re-running with the same answer keeps the token; so does a plain keep.
    again = _run_setup(d, PAISA_ACTION="change", PAISA_MAIL="cloudflare", PAISA_MAIL_DOMAIN="mail.example.com", **BASE)
    assert again.returncode == 0, again.stderr
    assert _env(d)["MAIL_INBOUND_TOKEN"] == token
    assert token not in again.stdout + again.stderr
    keep = _run_setup(d)
    assert keep.returncode == 0, keep.stderr
    assert _env(d)["MAIL_INBOUND_TOKEN"] == token
    assert token not in keep.stdout + keep.stderr


def test_setup_mail_none_leaves_keys_empty_and_switching_clears_them(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, PAISA_MAIL="none", **BASE).returncode == 0
    env = _env(d)
    assert env["MAIL_DOMAIN"] == "" and env["MAIL_INBOUND_TOKEN"] == "" and env["COMPOSE_PROFILES"] == ""
    assert _run_setup(d, PAISA_ACTION="change", PAISA_MAIL="local", **BASE).returncode == 0
    assert "mail" in _env(d)["COMPOSE_PROFILES"].split(",")
    assert _run_setup(d, PAISA_ACTION="change", PAISA_MAIL="none", **BASE).returncode == 0
    env = _env(d)
    assert env["MAIL_DOMAIN"] == "" and env["COMPOSE_PROFILES"] == ""


def test_setup_mail_rejects_bad_domain_and_port(tmp_path):
    d = _setup_dir(tmp_path)
    bad = _run_setup(d, PAISA_MAIL="local", PAISA_MAIL_DOMAIN="bad domain!", **BASE)
    assert bad.returncode != 0 and "domain name" in bad.stderr
    d2 = _setup_dir(_sub(tmp_path, "second"))
    bad = _run_setup(d2, PAISA_MAIL="local", PAISA_MAIL_SMTP_PORT="99999", **BASE)
    assert bad.returncode != 0 and "between 1 and 65535" in bad.stderr


def test_setup_mail_answer_defaults_to_none_and_rejects_unknown(tmp_path):
    d = _setup_dir(tmp_path)
    assert _run_setup(d, **BASE).returncode == 0
    assert _env(d)["MAIL_DOMAIN"] == ""
    d2 = _setup_dir(_sub(tmp_path, "other"))
    bad = _run_setup(d2, PAISA_MAIL="smtp", **BASE)
    assert bad.returncode != 0 and "local, cloudflare, none" in bad.stderr


def test_setup_mail_local_behind_cloudflare_warns_about_grey_cloud(tmp_path):
    d = _setup_dir(tmp_path)
    ranges = tmp_path / "cf-ips.txt"
    ranges.write_text("173.245.48.0/20\n")
    proc = _run_setup(
        d, PAISA_MAIL="local", PAISA_CF_IPS_FILE=str(ranges),
        **{**BASE, "PAISA_CLOUDFLARE": "yes", "PAISA_PROXY_MODE": "caddy"},
    )
    assert proc.returncode == 0, proc.stderr
    assert re.search(r"^\s+A\s+mail\.paisa\.example\.com\s+this server's public IP\s+DNS only \(grey cloud\)", proc.stdout, re.M)
    assert re.search(r"^\s+MX\s+paisa\.example\.com\s+mail\.paisa\.example\.com\s+-\s+10$", proc.stdout, re.M)
    assert _env(d)["MAIL_MX_HOST"] == "mail.paisa.example.com"
    assert "nc -vz mail.paisa.example.com 25" in proc.stdout
    d2 = _setup_dir(_sub(tmp_path, "plain"))
    proc = _run_setup(d2, PAISA_MAIL="local", **BASE)
    assert "grey cloud" not in proc.stdout
