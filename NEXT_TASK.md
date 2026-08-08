# NEXT_TASK.md — Phase 1: Foundation

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first.

## Current Goal

Build the Phase 1 foundation: a 4-container Docker Compose stack, the full PostgreSQL schema via Alembic (async SQLAlchemy 2.0 models), JWT auth with registration-time seeding, an idle `ai-worker` polling loop, and a React 19 + Vite PWA shell with routing, the design system, and working login/register pages.

## Required Reading (in this order)

1. `PROJECT_STATE.md` — the rules you are being reviewed against.
2. `PROJECT_SUMMARY.md` — vision, stack, the four invariants.
3. `docs/plan/phase-1-foundation.md` — the phase scope.
4. `docs/plan/00-architecture.md` — §Project Structure (exact file layout), §Default Category Tree & Tags (seed data), §Design System (CSS tokens), §LLM Abstraction Layer.
5. `docs/plan/01-database-schema.md` — **every** table definition, index, constraint, and the `component_net_amounts` view DDL. This is the authoritative schema; do not invent columns.

Do not load other phase docs.

---

## Action Items

### A. Repo bootstrap

1. `git init` at the repo root (currently not a git repo). Add a `.gitignore` covering: `.env`, `data/`, `__pycache__/`, `*.pyc`, `.venv/`, `node_modules/`, `dist/`, `.DS_Store`, `*.gguf`.

### B. Docker & environment

2. **`docker-compose.yml`** at repo root, exactly 4 services:
   - `postgres` — `postgres:16-alpine`, `5432`, named volume for PGDATA, healthcheck via `pg_isready`.
   - `backend` — builds `./backend`, `8000`, `command: uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload`, `depends_on: postgres (service_healthy)`, mounts `./data:/data`.
   - `ai-worker` — **same `build:` context/image as `backend`** (reuse the image; do not write a second Dockerfile), `command: python -m app.ai.worker_main`, same env and `./data:/data` mount, no ports.
   - `frontend` — Node 20, `3000`, Vite dev server bound to `0.0.0.0`.
3. **`.env.example`** (committed, placeholders only) + **`.env`** (gitignored): `DATABASE_URL`, `POSTGRES_*`, `JWT_SECRET`, `JWT_ALGORITHM=HS256`, `JWT_EXPIRE_DAYS=7`, `CORS_ORIGINS`, `LLM_BACKEND=llamacpp`, `MODEL_PATH=/data/models/...`, `N_GPU_LAYERS`, `DATA_DIR=/data`.
4. **`backend/Dockerfile`** (Python 3.12-slim) and **`backend/requirements.txt`**. Do **not** install `llama-cpp-python` or PaddleOCR yet — Phase 5/6 add them. Keep the image lean.
5. **`frontend/Dockerfile`** (Node 20-alpine).

### C. Backend core

6. `backend/app/config.py` — Pydantic v2 `BaseSettings`, all env vars above, typed.
7. `backend/app/database.py` — `create_async_engine` (asyncpg driver), `async_sessionmaker(expire_on_commit=False)`, declarative `Base`, and a `get_db()` async-generator dependency.
8. `backend/app/main.py` — FastAPI app, `lifespan` handler (engine setup/dispose — **no `create_all()`**), CORS middleware from `CORS_ORIGINS`, `GET /health` returning DB connectivity status, auth router mounted.
9. `backend/app/models.py` — **all** tables from `docs/plan/01-database-schema.md` in SQLAlchemy 2.0 style (`Mapped[...]` / `mapped_column`), including relationships, indexes, and constraints. Include the V2 casino tables now so the schema is complete.
   - **Hard check: no `current_balance` (or any balance-cache) column on `accounts`.**
   - `categories` uses materialized paths (`path`, `is_leaf`, `spending_limit`).
10. Alembic: `backend/alembic.ini`, `backend/alembic/env.py` wired for **async** engine + `Base.metadata`, and one initial migration creating every table. Create the `component_net_amounts` **view via raw SQL** in that migration's `upgrade()`, with a matching `DROP VIEW` in `downgrade()`.

### D. Worker skeleton

11. `backend/app/ai/worker_main.py` — async `main()` loop: open a session, query `ai_tasks WHERE status='queued'`, log `"no tasks"` when empty, sleep a configurable interval, repeat. Graceful SIGTERM shutdown. No processing logic. Add `backend/app/ai/__init__.py` and `backend/app/ai/llm/` package dirs (empty `__init__.py` is fine — providers land in Phase 5).

