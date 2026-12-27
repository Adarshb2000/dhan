"""Phase 14.3: setup.sh questions a first-time self-hoster can answer (numbered choices, explanations, DNS records)."""

import os
import pty
import re
import select
import stat
import subprocess
import time

from tests.test_phase_11_1 import ROOT, _detect, _env, _run_setup, _setup_dir
from tests.test_phase_14_2 import _instructions

BASE = {
    "PAISA_URL": "https://paisa.example.com",
    "PAISA_CLOUDFLARE": "no",
    "PAISA_LLM": "remote",
    "PAISA_LLM_URL": "https://llm.example.com/v1",
    "PAISA_LLM_MODEL": "m",
}
CF_RANGES = "173.245.48.0/20\n2400:cb00::/32\n"


def _mkdir(tmp_path, name):
    p = tmp_path / name
    p.mkdir()
    return p


def _fakebin(tmp_path, ips="192.168.1.5 10.0.0.2"):
    """A fake `ip` listing the given addresses on eth0, plus Docker's own interfaces that setup must skip."""
    b = tmp_path / "fakebin"
    b.mkdir(exist_ok=True)
    lines = [f"2: eth0    inet {a}/24 brd 0.0.0.255 scope global eth0" for a in ips.split()]
    lines += [
        "3: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0",
        "4: br-1a2b3c    inet 172.28.0.1/16 brd 172.28.255.255 scope global br-1a2b3c",
        "5: br-9f9f9f    inet 172.30.0.1/16 brd 172.30.255.255 scope global br-9f9f9f",
    ]
    h = b / "ip"
    h.write_text("#!/bin/sh\ncat <<'EOF2'\n" + "\n".join(lines) + "\nEOF2\n")
    h.chmod(h.stat().st_mode | stat.S_IEXEC)
    return b


def _pty_setup(d, steps, extra_env=None, timeout=60):
    """Run setup.sh on a pty. steps: (text_to_wait_for, reply) in order. Returns the whole transcript."""
    env = {
        "PATH": f"{_fakebin(d.parent)}:{os.environ['PATH']}",
        "HOME": str(d),
        "PAISA_SKIP_UP": "1",
        "PAISA_DETECT": "0",
        "TERM": "dumb",
        **(extra_env or {}),
    }
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(d)
        os.execvpe("sh", ["sh", "setup.sh"], env)
    transcript = ""
    buf = ""
    deadline = time.time() + timeout
    i = 0
    try:
        while time.time() < deadline:
            r, _, _ = select.select([fd], [], [], 0.2)
            if r:
                try:
                    chunk = os.read(fd, 4096).decode(errors="replace")
                except OSError:
                    break
                if not chunk:
                    break
                transcript += chunk
                buf += chunk
            if i < len(steps) and steps[i][0] in buf:
                time.sleep(0.05)
                os.write(fd, b"\x04" if steps[i][1] is None else (steps[i][1] + "\n").encode())
                buf = ""
                i += 1
        else:
            raise AssertionError(f"timeout at step {i}: {steps[i:i + 1]}\n{transcript[-1500:]}")
    finally:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass
        os.close(fd)
    assert i == len(steps), f"stopped at step {i}: {steps[i:i + 1]}\n{transcript[-1500:]}"
    return transcript.replace("\r\n", "\n")


def _dir(tmp_path, name="d"):
    return _setup_dir(_mkdir(tmp_path, name))


