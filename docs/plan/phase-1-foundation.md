# Phase 1: Foundation — Infrastructure, Auth & Core Models

> Context needed: `00-architecture.md`, `01-database-schema.md`. Nothing before this phase.

**Goal**: Docker environment running (including the `ai-worker` container, even though it has nothing to process yet), database migrated, user auth working, React shell with routing and design system.

## Backend

1. **Docker Compose** — `docker-compose.yml` with services:
   - `postgres` (postgres:16-alpine, port 5432)
   - `backend` (Python 3.12, port 8000, command: `uvicorn app.main:app`)
   - `ai-worker` (same image/build as `backend`, command: `python -m app.ai.worker_main`) — started now, no-op until Phase 5
   - `frontend` (Node 20, port 3000)
   - Shared volume for `/data` (receipts, OCR cache, and `/data/models/` for GGUF model files)
   - `.env` for secrets (DB URL, JWT secret, `LLM_BACKEND`, `N_GPU_LAYERS`, etc.)

   > **No Ollama container.** The LLM runs in-process inside `ai-worker` via `llama-cpp-python`. Four containers total.

2. **FastAPI Bootstrap** — `app/main.py`:
   - CORS middleware (allow frontend origin)
   - Lifespan handler for DB init
   - Health check endpoint
   - `app/config.py` — Pydantic `BaseSettings` reading from env
   - `app/database.py` — Async SQLAlchemy engine + `AsyncSession` factory

3. **Database Models** — `app/models.py`:
   - All tables from `01-database-schema.md` using SQLAlchemy 2.0 declarative style
   - **No `current_balance` column on `accounts`** — balance is computed, not stored
   - Include the `component_net_amounts` view (as a raw SQL migration or a SQLAlchemy-mapped view)
   - Relationships, indexes, constraints
   - Alembic setup with initial migration

4. **Worker Entry Point** — `app/ai/worker_main.py`:
   - Just the skeleton for now: a loop that polls `ai_tasks` for `status='queued'` rows and no-ops (logs "no tasks"). Real processing arrives in Phase 5.
   - Confirms the container starts and can reach Postgres independently of `backend`.

5. **Auth System** — `app/auth/`:
   - Register: email + password + name + DOB + default_currency → create user, seed defaults
   - Login: email + password → JWT access token (HS256, 7-day expiry)
   - `GET /auth/me` — current user info
   - `app/dependencies.py` — `get_current_user` dependency using `Authorization: Bearer` header
   - `app/auth/seed.py` — on registration: create default category tree, default tags, Splits account

## Frontend

6. **React + Vite Setup**:
   - Vite with React, React Router v7
   - `index.css` — full design system (see `00-architecture.md` → Design System section)
   - PWA manifest + basic service worker

7. **App Shell**:
   - `AuthContext` — JWT storage, login/logout, axios interceptor
   - `AppShell` — mobile layout with bottom nav (Dashboard, Transactions, Accounts, Categories, More)
   - `BottomNav` — 5-tab navigation with active state animations
   - All page routes set up (content placeholder for now)
   - Login/Register pages — fully functional

## Deliverable

- `docker compose up` starts everything, including `ai-worker` (idle)
- User can register, login, see empty dashboard shell
- Database has all tables migrated, no `current_balance` column
- Default tree + tags + Splits account created on signup