### E. Auth

12. `backend/app/auth/` — `router.py`, `schemas.py`, `service.py`, `seed.py`:
    - `POST /auth/register` — email, password, name, date_of_birth, default_currency → hash password (bcrypt via `passlib`), create user, **then run seeding in the same transaction**.
    - `POST /auth/login` — returns HS256 JWT, 7-day expiry, `sub` = user id.
    - `GET /auth/me` — current user.
13. `backend/app/dependencies.py` — `get_current_user` reading `Authorization: Bearer <token>`, 401 on invalid/expired.
14. `backend/app/auth/seed.py` — on registration create: the full default category tree and default tags **exactly as listed in `docs/plan/00-architecture.md` §Default Category Tree & Tags** (correct `path` values, `is_leaf` flags, tag hex colors), and the system `Splits` account (`type='splits'`).

### F. Frontend

15. `frontend/` — Vite + React 19 + React Router v7, `vite.config.js` with a `/api` proxy to `backend:8000`.
16. `frontend/src/index.css` — the complete design system from `docs/plan/00-architecture.md` §Design System: dark palette (`#0A0A0F`, `#12121A`, `#1A1A2E`), cyan→purple accent gradient, Inter, CSS custom properties for spacing/radius/shadow, glassmorphism utility classes, `fade-in` / `slide-up` / `scale-in` animations. Vanilla CSS only.
17. `frontend/public/manifest.json` + `sw.js` + icons — installable PWA baseline.
18. `frontend/src/context/AuthContext.jsx` — JWT in `localStorage`, `login`/`logout`/`register`, axios instance with request interceptor attaching the bearer token and a response interceptor logging out on 401.
19. `frontend/src/components/layout/` — `AppShell` (mobile-first layout) and `BottomNav` (5 tabs: Dashboard, Transactions, Accounts, Categories, More) with active-state animation.
20. `frontend/src/pages/` — Login and Register **fully functional against the real API**; Dashboard, Transactions, Accounts, Categories, More as placeholder pages. Routes wired in `App.jsx`, with authenticated routes guarded and redirecting to `/login`.

---

## Validation

Work through these in order; all must pass before you stage.

1. `docker compose up --build` → **4** containers running. `postgres` healthy; `backend` serving; `ai-worker` alive and logging `"no tasks"` on its interval (proves it reaches Postgres independently of `backend`); `frontend` serving on `:3000`.
2. `curl localhost:8000/health` → 200 with DB reachable.
3. Migration applies cleanly from an empty DB: `docker compose exec backend alembic upgrade head`. Then `alembic downgrade base` and `upgrade head` again — both directions must succeed (this catches a missing `DROP VIEW`).
4. Schema assertions via `psql`:
   - `\d accounts` → **no `current_balance` column**.
   - `\d+ component_net_amounts` → view exists and returns `amount − owed_sum`.
   - Every table from `01-database-schema.md` is present.
5. `POST /auth/register` → 201. Then verify in the DB: the full default category tree exists with correct materialized `path`s and `is_leaf` flags, all 7 default tags exist with their hex colors, and one `type='splits'` account exists — **scoped to that user only**.
6. `POST /auth/login` → JWT. `GET /auth/me` with the bearer token → 200; without it → 401; with a tampered token → 401.
7. Browser: register → auto-login → land on the dashboard shell; bottom nav switches routes; refresh preserves the session; logout clears it and redirects to `/login`.
8. Confirm against `docs/plan/verification.md` Phase 1 row. **Note:** it says "5 services" — that is a known doc error, 4 is correct (see `PROJECT_STATE.md` §6).

## Definition of Done

- All of `docs/plan/phase-1-foundation.md` §Deliverable is satisfied.
- No invariant in `PROJECT_STATE.md` §3 is violated.
- No Phase 2+ features implemented (no accounts/transactions CRUD, no LLM providers, no OCR).
- `.env` is **not** staged; `.env.example` is.
- Work is **staged, not committed** (`git add -A`), then stop and report. The architect session reviews and commits.

## Suggested Skills

- `test-driven-development` — write the auth + seed assertions before the implementation.
- `using-git-worktrees` — if you want the phase isolated from the root working tree.
- `code-reviewer` — self-review the staged diff against `PROJECT_STATE.md` before handing back.

## Report Back

When done, state: which containers came up, the migration up/down result, the output of the schema assertions (step 4), the auth flow results, and anything in the plan docs you found ambiguous or contradictory (report — do not edit those docs).