def _flow_docker_npm_cf_local(tmp_path, name="d"):
    d = _dir(tmp_path, name)
    (tmp_path / "cf.txt").write_text(CF_RANGES)
    steps = [
        ("Public URL [", "https://paisa.example.com"),
        ("Your choice [5 = none]", "3"),
        ("Your choice [5 = npm]", ""),
        ("Your choice [1 = port 3426]", "1"),
        ("(orange cloud)? (yes/no) [no]", "yes"),
        ("Run the language model on this server? (yes/no)", "no"),
        ("OpenAI-compatible base URL", ""),
        ("API key", ""),
        ("Model name", "m"),
        ("Your choice [3 = none]", "1"),
        ("Mail domain [paisa.example.com]", ""),
        ("SMTP port to publish on this host [25]", ""),
        ("Your choice [2 = no]", ""),  # 6. Server email: the default, no
        ("Admin password", ""),
        ("Press Enter when this is done", ""),
    ]
    out = _pty_setup(d, steps, {"PAISA_CF_IPS_FILE": str(tmp_path / "cf.txt")})
    return d, out


# --- numbered choices -------------------------------------------------------------------


def test_pty_numbers_and_defaults_docker_npm_cloudflare_local_mail(tmp_path):
    d, out = _flow_docker_npm_cf_local(tmp_path)
    env = _env(d)
    assert env["PROXY_MODE"] == "docker" and env["PROXY_SOFTWARE"] == "npm"
    assert env["TRUSTED_PROXIES"] == "172.28.0.1" and env["BEHIND_CLOUDFLARE"] == "true"
    assert env["MAIL_DOMAIN"] == "paisa.example.com" and env["MAIL_MX_HOST"] == "mail.paisa.example.com"
    assert "mail" in env["COMPOSE_PROFILES"].split(",")
    # Before you start, explanations and "Read more" with the local path and the URL come first.
    assert out.index("Before you start") < out.index("1. Public URL") < out.index("Public URL [")
    first = out.split("Public URL [")[0]
    assert "docs/selfhost/README.md" in first and "https://github.com/" in first
    for q in ("Your choice [5 = none]", "Your choice [1 = port 3426]", "Your choice [3 = none]"):
        assert "Read more: docs/selfhost/" in out.split(q)[0]
    assert "Guide:" not in out
    # The proxy question speaks plainly and gives the upstream (a LAN IP, never localhost).
    assert "How will your proxy container reach Paisa?" in out
    assert "attached to paisa-network" not in out
    assert "Forward host: this server's LAN IP: 192.168.1.5" in out
    assert "other addresses of this server: 10.0.0.2" in out and "172." not in out.split("LAN IP:")[1].split("\n")[0]
    assert "Forward Hostname/IP 192.168.1.5, Forward Port 3426" in out
    assert not re.search(r"(Forward host|Forward Hostname/IP)[: ]+(localhost|127\.)", out)
    # Final screen: records table with Cloudflare, ports, SSL mode, proxy config.
    final = out.split("Records and settings to create")[1]
    assert re.search(r"A\s+paisa\.example\.com\s+this server's public IP\s+Proxied \(orange cloud\)", final)
    assert re.search(r"A\s+mail\.paisa\.example\.com\s+this server's public IP\s+DNS only \(grey cloud\)", final)
    assert re.search(r"MX\s+paisa\.example\.com\s+mail\.paisa\.example\.com\s+-\s+10", final)
    assert "Never Flexible" in final and "Full (strict)" in final
    assert "docs/selfhost/README.md in this folder" in final
    assert len(final.split("Press Enter")[0].strip().splitlines()) <= 36
    print(out)


def test_pty_name_still_accepted_and_numbers_for_other_choices(tmp_path):
    d = _dir(tmp_path)
    steps = [
        ("Public URL [", "https://paisa.example.com"),
        ("Your choice [5 = none]", "host"),
        ("Your choice [1 = nginx]", "4"),
        ("(orange cloud)? (yes/no) [no]", ""),
        ("Run the language model on this server? (yes/no)", "no"),
        ("OpenAI-compatible base URL", ""),
        ("API key", ""),
        ("Model name", "m"),
        ("Your choice [3 = none]", "2"),
        ("Mail domain [paisa.example.com]", "mail.example.com"),
        ("Your choice [2 = no]", ""),  # 6. Server email: the default, no
        ("Admin password", ""),
        ("Press Enter when this is done", ""),
    ]
    _pty_setup(d, steps)
    env = _env(d)
    assert env["PROXY_MODE"] == "host" and env["PROXY_SOFTWARE"] == "traefik"
    assert env["MAIL_DOMAIN"] == "mail.example.com" and env["MAIL_MX_HOST"] == ""
    assert env["MAIL_INBOUND_TOKEN"] != ""


