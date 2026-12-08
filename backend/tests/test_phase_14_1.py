"""Phase 14.1: prebuilt images, the deploy bundle, install.sh from a bundle, port 3426."""

import hashlib
import os
import re
import pathlib
import shutil
import subprocess
import tarfile

import pytest
import yaml

ROOT = pathlib.Path(__file__).parent.parent.parent
SCRIPTS = ["install.sh", "setup.sh", "nginx-real-ip.sh", "scripts/make-deploy-bundle.sh"]
BASE_ENV = {"PAISA_ALLOW_ROOT": "1"}
ANSWERS = {
    "PAISA_NONINTERACTIVE": "1",
    "PAISA_SKIP_UP": "1",
    "PAISA_URL": "https://paisa.example.com",
    "PAISA_PROXY_MODE": "none",
    "PAISA_LLM": "local",
}


def _make_bundle(tmp_path, tag, name="bundle"):
    out = tmp_path / name
    proc = subprocess.run(
        ["sh", str(ROOT / "scripts" / "make-deploy-bundle.sh"), tag, str(out)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return out


def _run_install(tmp_path, bundle, **env):
    full = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), **BASE_ENV}
    if bundle is not None:
        full["PAISA_BUNDLE_URL"] = f"file://{bundle / 'paisa-deploy.tar.gz'}"
    full.update(env)
    return subprocess.run(
        ["sh", str(ROOT / "install.sh")], cwd=tmp_path, env=full, capture_output=True, text=True,
        stdin=subprocess.DEVNULL,
    )


