# NEXT_TASK.md — Release prep: single migration, drop upgrade compatibility, production docs

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first.

## Owner decision (2026-12-08)

**There are no live users or databases to preserve.** Everything that exists only so an older install or database keeps working is removed. The first public release starts from one clean migration. After this task, the owner pushes the repo to GitHub and runs the one-liner on a server. Everything they need must be in the repo's docs, with nothing left to ask the architect.

## Setup

Work in `.worktrees/release-prep` on branch `release-prep`, created from `main`.

- **Backend:** create the venv first: `cd backend && python3.12 -m venv .venv && .venv/bin/pip install -q -r requirements.txt -r requirements-dev.txt`. Then `.venv/bin/pytest -q` against `localhost:5432` (`paisa_test`). Before EVERY pytest invocation wait until `pgrep -f 'bin/[p]ytest'` is empty.
- **Frontend:** `npm ci && npm run build`, and `node frontend/scripts/test-mail-crypto.mjs`.
- **Docker:** only `docker compose config` with throwaway env files. Never `up`/`build`/`pull`/`run`. Never touch the running `paisa-*` containers or the real `.env`.
- **Scratch databases:** you may create and drop scratch databases on the standalone Postgres at `localhost:5432` (user and password as the tests use) to compare schemas. Drop them afterwards.
- **Dependencies:** no new dependencies.

## Rulings

- **R1. One migration.**
  - Replace every file in `backend/alembic/versions/` with a single initial revision (`0001_initial.py`, `down_revision = None`). It creates the complete current schema:
    - all tables, columns, defaults, constraints, indexes (including partial and descending ones) and enums;
    - the `component_net_amounts` view and any other views, functions or triggers the old chain created.
  - Write it as frozen DDL (explicit `op.create_table` and friends, or `op.execute` with SQL), not imports from `app.models`. Downgrade drops everything.
  - **Data migrations in the old chain** (backfills, income categories for existing users, dividend sort order, username backfill and similar): drop them. New users get everything from registration and bootstrap seeding. Check that the seeding code alone produces what those data migrations used to add.
  - **Proof of equivalence:**
    1. Migrate one scratch DB with the OLD chain (from `main`) to head.
    2. Migrate another scratch DB with the new single revision.
    3. Compare `pg_dump --schema-only --no-owner --no-privileges` of both. The output must be identical apart from the alembic version value and ordering noise. Normalise the dumps (sort statements) if needed.
    4. Also run `alembic check` on the new DB: no model drift.
    5. Put the comparison script under `backend/scripts/compare_schema.sh` and report the result. Delete the script before finishing if it would mislead later readers; otherwise keep it with a comment.
  - **Tests:** remove tests that only exercised old migrations or backfills, such as the Phase 11 migration backfill test and any "migration upgrade/downgrade from revision X" tests. Keep one test: upgrade from empty to head, then downgrade to base, then upgrade again, all on a scratch DB.
- **R2. Remove upgrade-compatibility code.** For each item, remove the code, its tests and its docs:
  - **Login by email.** The "`@` in identifier matches email" rule exists for pre-username users: login becomes username only. `email` stays an optional profile field.
  - **The `/auth/change-password` alias.** Only `/auth/change-credentials` remains. Make sure the frontend calls only the latter.
  - **Lazy mail-key generation at login** for users without keys, and `AddressOut.key_missing` with its frontend "log out and log in again" flow. Every user now gets a key at creation (register, admin create, bootstrap). Verify bootstrap creates the key. Keep the IndexedDB unlock prompt: a new browser still needs it.
  - **`PROXY_MODE=legacy`**, the compose `${PROXY_MODE-legacy}` and `${TRUSTED_PROXIES-172.28.0.1}` unset-vs-empty defaults, the backend "Proxy settings are missing" warning, the `nginx-real-ip.sh` legacy warning, and `setup.sh`'s legacy-`.env` path (forced questions, keep-existing-`PAISA_BIND` logic).
    - Compose defaults become plain `${PROXY_MODE:-none}` and `${TRUSTED_PROXIES:-}`, which `setup.sh` always writes explicitly.
    - The limiter's gateway skip stays for `none` and `caddy`.
  - **Usernames:** the username slug and dedupe helper (`app/auth/usernames.py`) if it exists only for the backfill. Keep any part used by validation.
  - **Anything else you find** whose comment says it is for older installs, existing users, old tokens or old `.env` files. List each one in the report. Do not remove security behaviour such as `token_version` checks.