def test_pty_bad_choice_asks_again(tmp_path):
    d = _dir(tmp_path)
    steps = [
        ("Public URL [", "https://paisa.example.com"),
        ("Your choice [5 = none]", "9"),
        ("Choose one of: caddy, host, docker, custom, none (or its number).", "1"),
        ("(orange cloud)? (yes/no) [no]", ""),
        ("Run the language model on this server? (yes/no)", "no"),
        ("OpenAI-compatible base URL", ""),
        ("API key", ""),
        ("Model name", "m"),
        ("Your choice [3 = none]", ""),
        ("Your choice [2 = no]", ""),  # 6. Server email: the default, no
        ("Admin password", ""),
        ("Press Enter when this is done", ""),
    ]
    _pty_setup(d, steps)
    assert _env(d)["PROXY_MODE"] == "caddy"


def test_noninteractive_names_unchanged_and_numbers_accepted(tmp_path):
    d = _dir(tmp_path, "a")
    assert _run_setup(d, PAISA_PROXY_MODE="docker", PAISA_PROXY_SOFTWARE="traefik", PAISA_DOCKER_ATTACHED="no",
                      PAISA_MAIL="cloudflare", **BASE).returncode == 0
    env = _env(d)
    assert env["PROXY_MODE"] == "docker" and env["PROXY_SOFTWARE"] == "traefik" and env["MAIL_INBOUND_TOKEN"] != ""
    d = _dir(tmp_path, "b")
    assert _run_setup(d, PAISA_PROXY_MODE="1", PAISA_MAIL="3", **BASE).returncode == 0
    assert _env(d)["PROXY_MODE"] == "caddy" and _env(d)["MAIL_DOMAIN"] == ""
    d = _dir(tmp_path, "c")
    bad = _run_setup(d, PAISA_PROXY_MODE="host", PAISA_PROXY_SOFTWARE="7", **BASE)
    assert bad.returncode != 0 and "Choose one of: nginx" in bad.stderr


# --- mail records and the final screen --------------------------------------------------


def test_mail_records_without_cloudflare_point_mx_at_the_app_host(tmp_path):
    d = _dir(tmp_path, "a")
    proc = _run_setup(d, PAISA_MAIL="local", PAISA_MAIL_DOMAIN="mail.example.com", PAISA_PROXY_MODE="caddy", **BASE)
    assert proc.returncode == 0, proc.stderr
    assert _env(d)["MAIL_MX_HOST"] == "paisa.example.com"
    assert re.search(r"MX\s+mail\.example\.com\s+paisa\.example\.com\s+-\s+10", proc.stdout)
    assert not re.search(r"^\s+A\s+mail\.", proc.stdout, re.M)
    assert "nc -vz paisa.example.com 25" in proc.stdout and "Open TCP port 25" in proc.stdout


def test_mail_records_with_cloudflare_use_a_grey_mail_host(tmp_path):
    (tmp_path / "cf.txt").write_text(CF_RANGES)
    d = _dir(tmp_path, "a")
    proc = _run_setup(d, PAISA_MAIL="local", PAISA_MAIL_DOMAIN="mail.example.com", PAISA_PROXY_MODE="caddy",
                      PAISA_CF_IPS_FILE=str(tmp_path / "cf.txt"), **{**BASE, "PAISA_CLOUDFLARE": "yes"})
    assert proc.returncode == 0, proc.stderr
    assert _env(d)["MAIL_MX_HOST"] == "mail.mail.example.com"
    assert re.search(r"A\s+mail\.mail\.example\.com\s+this server's public IP\s+DNS only \(grey cloud\)", proc.stdout)
    assert re.search(r"MX\s+mail\.example\.com\s+mail\.mail\.example\.com\s+-\s+10", proc.stdout)


