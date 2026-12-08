# NEXT_TASK.md — Phase 11: Admin and user management for self-hosting

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first, then `backend/app/auth/`, `backend/app/dependencies.py`, `frontend/src/context/AuthContext.jsx`, `frontend/src/App.jsx`.

## Setup

Work in `.worktrees/phase-11` on branch `phase-11`, created from `main` with `git worktree add .worktrees/phase-11 -b phase-11 main`.

- **Backend:** create the venv first: `cd backend && python3.12 -m venv .venv && .venv/bin/pip install -q -r requirements.txt -r requirements-dev.txt`. Then `.venv/bin/pytest -q` against `localhost:5432` (`paisa_test`). Before EVERY pytest invocation wait until `pgrep -f 'bin/[p]ytest'` is empty.
- **Frontend:** `npm ci && npm run build`.
- **Docker:** do not run Docker.
- **Dependencies:** no new runtime dependencies.

## Owner decisions (2026-12-08)

- Paisa is self-hosted. One admin. No public sign-up for now (it may be opened later, so keep it behind a flag).
- On first start an admin account exists. The admin must change its username and password before using the app.
- Only the admin creates users.
- Login is by username.
- The admin is also a normal user with their own money data.
- Phase 12 (mail receiver, encrypted Inbox, per-user key pairs) builds on this. A password reset will then create new keys. Do **not** build any of Phase 12 now, but keep password set and reset in one service function so Phase 12 can hook into it.

## Rulings

- **U1. Schema** (one migration, frozen SQL style like earlier migrations):
  - **New `users` columns:**
    - `username`: String(32), NOT NULL, unique. Stored lowercase, validated by `^[a-z0-9][a-z0-9._-]{2,31}$`.
    - `is_admin`: Boolean, NOT NULL, default false.
    - `must_change_password`: Boolean, NOT NULL, default false.
    - `token_version`: Integer, NOT NULL, default 0.
    - `disabled_at`: timestamptz, nullable.
  - `email` becomes nullable; it stays unique when present.
  - **Backfill for existing rows:**
    - `username` = the email local part, slugified to the pattern above.
    - Pad short names to 3 characters with `-user` as needed.
    - Deduplicate with `-2`, `-3`… suffixes.
  - The oldest user by `created_at` gets `is_admin = true`.
  - Downgrade drops the columns and restores email NOT NULL (it fails if a NULL email exists; that is acceptable, so say so in a comment).
- **U2. First admin (bootstrap).**
  - **Module:** `app/auth/bootstrap.py`, runnable as `python -m app.auth.bootstrap`.
  - **When it creates the admin:** only when the `users` table is empty, under a Postgres advisory lock. It creates username `admin`, name `Admin`, `is_admin = true`, `must_change_password = true`, and seeds the defaults like registration does.
  - **Password:** `ADMIN_PASSWORD` from the env if set (length 8 or more, otherwise log an error and exit non-zero). Otherwise a random 20-character `secrets.token_urlsafe` value.
  - **Log output:** print a clear banner to stdout:
    - username `admin`;
    - the generated password, only when it was generated;
    - a line saying it must be changed at first login.
    - Never log `ADMIN_PASSWORD` when it came from the env; say "password from ADMIN_PASSWORD".
  - If users already exist, it does nothing and exits 0.
  - The backend compose command becomes `alembic upgrade head && python -m app.auth.bootstrap && exec uvicorn …`.
- **U3. Tokens and the current user.**
  - **The JWT** carries `ver` = `token_version`.
  - **`get_current_user` rejects with 401:**
    - when `ver` does not match;
    - when `disabled_at` is set;
    - when `ver` is missing (old tokens become invalid; that is acceptable).
  - **New dependency `get_active_user`:** like `get_current_user`, but it returns 403 `{"detail": "password_change_required"}` when `must_change_password` is true.
    - Every router except auth uses `get_active_user`. Do this in one place where possible, e.g. a router-level dependency in `main.py` or by swapping the dependency.
    - These endpoints stay reachable with `must_change_password`: `/auth/me` (GET only), `/auth/change-credentials`, `/auth/config`.
  - **New dependency `get_admin_user`:** an active user with `is_admin`, else 403.
