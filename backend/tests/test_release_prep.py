"""Release prep: the single migration, the reset-admin CLI and the one-line installer."""

import os
import pathlib
import subprocess
import sys

import asyncpg
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.auth import reset_admin
from app.auth import service as auth_service
from tests.conftest import TEST_DATABASE_URL
from tests.test_phase_11 import USER_PW, bearer, login, make_user

BACKEND = pathlib.Path(__file__).parent.parent
ROOT = BACKEND.parent
SCRATCH_DB = "paisa_migration_scratch"


# --- migrations ----------------------------------------------------------------------------


async def _admin_connect(database: str):
    url = make_url(TEST_DATABASE_URL)
    return await asyncpg.connect(
        host=url.host, port=url.port, user=url.username, password=url.password, database=database
    )


async def _scratch_db(create: bool) -> str:
    conn = await _admin_connect("postgres")
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}"')
        if create:
            await conn.execute(f'CREATE DATABASE "{SCRATCH_DB}"')
    finally:
        await conn.close()
    return make_url(TEST_DATABASE_URL).set(database=SCRATCH_DB).render_as_string(hide_password=False)


def _alembic(db_url: str, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": db_url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=BACKEND, env=env, capture_output=True, text=True
    )


async def test_migrations_upgrade_downgrade_and_upgrade_again():
    versions = sorted(p.name for p in (BACKEND / "alembic" / "versions").glob("*.py"))
    assert versions == ["0001_initial.py", "0002_user_setup_completed.py", "0003_receipt_needs_password.py", "0004_inbox_transport_tls.py", "0005_statement_imports.py", "0006_statement_pdf.py", "0007_mail_imports.py", "0008_ai_task_model.py", "0009_transaction_evidence.py", "0010_receipt_evidence.py", "0011_internal_transfers.py", "0012_fixed_deposits.py", "0013_defaults_and_budget_marker.py", "0014_user_theme.py", "0015_fd_number_hash.py", "0016_statement_batches.py", "0017_account_other_last_fours.py", "0018_trusted_senders.py", "0019_account_client_id.py", "0020_cash_kept.py", "0021_icons_category_source.py", "0022_task_mail_import.py", "0023_account_senders.py", "0024_account_sender_group_key.py", "0025_holding_trades.py", "0026_access_requests.py", "0027_password_links_devices.py", "0028_passkeys.py"]
    db_url = await _scratch_db(create=True)
    try:
        for args in (("upgrade", "head"), ("check",), ("downgrade", "base")):
            proc = _alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
        # After a full downgrade nothing of ours is left behind (enum types included).
        conn = await _admin_connect(SCRATCH_DB)
        try:
            enums = await conn.fetch(
                "SELECT typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
                "WHERE n.nspname = 'public' AND t.typtype = 'e'"
            )
            tables = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            views = await conn.fetch("SELECT viewname FROM pg_views WHERE schemaname = 'public'")
        finally:
            await conn.close()
        assert enums == [] and views == [] and [r["tablename"] for r in tables] == ["alembic_version"]
        proc = _alembic(db_url, "upgrade", "head")
        assert proc.returncode == 0, proc.stdout + proc.stderr
    finally:
        await _scratch_db(create=False)


# --- reset_admin CLI -------------------------------------------------------------------------


async def test_reset_password_gives_a_one_time_password_and_forces_change(test_engine, client, session, capsys):
    user = await make_user(session, "forgetful", password=USER_PW, is_admin=True)
    old_key = user.mail_key_id
    old_token = (await login(client, "forgetful", USER_PW))["access_token"]
    maker = async_sessionmaker(test_engine, expire_on_commit=False)

    assert await reset_admin.run("  Forgetful ", maker) == 0
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if ln.startswith("Temporary password for forgetful: "))
    temp = line.rsplit(": ", 1)[1]
    assert len(temp) == 20

    assert (await client.get("/auth/me", headers=bearer(old_token))).status_code == 401  # sessions ended
    assert (await client.post("/auth/login", json={"username": "forgetful", "password": USER_PW})).status_code == 401
    data = await login(client, "forgetful", temp)
    assert data["user"]["must_change_password"] is True
    assert (await client.get("/accounts", headers=bearer(data["access_token"]))).status_code == 403
    async with maker() as s:
        fresh = await auth_service.get_user_by_username(s, "forgetful")
        assert fresh.mail_key_id is not None and fresh.mail_key_id != old_key  # new mail key


async def test_reset_password_unknown_user_fails_without_output(test_engine, capsys, caplog):
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    assert await reset_admin.run("nobody", maker) == 1
    assert "Temporary password" not in capsys.readouterr().out
    assert "nobody" in caplog.text


# --- install.sh ------------------------------------------------------------------------------


def _run_install(tmp_path, **env):
    base = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PAISA_ALLOW_ROOT": "1"}
    return subprocess.run(
        ["sh", str(ROOT / "install.sh")],
        cwd=tmp_path, env={**base, **env}, capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )


def test_install_sh_refuses_the_owner_placeholder(tmp_path):
    proc = _run_install(
        tmp_path, PAISA_REPO="https://github.com/OWNER/paisa.git", PAISA_DIR=str(tmp_path / "x"), PAISA_NONINTERACTIVE="1"
    )
    assert proc.returncode == 1
    assert "Set PAISA_REPO in install.sh to your GitHub repository (see docs/selfhost/publishing.md)" in proc.stderr
    assert not (tmp_path / "x").exists()