def test_final_screen_without_cloudflare_has_no_ssl_step(tmp_path):
    d = _dir(tmp_path, "a")
    assert _run_setup(d, PAISA_MAIL="local", PAISA_PROXY_MODE="none", **BASE).returncode == 0
    out = _instructions(d)
    assert "Records and settings to create" in out and "Cloudflare SSL/TLS" not in out
    assert re.search(r"A\s+paisa\.example\.com\s+this server's public IP\s+-", out)
    assert re.search(r"MX\s+paisa\.example\.com\s+paisa\.example\.com\s+-\s+10", out)
    assert "docs/selfhost/README.md in this folder" in out


def test_docker_gateway_upstream_is_a_lan_ip_not_localhost(tmp_path):
    d = _dir(tmp_path, "a")
    path = f"{_fakebin(tmp_path)}:{os.environ['PATH']}"
    assert _run_setup(d, PAISA_PROXY_MODE="docker", PAISA_PROXY_SOFTWARE="npm", PAISA_DOCKER_ATTACHED="no",
                      PATH=path, **BASE).returncode == 0
    old = os.environ["PATH"]
    os.environ["PATH"] = path
    try:
        out = _instructions(d)
    finally:
        os.environ["PATH"] = old
    assert "Forward Hostname/IP 192.168.1.5, Forward Port 3426" in out


def test_unresolvable_name_says_which_record_to_create(tmp_path):
    _, proc = _detect(tmp_path, "exit 2", url="https://paisa.example.invalid")
    assert "does not resolve yet" in proc.stdout
    assert "Create an A record: name paisa.example.invalid, value: this server's public IP" in proc.stdout
    assert "Cloudflare accepts the full name" in proc.stdout and "@ for the domain itself" in proc.stdout


def _snippet(tmp_path, body, ips="192.168.1.5 10.0.0.2", **env_extra):
    script = (ROOT / "setup.sh").read_text().split('if [ "${PAISA_TEST_CLASSIFY:-0}"')[0]
    (tmp_path / "h.sh").write_text(script + "\n" + body + "\n")
    env = {"PATH": f"{_fakebin(tmp_path, ips)}:{os.environ['PATH']}", "HOME": str(tmp_path),
           "PAISA_NONINTERACTIVE": "1", **env_extra}
    outs = []
    for sh in ("sh", "dash"):
        outs.append(subprocess.run([sh, "h.sh"], cwd=tmp_path, env=env, capture_output=True, text=True).stdout)
    assert outs[0] == outs[1]
    return outs[0]


def test_lan_ips_skips_docker_and_loopback(tmp_path):
    assert _snippet(tmp_path, "lan_ips", ips="192.168.1.5 127.0.0.1 172.17.0.9 10.0.0.2").strip() == "192.168.1.5 10.0.0.2"


def test_pick_default_not_in_list_falls_back_to_the_last_option(tmp_path):
    assert _snippet(tmp_path, 'pick X bogus a b c; echo "$ANS"').strip() == "c"
    assert _snippet(tmp_path, 'pick X b a b c; echo "$ANS"').strip() == "b"


def test_pty_end_of_input_stops_with_a_clear_message(tmp_path):
    d = _dir(tmp_path)
    steps = [("Public URL [", "https://paisa.example.com"), ("Your choice [5 = none]", None)]
    out = _pty_setup(d, steps)
    assert "end of input" in out or "Could not read an answer" in out


