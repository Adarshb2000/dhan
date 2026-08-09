# PROJECT_STATE.md — Persistent Project Memory

> Long-term rules for **paisa** (self-hosted AI expense tracker). Read this at the start of every session, before `NEXT_TASK.md`.
> This file holds **rules and pointers only**. It does not restate specs — those live in the reference docs below.

---

## 1. Source-of-Truth Documents

| Doc | Path | Use it for |
|-----|------|-----------|
| Project summary (immutable rules) | `PROJECT_SUMMARY.md` | Vision, stack, invariants, phase roadmap |
| Architecture reference | `docs/plan/00-architecture.md` | Container topology, LLM abstraction, **Project Structure** tree, **Default Category Tree & Tags**, **Design System** |
| Database schema reference | `docs/plan/01-database-schema.md` | Every table/column/index/constraint + `component_net_amounts` view DDL |
| Tech decisions | `docs/plan/02-tech-decisions.md` | Rationale + V2 backlog |
| Verification plan | `docs/plan/verification.md` | Per-phase acceptance criteria + E2E scenario |
| Phase plans | `docs/plan/phase-{1..9}-*.md` | Scope of each phase |

**Context loading rule:** load `PROJECT_SUMMARY.md` + the target `docs/plan/phase-X-*.md` + only the reference docs that phase names in its `> Context needed:` line. Do not bulk-load all plan files.

---

## 2. Tech Stack (fixed — do not substitute)

- **Backend:** FastAPI, Python 3.12, SQLAlchemy 2.0 **async** declarative style, PostgreSQL 16, Alembic.
- **Frontend:** React 19, Vite, React Router v7, **vanilla CSS only**. Recharts for charts (Phase 8).
- **AI runtime:** `llama-cpp-python` with Qwen2.5-3B-Instruct GGUF loaded **in-process**; PaddleOCR for receipts.
- **Orchestration:** Docker Compose, **exactly 4 containers**: `postgres`, `backend`, `ai-worker`, `frontend`.

**Explicitly forbidden:** Redis, Celery, RabbitMQ, Ollama or any separate LLM-server container, Tailwind/Bootstrap/any CSS framework, CSS-in-JS, microservices, a second database, ORM alternatives (no raw psycopg2 app code, no Django).

---

## 3. Four Immutable Architectural Invariants

Violating any of these is an automatic code-review rejection.

1. **Balances are computed, never stored.** No `current_balance` column on `accounts`, no balance cache, no triggers maintaining a running total. Balance = `opening_balance + SUM(confirmed incoming) − SUM(confirmed outgoing)`, computed on read.
2. **All spending totals are net of splits.** Any query answering "how much was spent" (category totals, budgets, dashboard, leisure limits) reads from the `component_net_amounts` view (`net = tc.amount − owed_sum`). Never `SUM(transaction_components.amount)` directly for a spending figure.
3. **LLM access goes through the `LLMProvider` protocol** via dependency injection (`app/ai/llm/`). Backend selected by the `LLM_BACKEND` env var (`llamacpp` default, `openai_compat` fallback, `mock` for tests). No direct `Llama(...)` or HTTP calls to a model outside a provider class.
4. **Single-app monolith.** Casino module and the worker live in the same codebase and database. `ai-worker` runs the **same Docker image as `backend`**, differing only by `command:`.

---

## 4. Structural Constraints

- **Directory layout must match** the Project Structure tree in `docs/plan/00-architecture.md` (§ Project Structure). That tree names the root `expense-tracker-v3/`; the real repo root is `paisa/`. Everything **inside** `backend/` and `frontend/` matches exactly.
- **Module pattern (backend):** each feature is a package with `router.py`, `schemas.py`, `service.py`. Routers contain no business logic; services contain no FastAPI types.
- **All DB access is async.** `AsyncSession`, `await session.execute(...)`. No sync `Session`, no blocking I/O in request handlers.
- **Task queue is the `ai_tasks` table**, claimed with `SELECT ... FOR UPDATE SKIP LOCKED`.
- **Schema changes only via Alembic migrations.** Never `create_all()` in application startup. The `component_net_amounts` view is created by raw SQL inside a migration.
- **Secrets only via `.env`.** Commit `.env.example` with placeholder values; never commit `.env`, never hardcode a JWT secret, DB password, or API key in source.
- **Shared `/data` volume** is mounted to `backend` and `ai-worker` only: `/data/receipts/`, `/data/ocr_outputs/`, `/data/models/` (GGUF files). Never commit model or receipt files.