- **U4. Auth API.**
  - `GET /auth/config` (public): returns `{allow_signup: bool}`.
  - **`POST /auth/login`:** body `{username, password}`.
    - A value containing `@` matches `email` instead, so existing users can still sign in.
    - Disabled users get the same 401 as a wrong password.
    - **Rate limit:** at most 10 failed attempts per (client IP, lowercased identifier) in 15 minutes, then 429 with `Retry-After`. The limit is in-memory and per process; document that. Reuse the pattern of the existing limiter in `app/investments/` if it fits; otherwise a small helper in `app/auth/ratelimit.py`.
  - **`POST /auth/register`:** 403 "Sign-up is disabled" unless `settings.allow_signup` (env `ALLOW_SIGNUP`, default false).
    - Body: `username` required, `email` optional, plus the existing fields.
    - Tests: `conftest.py` turns `allow_signup` on for the existing fixtures (monkeypatch the settings object), and the existing tests keep using register. One test covers the 403 with it off.
  - **`POST /auth/change-credentials`:** replaces `/auth/change-password`; keep the old path as an alias of the same handler.
    - Body: `{current_password, new_password, new_username?}`.
    - `new_password` must be 8 or more characters and differ from the current one.
    - **When `must_change_password` is true and the user is the bootstrap `admin`:** `new_username` is required and must not be `admin`. This makes the admin change both the username and the password.
    - On success:
      - set the hash;
      - clear `must_change_password`;
      - increment `token_version`;
      - return a new `TokenOut`, so the caller stays signed in and every other session ends.
    - A username already taken gives 409.
  - `UserOut` adds `username`, `is_admin` and `must_change_password`; `email` becomes optional.
  - **One service function** `set_password(session, user, new_password, *, must_change: bool)` does the hash, flag and `token_version` work. Change-credentials and admin reset both call it (the Phase 12 hook).
- **U5. Admin API** (`app/admin/`, prefix `/admin/users`, all `get_admin_user`).
  - **`GET /`:** list users: `id`, `username`, `name`, `email`, `is_admin`, `disabled`, `must_change_password`, `created_at`.
  - **`POST /`:** create a user.
    - Body: `{username, name, password, email?, is_admin?, default_currency?, date_of_birth?}`.
    - Seeds defaults and sets `must_change_password = true`.
    - 409 on a duplicate username or email.
  - **`PATCH /{id}`:** body `{is_admin?, disabled?, name?}`. Disabling sets `disabled_at` and increments `token_version`; enabling clears `disabled_at`.
  - **`POST /{id}/reset-password`:** body `{password}`. Calls `set_password(..., must_change=True)`.
  - **`DELETE /{id}`:** body `{confirm_username}` must equal the username, else 422. It deletes the user, and the existing cascade removes all their data.
  - **Guards:** 409 when the action would leave zero active admins: demoting, disabling or deleting the last active admin, including yourself. An admin may not disable or delete themselves at all (409).
- **U6. Frontend.**
  - **Login:** a username field (label "Username", `autoComplete="username"`). Show the "Create account" link and the `/register` route only when `GET /auth/config` says sign-up is allowed; otherwise `/register` redirects to `/login`.
  - **Register:** add a username field.
  - **Forced change:** when the user has `must_change_password`, every protected route redirects to a new page `pages/ChangeCredentials.jsx`, with no nav.
    - Fields: current password, new password, confirm, and a new username field (required for the bootstrap admin, otherwise hidden).
    - On success, store the new token and go to `/`.
    - Also handle a 403 `password_change_required` from any API call by setting the flag and redirecting.
  - **Settings:** show the username (instead of email) and use the change-credentials endpoint for password changes (store the returned token).
  - **More** shows the username.
  - **Admin page `pages/AdminUsers.jsx` at `/admin/users`:** linked from More only when `is_admin`. It provides:
    - a user list;
    - a create form (temporary password with a "Generate" button that fills a random 16-char value and shows it so the admin can pass it on);
    - make or remove admin, disable or enable, reset password (same generate helper);
    - delete, with a type-the-username confirm in the page (no `window.confirm`).
  - Vanilla CSS only, existing design tokens, and it must work at 360px width.