def _env_file(d):
    out = {}
    for line in (d / ".env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k] = v
    return out


# --- bundle script ---------------------------------------------------------------------------


def test_bundle_has_the_expected_entries_and_checksum(tmp_path):
    out = _make_bundle(tmp_path, "v1.2.0")
    tarball = out / "paisa-deploy.tar.gz"
    with tarfile.open(tarball) as tf:
        members = tf.getmembers()
        names = [m.name for m in members]
        for want in ("docker-compose.yml", "docker-compose.gpu.yml", "setup.sh", "nginx-real-ip.sh",
                     "Caddyfile", ".env.example", "VERSION", "docs/selfhost/README.md"):
            assert f"paisa/{want}" in names, want
        assert all(n == "paisa" or n.startswith("paisa/") for n in names)
        assert names == sorted(names)
        by = {m.name: m for m in members}
        assert by["paisa/setup.sh"].mode & 0o777 == 0o755
        assert all(m.uid == 0 and m.gid == 0 and not m.uname and not m.gname for m in members)
        assert tf.extractfile("paisa/VERSION").read().decode().strip() == "v1.2.0"
        assert not any(n.endswith("/.env") for n in names)
    line = (out / "paisa-deploy.tar.gz.sha256").read_text().split()
    assert line == [hashlib.sha256(tarball.read_bytes()).hexdigest(), "paisa-deploy.tar.gz"]


def test_bundle_is_reproducible(tmp_path):
    a = _make_bundle(tmp_path, "v1.2.0", "a")
    b = _make_bundle(tmp_path, "v1.2.0", "b")
    assert (a / "paisa-deploy.tar.gz.sha256").read_text() == (b / "paisa-deploy.tar.gz.sha256").read_text()


def test_bundle_script_rejects_a_bad_tag(tmp_path):
    proc = subprocess.run(["sh", str(ROOT / "scripts" / "make-deploy-bundle.sh"), "main", str(tmp_path / "o")],
                          capture_output=True, text=True)
    assert proc.returncode == 2 and "v1.2.0" in proc.stderr


# --- install.sh ------------------------------------------------------------------------------


def test_install_from_a_bundle_end_to_end(tmp_path):
    bundle = _make_bundle(tmp_path, "v1.2.0")
    target = tmp_path / "install"
    proc = _run_install(tmp_path, bundle, PAISA_DIR=str(target), PAISA_REF="v1.2.0", **ANSWERS)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (target / "setup.sh").is_file() and (target / "docker-compose.yml").is_file()
    assert not (target / ".git").exists()
    assert (target / "docs" / "selfhost" / "README.md").is_file()
    env = _env_file(target)
    assert env["PAISA_VERSION"] == "v1.2.0" and env["PAISA_PORT"] == "3426"
    assert env["PROXY_MODE"] == "none" and env["POSTGRES_PASSWORD"] and env["JWT_SECRET"]
    assert "PAISA_SKIP_UP=1: not starting Docker." in proc.stdout
    assert "/blob/v1.2.0/docs/selfhost/" in proc.stdout


def test_install_uses_the_default_ref_when_none_is_given(tmp_path):
    default = [l for l in (ROOT / "install.sh").read_text().splitlines() if l.startswith("PAISA_DEFAULT_REF=")][0]
    m = re.fullmatch(r'PAISA_DEFAULT_REF="(v\d+\.\d+\.\d+)"', default)
    assert m, default
    bundle = _make_bundle(tmp_path, m.group(1))
    proc = _run_install(tmp_path, bundle, PAISA_DIR=str(tmp_path / "i"), **ANSWERS)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_install_aborts_on_a_tampered_bundle_before_unpacking(tmp_path):
    bundle = _make_bundle(tmp_path, "v1.2.0")
    (bundle / "paisa-deploy.tar.gz").write_bytes((bundle / "paisa-deploy.tar.gz").read_bytes() + b"x")
    target = tmp_path / "install"
    proc = _run_install(tmp_path, bundle, PAISA_DIR=str(target), **ANSWERS)
    assert proc.returncode != 0
    assert "Checksum mismatch" in proc.stderr
    assert not target.exists()


def test_install_refuses_a_branch_ref(tmp_path):
    bundle = _make_bundle(tmp_path, "v1.2.0")
    target = tmp_path / "install"
    proc = _run_install(tmp_path, bundle, PAISA_DIR=str(target), PAISA_REF="main", **ANSWERS)
    assert proc.returncode == 1
    assert "not a release tag" in proc.stderr and "clone the repository" in proc.stderr
    assert not target.exists()


def test_install_refuses_a_foreign_non_empty_folder(tmp_path):
    bundle = _make_bundle(tmp_path, "v1.2.0")
    target = tmp_path / "install"
    target.mkdir()
    (target / "mine.txt").write_text("keep")
    proc = _run_install(tmp_path, bundle, PAISA_DIR=str(target), **ANSWERS)
    assert proc.returncode == 1 and "not a Paisa install" in proc.stderr
    assert not (target / "setup.sh").exists()


def test_install_over_an_existing_install_changes_nothing(tmp_path):
    bundle = _make_bundle(tmp_path, "v1.2.0")
    target = tmp_path / "install"
    assert _run_install(tmp_path, bundle, PAISA_DIR=str(target), **ANSWERS).returncode == 0
    env_before = (target / ".env").read_bytes()
    (target / "docker-compose.yml").write_text("# stale\n")
    proc = _run_install(tmp_path, bundle, PAISA_DIR=str(target), **ANSWERS)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (target / ".env").read_bytes() == env_before
    assert (target / "docker-compose.yml").read_text() == "# stale\n"
    assert "choose option 3" in proc.stdout


def _crafted_bundle(tmp_path, name, extra):
    """A bundle with a good paisa/ tree plus one extra tar entry made by `extra(tarfile)`."""
    import io

    out = tmp_path / name
    out.mkdir()
    tarball = out / "paisa-deploy.tar.gz"
    with tarfile.open(tarball, "w:gz") as tf:
        for fname, data in (("setup.sh", b"#!/bin/sh\n"), ("docker-compose.yml", b"services: {}\n"), ("VERSION", b"v1.2.0\n")):
            info = tarfile.TarInfo(f"paisa/{fname}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        extra(tf)
    (out / "paisa-deploy.tar.gz.sha256").write_text(f"{hashlib.sha256(tarball.read_bytes()).hexdigest()}  paisa-deploy.tar.gz\n")
    return out


def _symlink(tf):
    info = tarfile.TarInfo("paisa/evil")
    info.type = tarfile.SYMTYPE
    info.linkname = "/etc/passwd"
    tf.addfile(info)


def _hardlink(tf):
    info = tarfile.TarInfo("paisa/evil")
    info.type = tarfile.LNKTYPE
    info.linkname = "paisa/setup.sh"
    tf.addfile(info)


def _outside(tf):
    info = tarfile.TarInfo("elsewhere/file")
    tf.addfile(info)


def _dotdot(tf):
    info = tarfile.TarInfo("paisa/../escape")
    tf.addfile(info)


@pytest.mark.parametrize("extra", [_symlink, _hardlink, _outside, _dotdot])
def test_install_rejects_a_crafted_bundle(tmp_path, extra):
    bundle = _crafted_bundle(tmp_path, "evil", extra)
    target = tmp_path / "install"
    proc = _run_install(tmp_path, bundle, PAISA_DIR=str(target), **ANSWERS)
    assert proc.returncode != 0
    assert "Nothing was installed" in proc.stderr
    assert not target.exists()
    assert not (tmp_path / "escape").exists()


def test_setup_refuses_to_start_without_a_version(tmp_path):
    for name in ("setup.sh", "nginx-real-ip.sh", ".env.example"):
        shutil.copy(ROOT / name, tmp_path / name)
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "docker").write_text("#!/bin/sh\ncase $1 in compose) echo 2.30.0 ;; esac\nexit 0\n")
    (fake / "docker").chmod(0o755)
    env = {"PATH": f"{fake}:{os.environ['PATH']}", "HOME": str(tmp_path), **ANSWERS}
    env.pop("PAISA_SKIP_UP")
    proc = subprocess.run(["sh", "setup.sh"], cwd=tmp_path, env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    assert proc.returncode != 0
    assert "PAISA_VERSION is not set (no VERSION file)" in proc.stderr


def test_install_refuses_the_owner_placeholder_and_missing_checksum(tmp_path):
    proc = _run_install(tmp_path, None, PAISA_REPO="https://github.com/OWNER/dhan.git", PAISA_DIR=str(tmp_path / "x"))
    assert proc.returncode == 1 and "Set PAISA_REPO in install.sh" in proc.stderr
    bundle = _make_bundle(tmp_path, "v1.2.0")
    (bundle / "paisa-deploy.tar.gz.sha256").unlink()
    proc = _run_install(tmp_path, bundle, PAISA_DIR=str(tmp_path / "y"), **ANSWERS)
    assert proc.returncode != 0 and not (tmp_path / "y").exists()


# --- setup.sh update -------------------------------------------------------------------------


def test_update_replaces_files_keeps_env_and_sets_the_version(tmp_path):
    old = _make_bundle(tmp_path, "v1.2.0", "old")
    target = tmp_path / "install"
    assert _run_install(tmp_path, old, PAISA_DIR=str(target), **ANSWERS).returncode == 0
    (target / "data").mkdir()
    (target / "data" / "keep.txt").write_text("keep")
    (target / "docker-compose.yml").write_text("# stale\n")
    secret_before = _env_file(target)["JWT_SECRET"]
    new = _make_bundle(tmp_path, "v1.3.0", "new")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), **BASE_ENV, **ANSWERS,
           "PAISA_BUNDLE_URL": f"file://{new / 'paisa-deploy.tar.gz'}",
           "PAISA_ACTION": "update", "PAISA_REF": "v1.3.0"}
    proc = subprocess.run(["sh", "setup.sh"], cwd=target, env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "services:" in (target / "docker-compose.yml").read_text()
    assert (target / "VERSION").read_text().strip() == "v1.3.0"
    after = _env_file(target)
    assert after["PAISA_VERSION"] == "v1.3.0" and after["JWT_SECRET"] == secret_before
    assert (target / "data" / "keep.txt").read_text() == "keep"
    assert os.access(target / "setup.sh", os.X_OK)


def test_update_with_a_tampered_bundle_changes_nothing(tmp_path):
    old = _make_bundle(tmp_path, "v1.2.0", "old")
    target = tmp_path / "install"
    assert _run_install(tmp_path, old, PAISA_DIR=str(target), **ANSWERS).returncode == 0
    new = _make_bundle(tmp_path, "v1.3.0", "new")
    (new / "paisa-deploy.tar.gz.sha256").write_text("0" * 64 + "  paisa-deploy.tar.gz\n")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), **BASE_ENV, **ANSWERS,
           "PAISA_BUNDLE_URL": f"file://{new / 'paisa-deploy.tar.gz'}",
           "PAISA_ACTION": "update", "PAISA_REF": "v1.3.0"}
    proc = subprocess.run(["sh", "setup.sh"], cwd=target, env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    assert proc.returncode != 0 and "Checksum mismatch" in proc.stderr
    assert (target / "VERSION").read_text().strip() == "v1.2.0"
    assert _env_file(target)["PAISA_VERSION"] == "v1.2.0"


def test_update_rejects_a_branch_name(tmp_path):
    old = _make_bundle(tmp_path, "v1.2.0")
    target = tmp_path / "install"
    assert _run_install(tmp_path, old, PAISA_DIR=str(target), **ANSWERS).returncode == 0
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), **BASE_ENV, **ANSWERS,
           "PAISA_ACTION": "update", "PAISA_REF": "main"}
    proc = subprocess.run(["sh", "setup.sh"], cwd=target, env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    assert proc.returncode != 0 and "Invalid release tag" in proc.stderr


# --- compose ---------------------------------------------------------------------------------

DOCKER = shutil.which("docker")


def _compose_config(tmp_path, *files, **env):
    cmd = ["docker", "compose", "--project-directory", str(ROOT)]
    for f in files:
        cmd += ["-f", str(ROOT / f)]
    # An empty env file, so a developer's own .env next to the compose files is never read.
    (tmp_path / "empty.env").write_text("")
    cmd += ["--env-file", str(tmp_path / "empty.env"), "--profile", "mail", "config", "--format", "json"]
    full = {k: v for k, v in os.environ.items() if k not in ("HUGGING_FACE_TOKEN", "PAISA_VERSION")}
    full.update(env)
    return subprocess.run(cmd, cwd=tmp_path, env=full, capture_output=True, text=True)


@pytest.mark.skipif(DOCKER is None, reason="docker CLI not installed")
def test_production_compose_uses_ghcr_images_and_port_3426(tmp_path):
    import json

    proc = _compose_config(tmp_path, "docker-compose.yml", PAISA_VERSION="v1.2.0")
    assert proc.returncode == 0, proc.stderr
    svc = json.loads(proc.stdout)["services"]
    for name, image in (("backend", "dhan-backend"), ("ai-worker", "dhan-backend"), ("mail", "dhan-backend"),
                        ("frontend", "dhan-frontend")):
        assert svc[name]["image"] == f"ghcr.io/adarshb2000/{image}:v1.2.0"
        assert "build" not in svc[name]
    port = svc["frontend"]["ports"][0]
    assert port["published"] == "3426" and port["target"] == 3000
    assert svc["backend"]["environment"]["CORS_ORIGINS"] == "http://localhost:3426"
    prefixed = _compose_config(tmp_path, "docker-compose.yml", PAISA_VERSION="v9", PAISA_IMAGE_PREFIX="ghcr.io/me/dhan")
    assert json.loads(prefixed.stdout)["services"]["frontend"]["image"] == "ghcr.io/me/dhan-frontend:v9"


@pytest.mark.skipif(DOCKER is None, reason="docker CLI not installed")
def test_production_compose_fails_clearly_without_a_version(tmp_path):
    proc = _compose_config(tmp_path, "docker-compose.yml")
    assert proc.returncode != 0
    assert "PAISA_VERSION is not set; run ./setup.sh" in proc.stderr


@pytest.mark.skipif(DOCKER is None, reason="docker CLI not installed")
def test_dev_compose_builds_locally_tagged_images(tmp_path):
    import json

    proc = _compose_config(tmp_path, "docker-compose.yml", "docker-compose.dev.yml", PAISA_VERSION="dev")
    assert proc.returncode == 0, proc.stderr
    svc = json.loads(proc.stdout)["services"]
    for name in ("backend", "ai-worker", "mail", "frontend"):
        assert "build" in svc[name], name
        assert svc[name]["image"].startswith("paisa-local/") and "ghcr.io" not in svc[name]["image"]
    assert svc["frontend"]["build"]["target"] == "dev"
    assert svc["frontend"]["build"]["dockerfile"] == "frontend/Dockerfile"


def test_image_source_labels_and_no_host_port_3000():
    for f in ("backend/Dockerfile", "frontend/Dockerfile"):
        assert 'LABEL org.opencontainers.image.source="https://github.com/Adarshb2000/dhan"' in (ROOT / f).read_text()
    for f in ("docker-compose.yml", ".env.example", "setup.sh", "install.sh", "README.md"):
        text = (ROOT / f).read_text()
        assert "localhost:3000" not in text and "0.0.0.0}:3000:3000" not in text, f
    for f in (ROOT / "docs" / "selfhost").glob("*.md"):
        assert "localhost:3000" not in f.read_text() and "127.0.0.1:3000" not in f.read_text(), f.name


# --- scripts and workflow --------------------------------------------------------------------


@pytest.mark.parametrize("script", SCRIPTS)
def test_scripts_parse_with_sh_and_dash(script):
    path = str(ROOT / script)
    assert subprocess.run(["sh", "-n", path], capture_output=True).returncode == 0
    dash = shutil.which("dash")
    if dash:
        assert subprocess.run([dash, "-n", path], capture_output=True).returncode == 0


def test_release_workflow_shape():
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text())
    on = wf.get("on", wf.get(True))
    assert on == {"push": {"tags": ["v*"]}}
    assert wf["permissions"] == {"contents": "write", "packages": "write"}
    images = wf["jobs"]["images"]
    matrix = images["strategy"]["matrix"]
    assert [i["name"] for i in matrix["image"]] == ["backend", "frontend"]
    assert {p["runner"] for p in matrix["platform"]} == {"ubuntu-24.04", "ubuntu-24.04-arm"}
    assert wf["jobs"]["merge"]["needs"] == "images"
    assert wf["jobs"]["bundle"]["needs"] == "merge"
    steps = " ".join(s.get("run", "") for s in wf["jobs"]["merge"]["steps"])
    assert "imagetools create" in steps and ":latest" in steps
    assert "gh release upload" in wf["jobs"]["bundle"]["steps"][-1]["run"]
    assert not any(s.get("uses", "").startswith("docker/setup-qemu") for s in images["steps"])
    uses = [s["uses"] for job in wf["jobs"].values() for s in job["steps"] if "uses" in s]
    assert uses
    for u in uses:
        _, _, ref = u.partition("@")
        assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), u
    build = [s for s in images["steps"] if s.get("uses", "").startswith("docker/build-push-action")][0]
    assert "push-by-digest=true" in build["with"]["outputs"] and "name-canonical=true" in build["with"]["outputs"]
    assert build["with"]["cache-from"].startswith("type=gha,scope=")
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert "adarshb2000" not in text.lower()