- **R3. Small cleanups.**
  - Remove the obsolete `version: '3.8'` line from the compose files.
  - Remove the empty `backend/app/casino/` and `frontend/src/components/casino/` directories.
  - Fix the Admin page's create-user "Admin" checkbox so the box sits next to its label.
- **R4. Install path without a terminal.**
  - `install.sh | sh` must also work with `PAISA_NONINTERACTIVE=1` plus the `PAISA_*` answer variables, where there may be no `/dev/tty`. Hand off to `setup.sh` without redirecting from `/dev/tty` when non-interactive.
  - Test `install.sh` end to end with no Docker:
    - `PAISA_REPO` pointing at a local bare clone of the worktree (`file://…`);
    - `PAISA_DIR` set to a temp directory;
    - `PAISA_SKIP_UP=1`.
    - Assert the checkout and `.env`.
  - **`PAISA_REPO` and `PAISA_DEFAULT_REF`:** make the placeholder obvious and fail clearly. If `PAISA_REPO` still contains `OWNER`, `install.sh` stops with "Set PAISA_REPO in install.sh to your GitHub repository (see docs/selfhost/publishing.md)".
- **R5. Production docs: complete and self-contained.** Write `docs/selfhost/publishing.md`, for the owner, covering:
  - pushing to GitHub (public repo);
  - editing `PAISA_REPO` and `PAISA_DEFAULT_REF` in `install.sh`;
  - creating a release tag (`git tag v1.0.0 && git push --tags`);
  - the resulting one-liner, pinned to the tag;
  - and how to cut later releases.

  Then rewrite `docs/selfhost/README.md` as the single production guide, in order:
  1. **Server requirements:**
     - Linux with Docker Engine and Compose v2.17+;
     - RAM: 2 GB without the local LLM, 6 GB with it;
     - disk: about 5 GB with models;
     - ports: 80/443 for the bundled Caddy, or your proxy's; 25 for the mail receiver.
  2. **DNS:** an A/AAAA record for the app host; an MX record for the mail domain (DNS-only if on Cloudflare).
  3. **The one-liner,** and what each question means, linking the existing guides.
  4. **First login:** the admin password from the setup output or logs, the forced username and password change, creating users.
  5. **HTTPS requirement:** the Inbox needs HTTPS or localhost.
  6. **Connecting email:** link `mail-forwarding.md`.
  7. **Upgrading:** re-run `setup.sh`, option 3.
  8. **Backups:** link `backups.md`.
  9. **Troubleshooting:**
     - `docker compose ps` and `docker compose logs <service>`;
     - port 25 blocked;
     - the domain not resolving;
     - models still downloading;
     - a forgotten admin password (how to reset it from the CLI). Add `python -m app.auth.reset_admin <username>` or similar if no such path exists: it sets a random temporary password printed once, with forced change. Document that it creates new mail keys, so old mail becomes unreadable.

  Update the main `README.md` to point there. Remove any doc text about upgrading old installs or legacy `.env` files.
- **R6. Tests.** The full suite is green, the node crypto tests pass, `npm run build` is clean, `sh -n` and `dash -n` pass on all scripts, and `docker compose config` is valid for the profiles none, caddy, llm and mail.

## Out of scope

- Casino (Phase 13).
- New features.

## Done when

- R1–R6 are done.
- Report:
  - the schema comparison result;
  - the files removed and changed;
  - every compatibility item removed;
  - test summary lines;
  - deviations.