def test_guide_urls_use_the_version_file_not_main(tmp_path):
    d = _dir(tmp_path)
    (d / "VERSION").write_text("v1.2.0\n")
    steps = [
        ("Public URL [", "https://paisa.example.com"),
        ("Your choice [5 = none]", "1"),
        ("(orange cloud)? (yes/no) [no]", ""),
        ("Run the language model on this server? (yes/no)", "no"),
        ("OpenAI-compatible base URL", ""),
        ("API key", ""),
        ("Model name", "m"),
        ("Your choice [3 = none]", ""),
        ("Your choice [2 = no]", ""),  # 6. Server email: the default, no
        ("Admin password", ""),
        ("Press Enter when this is done", ""),
    ]
    out = _pty_setup(d, steps)
    assert "/blob/v1.2.0/docs/selfhost/README.md" in out and "/blob/main/" not in out


def test_mail_host_is_smtp_when_mail_dot_domain_is_the_app_host(tmp_path):
    (tmp_path / "cf.txt").write_text(CF_RANGES)
    d = _dir(tmp_path, "a")
    proc = _run_setup(d, PAISA_MAIL="local", PAISA_MAIL_DOMAIN="example.com", PAISA_PROXY_MODE="caddy",
                      PAISA_CF_IPS_FILE=str(tmp_path / "cf.txt"),
                      **{**BASE, "PAISA_URL": "https://mail.example.com", "PAISA_CLOUDFLARE": "yes"})
    assert proc.returncode == 0, proc.stderr
    assert _env(d)["MAIL_MX_HOST"] == "smtp.example.com"
    assert re.search(r"A\s+smtp\.example\.com\s+this server's public IP\s+DNS only \(grey cloud\)", proc.stdout)
    assert re.search(r"MX\s+example\.com\s+smtp\.example\.com\s+-\s+10", proc.stdout)


def test_non_25_smtp_port_says_to_forward_25(tmp_path):
    d = _dir(tmp_path, "a")
    proc = _run_setup(d, PAISA_MAIL="local", PAISA_MAIL_SMTP_PORT="2526", PAISA_PROXY_MODE="caddy", **BASE)
    assert "Forward external TCP 25 to port 2526 on this server" in proc.stdout
    assert "nc -vz paisa.example.com 25" in proc.stdout
    assert "Forward external TCP 25" in _instructions(d)


def test_ports_and_ssl_step_per_mode(tmp_path):
    (tmp_path / "cf.txt").write_text(CF_RANGES)
    d = _dir(tmp_path, "a")
    assert _run_setup(d, PAISA_PROXY_MODE="host", PAISA_PROXY_SOFTWARE="nginx", **BASE).returncode == 0
    assert "80 and 443 (80 is needed for Let's Encrypt HTTP challenges)" in _instructions(d)
    d = _dir(tmp_path, "b")
    proc = _run_setup(d, PAISA_PROXY_MODE="none", PAISA_CF_IPS_FILE=str(tmp_path / "cf.txt"),
                      **{**BASE, "PAISA_CLOUDFLARE": "yes"})
    assert proc.returncode == 0
    out = _instructions(d)
    assert "Cloudflare SSL/TLS" not in out and "Cloudflare does not proxy port 3426" in proc.stdout
    assert "HTTPS needs a proxy" in proc.stdout or "an https:// URL needs a proxy" in proc.stdout


def test_scripts_parse():
    for sh in ("sh", "dash"):
        for f in ("setup.sh", "install.sh"):
            assert subprocess.run([sh, "-n", str(ROOT / f)]).returncode == 0


def test_docs_have_the_new_sections():
    readme = (ROOT / "docs/selfhost/README.md").read_text()
    assert "Before you run the installer" in readme and "DNS records" in readme
    assert "DNS > Records > Add record" in readme and "SSL/TLS > Overview" in readme
    mail = (ROOT / "docs/selfhost/mail-local.md").read_text()
    assert "grey" in mail and "mail.paisa.example.com" in mail
    proxy = (ROOT / "docs/selfhost/proxy-docker.md").read_text()
    assert "3426" in proxy and "Origin Certificate" in proxy and "through this server's port 3426" in proxy
