# Project Summary — Self-Hosted AI Expense Tracker

> **Single Source of Truth**: Give this file to the AI Agent alongside the target `phase-X.md` file. Do not feed all individual plan/doc files into context.

---

## 1. Core Vision & Tech Stack
A self-hosted, mobile-first PWA for household expense tracking featuring double-entry-style bookkeeping, multi-currency support, AI parsing (SMS, email, receipts), split management, and a leisure-budget "casino" module[cite: 1].

- **Backend**: FastAPI (Python 3.12) + SQLAlchemy 2.0 (Async) + PostgreSQL 16 + Alembic[cite: 1, 3]
- **Frontend**: React 19 + Vite + React Router v7 + Vanilla CSS (Custom Glassmorphism Design System)[cite: 1, 3]
- **AI/ML Runtime**: `llama-cpp-python` (Qwen2.5-3B-Instruct GGUF loaded in-process) + PaddleOCR[cite: 1, 3]
- **Orchestration**: Docker Compose (4 containers total)[cite: 1, 3, 4]

---

## 2. Container Topology
Four containers defined in a single `docker-compose.yml`[cite: 1, 4]:
1. **`postgres`**: PostgreSQL 16 database[cite: 1, 4].
2. **`backend`**: FastAPI application (uvicorn entrypoint, port 8000)[cite: 1, 4].
3. **`ai-worker`**: Background queue worker running the **exact same Docker image as `backend`** with `command: python -m app.ai.worker_main`[cite: 1, 4]. Loads the GGUF model directly in-process[cite: 1, 3, 4, 8].
4. **`frontend`**: React + Vite PWA shell (port 3000)[cite: 1, 4].

- **Shared Volume**: `/data` mounted to `backend` and `ai-worker` for receipts, OCR cache, and GGUF models (`/data/models/`)[cite: 1, 4].
- **No Redis/Celery/Ollama**: The `ai_tasks` database table acts as the task queue (`SELECT ... FOR UPDATE SKIP LOCKED`)[cite: 1, 2, 3, 8]. No separate LLM/Ollama container[cite: 1, 3, 4].

---

## 3. Four Immutable Architectural Invariants

### 1. Account Balances Are Computed, Never Stored
There is **NO `current_balance` column** in `accounts`. Balance is always calculated on read:
`opening_balance + SUM(confirmed incoming) - SUM(confirmed outgoing)`[cite: 1, 2].

### 2. Category, Budget, and Dashboard Totals Are Net of Splits
When calculating "how much was spent," all queries read from the `component_net_amounts` database view, which calculates:
`net_amount = gross_amount - owed_to_me_splits`[cite: 1, 2].
Splits you are owed back do not count against your spending limits, budgets, or leisure limits[cite: 1, 2, 6].

### 3. LLM Abstraction Layer
All LLM operations pass through an `LLMProvider` protocol (Dependency Injection)[cite: 1, 8].
- Default: `llamacpp` via `llama-cpp-python`[cite: 1, 3, 8].
- Fallback: `openai_compat` via env var `LLM_BACKEND`[cite: 1, 3, 8].

### 4. Single-App Monolith Strategy
The `casino` module and background workers live inside the same application codebase and database[cite: 1, 3]. No microservices or external DB connections[cite: 1, 3].

---

## 4. Key Database Schema Highlights

- **`users`**: Auth + default currency (`name` & `date_of_birth` used to guess PDF statement passwords)[cite: 2].
- **`accounts`**: `type` (`bank`, `credit_card`, `wallet`, `cash`, `splits`)[cite: 2]. Auto-creates a system "Splits" account on user signup[cite: 2, 4].
- **`categories`**: Tree structure using Materialized Paths (`path`, `is_leaf`, `spending_limit`)[cite: 2].
- **`transactions`**: Double-entry style (`type`: `expense`, `income`, `transfer`, `casino_bet`)[cite: 2].
- **`transaction_components`**: Line-item splits under a transaction mapped to leaf categories[cite: 2].
- **`component_net_amounts` (VIEW)**: Returns `tc.amount - owed_sum`[cite: 1, 2].
- **`budgets` & `budget_categories`**: Multi-period budget tracking (`monthly`, `weekly`, etc.)[cite: 2].
- **`splits`**: Tracks `owed_to_me` or `i_owe` per person/component[cite: 2].
- **`ai_tasks`**: Task queue table (`status`: `queued`, `processing`, `completed`, `failed`)[cite: 1, 2, 8].
- **`receipts`**: Stores uploaded file path, OCR text, and password inference results[cite: 2].
- **`casino_sessions` & `casino_bets`** (V2): Bets draw from leisure budget and settle into Savings[cite: 2, 3].

---

## 5. Phase Roadmap Summary

- **Phase 1**: Infrastructure, Docker (4 containers), Postgres, Async SQLAlchemy models, Auth (JWT), React Shell, Design System.
- **Phase 2**: Accounts CRUD (compute-on-read balance), Transactions CRUD + Filtering[cite: 5].
- **Phase 3**: Interactive Category Tree (drag & drop), Net Spending Aggregations, Budget Tracking, Tags[cite: 6].
- **Phase 4**: Bill Splits (`owed_to_me` / `i_owe`), Multi-Currency (Frankfurter API), UI Polish[cite: 7].
- **Phase 5**: AI Engine — SMS/Email ingestion endpoints, `ai_tasks` worker loop, Regex + `llama-cpp-python` parsing[cite: 8].
- **Phase 6**: AI Engine — Receipt Upload, PaddleOCR, Password PDF Cracking, Transaction Matching Engine[cite: 9].
- **Phase 7**: AI Review Queue — Side-by-side receipt viewer, Approve/Edit/Discard, Auto-merge & Unmerge[cite: 10].
- **Phase 8**: Dashboard & PWA Polish — Analytics, charts, offline PWA features[cite: 1].
- **Phase 9**: Casino Module (V2) — Gambling leisure budget with atomic savings settlement[cite: 1, 2, 3, 6].