---

## 5. Files & Areas Not To Touch

- `PROJECT_SUMMARY.md` and everything under `docs/plan/` — **read-only reference**. If a plan looks wrong, report it; do not edit it.
- `.claude/`, `.opencode/` — tooling config, out of scope.
- `PROJECT_STATE.md` — updated by the architect session only, not by the implementing agent.
- Do not scaffold future-phase features. Phase N delivers Phase N scope; stubs are only allowed where the phase plan explicitly asks for one (e.g. the Phase 1 no-op worker loop).

---

## 6. Known Doc Discrepancies (resolved)

- `docs/plan/verification.md` Phase 1 row says "all 5 services healthy". **The correct count is 4 containers** (`postgres`, `backend`, `ai-worker`, `frontend`), per `PROJECT_SUMMARY.md` §2 and `docs/plan/00-architecture.md`. Treat 4 as authoritative.
- `docs/plan/phase-2-accounts-transactions.md` names frontend pages `AccountsPage.jsx` / `TransactionsPage.jsx`. **Phase 1 already shipped `pages/Accounts.jsx` and `pages/Transactions.jsx`** and `App.jsx` routes to them. The existing shorter names are authoritative; detail pages are `AccountDetail.jsx` and `TransactionDetail.jsx`. Do not rename Phase 1 files.
- Phase 2 plan asks the transaction detail view to show "split info", and its filters include `tag_ids`. **Splits are Phase 4** — Phase 2 emits no split fields at all. **Tags CRUD is Phase 3** — Phase 2 may only read the seeded tags and attach/detach `tag_ids` on transactions.
- Phase 2 needs a leaf-category picker and leaf validation, but categories CRUD is Phase 3. **Read-only `GET /categories` (flat list of the seeded tree) is in Phase 2 scope**; every mutation, drag-and-drop reorder, and net-amount aggregation stays in Phase 3.

---

## 6a. Cross-Module Contracts (established once, reused by later phases)

- `app/accounts/service.py::get_account_balance(session, account_id)` is the **single source of truth** for balance. Dashboard, budgets, splits, and casino call it; no module re-derives the formula. A bulk sibling (`get_balances(session, account_ids)`) exists so list endpoints stay single-query — never loop `get_account_balance` per row.
- Balance formula (from `00-architecture.md` §1, authoritative): `opening_balance + SUM(t.total_amount WHERE t.destination_account_id = a.id) − SUM(t.total_amount WHERE t.source_account_id = a.id)`, counting only `status = 'confirmed'`.
- Account-leg semantics by transaction type: `expense` → `source_account_id` only; `income` → `destination_account_id` only; `transfer` → both, and they must differ. These are enforced in the transactions service, not the router.
- Money crosses the API as `Decimal` in Pydantic schemas (Pydantic v2 serializes it as a JSON string). Frontend parses with `Number(...)` at render time. No float arithmetic on money anywhere in the backend.
- Every query is scoped by `current_user.id`. A resource owned by another user is a **404**, never a 403.

---

## 7. Workflow Contract

1. Architect session plans a phase and writes `NEXT_TASK.md`.
2. Implementing agent executes `NEXT_TASK.md`, then **stages** its work (`git add`) — it does not commit.
3. Architect session reviews the staged diff against this file and `NEXT_TASK.md`; on approval it writes the conventional commit, on rejection it unstages and rewrites `NEXT_TASK.md` with the failure notes.
4. The repo **is** git-initialized (Phase 1 did it). Work on the current branch; the architect writes every commit.

---

## 8. Progress Ledger

| Phase | Scope | Status |
|-------|-------|--------|
| 1 | Docker (4 containers), Postgres, async models + Alembic, JWT auth + seed, React shell + design system | **Done** — commit `fcba0f5` |
| 2 | Accounts CRUD (compute-on-read balance), Transactions CRUD + filtering | **In progress** — see `NEXT_TASK.md` |
| 3 | Category tree (drag & drop), net-of-split aggregation, budgets, tags | Not started |
| 4 | Splits, multi-currency (Frankfurter API), UI polish | Not started |
| 5 | AI: SMS/email ingestion, `ai_tasks` worker loop, regex + LLM parsing | Not started |
| 6 | AI: receipts, PaddleOCR, PDF password inference, transaction matching | Not started |
| 7 | AI review queue: approve/edit/discard, merge/unmerge | Not started |
| 8 | Dashboard analytics + PWA polish | Not started |
| 9 | Casino module (V2) | Not started |