- **U7. Production compose and setup.**
  - **`docker-compose.yml` becomes the production file:**
    - remove `--reload` and the `./backend:/app` bind mounts from `backend` and `ai-worker`;
    - add `ALLOW_SIGNUP` and `ADMIN_PASSWORD` to the backend environment.
    - Move the bind mounts and `--reload` into `docker-compose.dev.yml` (override `command` and `volumes` for `backend` and `ai-worker`).
    - Make sure the backend image contains the alembic files and the app, since it no longer relies on the mount. Check the Dockerfile `COPY`.
  - **`.env.example`:** add `ALLOW_SIGNUP=false` and `ADMIN_PASSWORD=` with comments.
  - **New `setup.sh`** at the repo root (POSIX `sh`, executable):
    - **If `.env` does not exist:** copy `.env.example`, then fill in:
      - `JWT_SECRET` (random 48 bytes, hex);
      - `SECRETS_KEY` (Fernet key from `openssl rand -base64 32 | tr '+/' '-_'`);
      - `POSTGRES_PASSWORD` (random), with `DATABASE_URL` updated to match.
      - It also asks: "Public URL of this server (e.g. https://paisa.example.com), blank for http://localhost:3000", and writes `CORS_ORIGINS`.
      - It asks: "Admin password (blank = random, shown in the backend logs)", and writes `ADMIN_PASSWORD` when given. Read it with `stty -echo`.
    - **If `.env` exists:** only fill keys that are empty or still hold the example placeholder (`your-super-secret-jwt-key-change-in-production`). Never change `POSTGRES_PASSWORD` or `DATABASE_URL` of an existing `.env` (the DB volume already uses them).
    - It never prints secret values.
    - At the end it prints the next command, `docker compose up -d --build`, and how to see the admin password (`docker compose logs backend | grep -A3 "paisa admin"`).
    - Leave a clearly marked spot (a comment) where Phase 12 will add the mail question.
  - **README:** a "Self-hosting" section covering:
    - `./setup.sh`, then compose up;
    - first login and the forced change;
    - the admin creates users;
    - keep `.env` (it holds `SECRETS_KEY`) out of DB backups;
    - put HTTPS in front with a reverse proxy (one short Caddy example);
    - the dev command with `docker-compose.dev.yml`.
- **U8. Tests** (`tests/test_phase_11.py`, plus fixture updates):
  - **Migration backfill:** username generation and dedupe, and the oldest user becoming admin. A pure-function unit test of the slug/dedupe helper is enough if the migration imports it, but the migration must keep frozen logic, so duplicate the helper in the migration and test the app copy.
  - **Bootstrap:**
    - creates the admin once;
    - is idempotent;
    - uses env `ADMIN_PASSWORD`;
    - rejects a short one;
    - its output contains the generated password only when generated.
  - **Login:** by username, by email, disabled user 401, rate limit 429.
  - **Forced change:**
    - 403 `password_change_required` on another router;
    - `/auth/me` works;
    - admin must change the username, and `admin` is rejected;
    - the returned token works and the old token gets 401.
  - **Admin API:** create, list, reset (the old token 401s and the user must change), disable (the token 401s, login 401s), enable, delete with confirm and cascade, last-admin and self guards, and a non-admin gets 403.
  - Register 403 when sign-up is off.
  - The full suite stays green.

## Out of scope

- Mail receiver, aliases, key pairs, Inbox, and the mail question in `setup.sh` (Phase 12).
- Email sending, self-service password reset, 2FA, HTTPS termination inside the stack, and casino.

## Done when

- All U-rulings are implemented and tested.
- `pytest -q` is green and `npm run build` is clean.
- `docker-compose.yml` has no `--reload` or source bind mounts.
- Report the files changed and any spec deviations, with reasons.
