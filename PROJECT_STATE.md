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
- **Schema changes only via Alembic migrations.** Never `create_all()` in application startup. The `component_net_amounts` view is created by raw SQL inside a migration (`0001_initial`).
- **The test harness builds its schema from `Base.metadata.create_all`, which does not know about the view.** Any module that reads `component_net_amounts` must be accompanied by explicit view DDL in `backend/tests/conftest.py`, run after `create_all`. The view's SQLAlchemy `Table` object must live on a **separate `MetaData()`**, never on `Base.metadata`, or `create_all` will try to create it as a table.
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
- `docs/plan/phase-3-categories-budgets-tags.md` names frontend pages `CategoriesPage.jsx` / `BudgetsPage.jsx` / `TagsPage.jsx`. **The repo convention (Phase 1 + Phase 2) is the shorter name**: `pages/Categories.jsx` already exists and is routed. Phase 3 uses `Categories.jsx`, `Budgets.jsx`, `Tags.jsx`.
- Phase 3's category-tree node shows a spending limit bar, and `categories.spending_limit_period` exists in the schema, but the phase plan's aggregation endpoint takes an explicit `from`/`to` range. **The limit bar compares the requested range's total against `spending_limit`**; `spending_limit_period` is stored and editable but drives no server-side period math in Phase 3 (budgets own period computation).
- `GET /categories` (flat, Phase 2) and `GET /categories/tree` (nested, Phase 3) coexist. **Do not change the flat endpoint's shape or ordering, or `GET /tags`' `created_at` ordering** — Phase 2 tests assert both.
- `docs/plan/phase-4-splits-currency.md` says splits affect the Splits-account balance "via the same compute-on-read balance function from Phase 2 — no separate balance-tracking logic needed here", but `splits` rows are not transactions, so the Phase 2 formula alone cannot see them. **Resolution: extend `_balance_stmt` in `app/accounts/service.py` with a split-delta term that applies only to accounts of `type = 'splits'`.** Balance stays computed on read and `get_balances` stays the single source of truth (Invariant 1 intact); the splits module still writes no balance.
- The same plan lists `POST /splits/{id}/settle` as "mark as settled" (backend) but "records settlement transaction" (frontend). **Resolution: settle does both** — see §6a for the exact ledger rule. Consequence: **the split delta counts every split regardless of `is_settled`** (mirroring how `component_net_amounts` ignores settlement), because the settlement transfer is what cancels it.
- The plan asks for "cross-currency transfers with exchange rate". **The schema has no per-leg destination amount**, and `transactions.exchange_rate` is defined by `01-database-schema.md` as the rate to the *user's default currency* — overloading it as a source→destination transfer rate would make account balances silently wrong. **Resolution: a transfer whose two accounts have different currencies is rejected with 422** in V1, with a message telling the user to record the two legs separately. Revisit in V2 with a proper per-leg amount column; do not invent one now.
- `00-architecture.md`'s Project Structure tree lists `currency/ {router,service}.py` with no `schemas.py`. **A `schemas.py` is allowed and expected there** — every other module has one and response models belong in it.
- Frontend page naming continues the repo convention over the plan's: the plan says `SplitsPage.jsx`; **use `pages/Splits.jsx`**.

---

## 6a. Cross-Module Contracts (established once, reused by later phases)

- `app/accounts/service.py::get_account_balance(session, account_id)` is the **single source of truth** for balance. Dashboard, budgets, splits, and casino call it; no module re-derives the formula. A bulk sibling (`get_balances(session, account_ids)`) exists so list endpoints stay single-query — never loop `get_account_balance` per row.
- Balance formula (from `00-architecture.md` §1, authoritative): `opening_balance + SUM(t.total_amount WHERE t.destination_account_id = a.id) − SUM(t.total_amount WHERE t.source_account_id = a.id)`, counting only `status = 'confirmed'`.
- Account-leg semantics by transaction type: `expense` → `source_account_id` only; `income` → `destination_account_id` only; `transfer` → both, and they must differ. These are enforced in the transactions service, not the router.
- Money crosses the API as `Decimal` in Pydantic schemas (Pydantic v2 serializes it as a JSON string). Frontend parses with `Number(...)` at render time. No float arithmetic on money anywhere in the backend.
- Every query is scoped by `current_user.id`. A resource owned by another user is a **404**, never a 403.
- `app/categories/service.py::aggregate_net_by_category(session, user_id, date_from, date_to) -> dict[UUID, Decimal]` is the **single source of truth for "how much was spent"**. It reads `component_net_amounts` joined to `transactions`, scoped to the user, `status = 'confirmed'`, `type = 'expense'`, within the date range, grouped by `category_id`. Budgets, the dashboard (Phase 8), and casino (Phase 10) call it; no module writes its own spend SQL.
- Category rollups are computed by prefix-matching the materialized `path` in Python over the result of that one aggregation query. A parent's total is the sum of its descendant leaves. **Never one query per node.**
- **Materialized-path rule** (established Phase 3, must hold forever): `path` segments are slugs — lowercase, `&` → `and`, `/` → `-`, every other non-alphanumeric run → `-`, collapsed and stripped. A child's path is `parent.path + "/" + slug`. Slugs are unique among siblings (`-2`, `-3`… suffix on collision). `level` = number of `/` in `path`. Anything that changes a node's parent rewrites the whole subtree's `path` and `level`.
- `app/budgets/service.py::compute_period_bounds(period_type, start_date, today) -> (period_start, period_end)` is a pure function (no DB, no FastAPI) and is the only place period math lives. Phase 10's leisure cap calls it plus `get_budget_progress`.
- Money crosses module boundaries as `Decimal`. Percent-used figures are computed in the service and returned as `Decimal`/float in the schema; the frontend does no limit math beyond picking a colour band.
- **Splits ledger rule** (established Phase 4, must hold forever):
  - The Splits account's balance contribution is `SUM(owed_to_me) − SUM(i_owe)` over **all** of the user's splits, settled or not, each converted to the user's default currency with its parent transaction's stored `exchange_rate`.
  - `POST /splits/{id}/settle` takes a real account, flips `is_settled`/`settled_date`, **and** writes a confirmed `transfer` transaction: `owed_to_me` → source = Splits account, destination = the named account; `i_owe` → the reverse. That transfer is what zeroes the receivable/payable. Transfers are excluded from spend and income aggregation, so settlement never touches category, budget, or dashboard totals.
  - A transaction carrying splits cannot have its components or `type` changed (409). A transaction carrying a **settled** split is ledger-locked: it cannot be deleted, and its `total_amount`, `currency`, `exchange_rate`, `type`, account legs and components cannot change (409); only descriptive fields (description, date, notes, tags) stay editable. Splits are never allowed on `transfer` transactions (422). Split-delta and summary sums round **per split** to 2 dp, matching `settle()`.
  - Splits count toward the Splits balance and `/splits/summary` only while their parent transaction is `confirmed`. Settling requires a confirmed parent. A transaction with any split cannot be discarded through review (409).
  - Known V2 gap: the settlement transfer itself is an ordinary transaction and can be edited or deleted, which brings back the receivable. Closing this needs a link column (V2).
  - Account `currency` is immutable once the account has any transaction, and always for `type='splits'` (422).
  - A settled split is immutable: `DELETE /splits/{id}` on it is a **409**, because the ledger transfer standing against it cannot be found and reversed (no `settlement_transaction_id` column exists, and Phase 4 adds no columns). Unsettle is a V2 item.
  - `owed_to_me` splits **must** hang off a `component_id`, or they net against nothing — the view joins on `component_id`. When the caller omits it and the transaction has exactly one component, the service attaches it there; with more than one component it is a 422.
- **Currency rules** (established Phase 4):
  - `app/currency/service.py::convert(session, amount, from_currency, to_currency) -> Decimal` and `get_rate(session, base, target) -> Decimal` are the **single source of truth for FX**. No module does its own rate math.
  - `fetch_latest_rates(base)` is the **only outbound HTTP call in the codebase** apart from LLM provider classes under `app/ai/llm/` (Phase 5) and the HuggingFace model download inside `LlamaCppProvider`. It uses `httpx` (already a dependency), targets `settings.currency_api_url` (default `https://api.frankfurter.app`), and is the one function tests monkeypatch. Nothing else in the app may call the network.
  - Rates cache in `currency_rates` with `fetched_at` written as **UTC midnight of the fetch day**, which is what makes the `(base, target, fetched_at)` unique constraint mean "one row per pair per day". Cache is good for 24h.
  - `transactions.exchange_rate` is the rate to the **user's default currency**, resolved once at write time and **never recomputed** — historical transactions keep the rate they were booked at.
  - A transaction's `currency` must equal the currency of the real account on its leg (`expense` → source, `income` → destination, `transfer` → both, which must therefore match). Account balances are summed in the account's own currency with no rate math; conversion to the default currency happens at the response layer.
  - If a rate is needed and the API is unreachable with no cached row at all, the request fails loudly (503, or 422 asking for an explicit `exchange_rate`). **Never silently fall back to 1.0** for differing currencies.

- **AI pipeline contracts** (established Phase 5, must hold):
  - Every AI-created transaction goes through `transactions.service.create_transaction(..., status=, ai_source=, ai_confidence=, ai_task_id=, commit=False)`. These kwargs are keyword-only and not in `TransactionCreate`. With `commit=False` the transaction is only flushed. `queue.complete()` commits it **atomically with the task row**.
  - Queue API (`app/ai/queue.py`): `claim_next(session, worker_id)` (SKIP LOCKED, commits, leaves no open transaction), `complete(session, task_id, worker_id, ...)`, `fail(session, task_id, worker_id, msg)`. Both are guarded by `status='processing' AND claimed_by=worker_id`. They raise `TaskLost` (after rollback) when the worker no longer owns the task. Idle recovery is per worker id. The requeue-everything sweep runs only at startup and only when `AI_WORKER_SINGLE_INSTANCE=true`.
  - Confidence: `>= 0.97` → `confirmed`, else `pending_review`. Low confidence (`< 0.90`) is derived, with no column. A complete LLM parse caps at 0.95, so it is never auto-confirmed.
  - A business outcome without a transaction is `completed` with `parsed_result.unlinked_reason`. Values so far: `no_account_match`, `ambiguous_account_match`, `currency_mismatch`, `missing_amount`, `missing_type` (Phase 5); `no_account`, `pdf_locked`, `no_text` (Phase 6). `failed` means an exception only.
  - The fallback category is the leaf at path `expenses/miscellaneous/other`, also used for income components (`_validate_legs` requires one). Account matching uses `last_four_digits` among the user's active, non-`splits` accounts.
  - Email attachments are saved under `{data_dir}/receipts/{task_id}/{safe_name}`. Their metadata (`filename`, `path`, `size`, `content_type`) lives in `raw_input` JSON and is echoed into `parsed_result`, together with `has_receipt_attachment`.
  - Parsers and processors take an injected `LLMProvider` or `OCRProvider` (worker wraps it in `SerializedLLM`, one call at a time). Only `app/ai/llm/__init__.py` imports concrete providers.

  - **Receipt merge contract** (Phase 6): the receipt's `ai_tasks` row is the merge record. It carries `matched_transaction_id` and `parsed_result.merge` = `{merged, auto, merged_at, previous_components, previous_status, status_after, added_component_ids, score, tie, candidate_ids, has_splits}`. `transaction_matcher.merge_receipt_into` replaces the target's components; they always sum exactly to the unchanged `total_amount`. Item categories are re-validated, with the fallback for anything invalid. A split-bearing target is never merged. `unmerge_receipt` restores the exact previous components and status. It refuses (`MergeConflict`) if splits exist, components changed, or status differs from `status_after`. `parsed_result` JSONB is always updated by reassigning a new dict.
  - Receipt files live at `{data_dir}/receipts/{user_id}/{uuid}.{ext}` and are served only through `GET /ai/receipts/{task_id}/file` (owner-only, path-contained). `receipts.password_used` stores the pattern **name**, never the password.
  - `parse_iso_date` treats dates outside 2000-01-01..today+1y as missing.

  - **Review contract** (Phase 7): `app/review/` is the only place a transaction's `status` changes after creation (`TransactionUpdate` has no `status`). Approve and discard require `pending_review`. Discard refuses any transaction with splits. Every action is one DB transaction and locks the transaction first, then the task. Review item kinds are `transaction`, `potential_match` and `unlinked` (derived reasons include `unmerged` and `target_deleted`). Dismissal is `parsed_result.dismissed`. A review status change on a merged target sets `status_after := new`. It sets `previous_status := new` only when `previous_status == status_after` (the merge did not own the status).

  - **Dashboard and currency** (Phase 8): every spend figure is `round(net_amount * transactions.exchange_rate, 2)` per component, in the user's default currency. It comes from `categories.service` (`aggregate_net_by_category`, `aggregate_net_by_month`, `aggregate_net_by_merchant`, all built on `_net_spend_stmt`). Income is converted the same way. `users.default_currency` is changeable only while the user has no transactions; the change runs under a user-row lock and moves the Splits account currency with it.
  - **Serving** (Phase 8): the `frontend` image is multi-stage. Default target is nginx serving `dist/` and proxying `/api/` to `backend:8000` (dynamic resolver, security headers snippet). Dev workflow: `docker compose -f docker-compose.yml -f docker-compose.dev.yml up`. The service worker never intercepts `/api/*`, non-GET or cross-origin requests. Logout clears `paisa-*` caches.

---

## 6b. AI Scope Rule (owner decisions, 2026-12-07)

Heavy AI libraries (`llama-cpp-python`, `huggingface_hub`, `paddleocr`, `pillow-heif`) live in `backend/requirements-ai.txt`, are installed only in the Docker image, and are imported lazily inside provider classes, so the dev venv and tests never need them. Tests always use the `mock` providers.

**Update (Phase 8.1): real models are now in scope for local end-to-end testing, under a hard size cap.**
- **Model size cap: at most ~3B parameters per model.** The target is cheap hardware with CPU inference. Never 7B or larger.
- **Serving:** llama.cpp's `llama-server` (official image `ghcr.io/ggml-org/llama.cpp:server`, pinned by digest), as two compose services `llm` and `ocr` under `profiles: ["llm"]`. A plain `docker compose up` still starts exactly 4 services. Ollama is never used.
  - `llm`: `unsloth/Qwen3.5-2B-GGUF:Q4_K_M`, text only (`--no-mmproj`), thinking disabled through the chat template. The worker reaches it with `LLM_BACKEND=openai_compat`.
  - `ocr`: `ggml-org/GLM-OCR-GGUF:Q8_0` plus its mmproj. The worker reaches it with `OCR_BACKEND=vlm` (prompt `Text Recognition:`).
  - Models are downloaded by `llama-server -hf` into the `llama_cache` volume. `HF_TOKEN` comes from the host's `HUGGING_FACE_TOKEN` and is never written to a file.
- **Measured on 2026-12-07 (Docker on Apple Silicon, CPU only):**
  - GLM-OCR read a 19-line receipt photo verbatim in 13 s.
  - Qwen3.5-2B extracted type, amount, date and last four digits correctly from 6 of 6 HDFC, ICICI, SBI, Axis and Kotak alert emails, at 3–12 s each.
  - Receipt structure plus categorisation took about 50 s per receipt.
- Output quality is tuned against these models; deterministic validation still treats every model reply as untrusted.

---

## 7. Workflow Contract

1. Architect session plans a phase and writes `NEXT_TASK.md`.
2. Implementing agent executes `NEXT_TASK.md`, then **stages** its work (`git add`) — it does not commit.
3. Architect session reviews the staged diff against this file and `NEXT_TASK.md`; on approval it writes the conventional commit, on rejection it unstages and rewrites `NEXT_TASK.md` with the failure notes.
4. The repo **is** git-initialized (Phase 1 did it). The architect writes every commit.
5. **Branch layout:** each phase gets a branch `phase-N` and a worktree `.worktrees/phase-N`, created from `main`. On approval the architect commits on the phase branch and fast-forwards `main` to it. `main` always holds the latest approved phase.

---

## 8. Progress Ledger

| Phase | Scope | Status |
|-------|-------|--------|
| 1 | Docker (4 containers), Postgres, async models + Alembic, JWT auth + seed, React shell + design system | **Done** — commit `fcba0f5` |
| 2 | Accounts CRUD (compute-on-read balance), Transactions CRUD + filtering | **Done** — commit `1dfb1fa` (approved after one rejection round: `status` param shadowing `fastapi.status`, pagination defaults) |
| 3 | Category tree (drag & drop), net-of-split aggregation, budgets, tags | **Done** — commit `246408a` (branch `phase-3`, approved after one rejection round: root-category sibling queries unscoped by `user_id` — cross-tenant `sort_order` corruption; `get_budget_progress` private with a different signature than the documented contract) |
| 4 | Splits, multi-currency (Frankfurter API), UI polish | **Done** — branch `phase-4`, fast-forwarded to `main` (approved after four rejection rounds: cross-currency settlement, missing R3/R4 validation, edits orphaning splits, settled-split ledger corruption via delete/reprice, per-split rounding, settle row lock) |
| 5 | AI: SMS/email ingestion, `ai_tasks` worker loop, regex + LLM parsing | **Done** — branch `phase-5`, fast-forwarded to `main` (approved; two fix rounds: attachment hardening, idle-in-transaction, cross-worker task stealing → double booking) |
| 6 | AI: receipts, PaddleOCR, PDF password inference, transaction matching | **Done** — branch `phase-6`, fast-forwarded to `main` (approved; one fix round: camera stream leak, malformed AI output, auto-merge race, unmerge status guard) |
| 7 | AI review queue: approve/edit/discard, merge/unmerge | **Done** — branch `phase-7`, fast-forwarded to `main` (approved after one rejection round: review discard bypassed split locks; splits on unconfirmed parents counted in the Splits balance; orphaned receipts vanished) |
| 8 | Dashboard analytics + PWA polish | **Done** — branch `phase-8`, fast-forwarded to `main` (approved; one fix round: review swipe safety, date overflow, nginx resolver/security headers, dockerignore). **V1 complete.** Not yet verified: `docker compose up --build`, `nginx -t`, real browser/PWA install, real llama.cpp/PaddleOCR images |
| 8.1 | Local model stack (llama-server `llm`/`ocr` profile, `vlm` OCR provider), SMS/email categorisation pipeline, fail-safe non-transaction handling, receipt sanity checks, UI walkthrough fixes | **Done** — commit `89cde5c` (seven review rounds: card-regex ReDoS, OTP-footer dismissals losing real debits, history locking merchants into the fallback, person-name rule hitting brands). Verified end to end on the real stack with Qwen3.5-2B + GLM-OCR (CPU, Docker). **Known limits:** transfers to people are often mis-categorised by the 2B model (they land in Review as pending); categories have no shopping leaf. |
| 8.2 | Income categories: seeded `income` tree + data migration, category-kind guard (path root `income` vs expense) on transactions/budgets/moves, kind-filtered pickers, income AI rules, migrations on backend start | **Done** — commit `fed1368` (approved; one minor round). No schema change. |
| 9 | Investments. 9.1: `brokerage` account type, holdings snapshots (Zerodha/Groww XLSX/CSV import with review diff), free EOD prices (AMFI NAV + NSE bhavcopy) refreshed daily by ai-worker, Portfolio page, holdings value on accounts/dashboard. 9.2: document passwords (ask when needed; optional remember, Fernet-encrypted in DB with key from env `SECRETS_KEY`), statement/CAS PDFs by email, bank debits to broker as transfers, dividends income. | **9.1 Done** — commit `07a3784` (approved after 3 rounds). **9.2 Done** — commit `c87931d` (approved; real-stack verified with an encrypted CAS, broker UPI and dividend SMS). Owner decisions 2026-12-07: investments are an account type not a category kind; one account per broker; snapshots not trade history; free price sources only. |
| 11 | Admin and user management for self-hosting: bootstrap admin (`ADMIN_PASSWORD` or random, printed once), forced username/password change, username login, `ALLOW_SIGNUP` flag (default off), admin API + page, `token_version` session revocation, per-IP login rate limit (uvicorn proxy headers from fixed subnet 172.28.0.0/16, nginx `real_ip` from gateway 172.28.0.1 only), production `docker-compose.yml` (no reload, no source mounts, only port 3000 published, `PAISA_BIND`), `setup.sh`. | **Done** — commit `b82532e` (approved after 2 fix rounds: proxy-IP lockout, published DB/backend ports, unquoted admin password in `.env`, orphaned user files on delete, nginx trusting all private ranges). Real-stack verified: migration on existing data, bootstrap skip, forged XFF ignored, forced change and admin page at 360px. |
| 11.1 | One-command install: `install.sh` (curl | sh, pinned ref) runs `setup.sh`, which asks URL, Cloudflare (pre-answered from DNS), reverse proxy, local/remote LLM, admin password; writes `.env`, links `docs/selfhost/*` guides, runs `up --build --wait`. Trusted proxies via `PROXY_MODE`/`TRUSTED_PROXIES`/CF ranges; nginx generates a validated `set_real_ip_from` list and sends the backend `X-Forwarded-For $remote_addr`. Optional bundled Caddy (profile `caddy`, 172.28.255.250). Gateway skip in none/caddy modes. Legacy `.env` → `PROXY_MODE=legacy` (host behaviour + warning). | **Done** — commit `cecfbb2` (approved after 2 fix rounds; round 1 closed an XFF forgery path through uvicorn's trusted subnet that also existed in Phase 11). Real-stack verified: healthchecks, legacy warnings, forged XFF ignored. |
| 12 | Mail. 12.1 (backend): per-user X25519 keys wrapped by PBKDF2(600k)+AES-GCM from the login password (user change rewraps, admin reset = new key, old mail locked by design); every mail sealed to the user (ephemeral X25519+HKDF+AES-GCM, AAD = message id + part), only date/size/kind/status/task link plaintext; random rotatable alias; aiosmtpd receiver (profile `mail`); `POST /mail/inbound` for a Cloudflare Worker; mail tasks keep `raw_input` Fernet-encrypted (`enc:v1:`) and NULL it on completion. 12.2: Inbox UI (WebCrypto), connect page, setup.sh mail question, Cloudflare Worker, guides. | **12.1 Done** — commit `5326e80` (approved after 2 fix rounds: address logging, 1 GB list loads, pagination ties, admin-reset vs change-credentials race). Real-stack verified over SMTP with STARTTLS: unknown rcpt 550, dedupe, Gmail confirmation, bank alert to transaction, `raw_input` NULL after completion, sealed parts decrypt with the password, no plaintext in rows. **12.2 Done** — commit `d00d9a2` (approved after 1 fix round: HTML frame sanitiser + no-referrer, client-side Gmail link check, logout/unwrap race, unsupported-browser and non-HTTPS messages, Cloudflare 404 vs unconfigured). Real-browser verified at 360px: decrypted list, confirmation card, chips, hostile HTML mail (refresh meta, base, @import, remote img, CSS url(), onerror, javascript: link) made zero requests to a local tracker, IndexedDB key deleted on logout. Non-HTTPS origins cannot decrypt (WebCrypto needs a secure context). |
| R | Release prep (2026-12-08, owner: no live users): Alembic chain squashed into one frozen `0001_initial` (pg_dump schema byte-identical to the old chain); upgrade-compat code removed (email login, change-password alias, lazy mail keys, legacy proxy mode, legacy .env path); `python -m app.auth.reset_admin`; non-interactive `install.sh`, OWNER placeholder refusal; production guide `docs/selfhost/README.md` + `publishing.md`. | **Done** — commit `e64d4dc` (approved, minor doc fixes applied). Verified by a fresh `cat install.sh | sh` install (local repo, mail + local LLM): all services healthy, admin bootstrap, forced change, reset_admin, user creation, SMTP mail to transaction, Inbox decrypt. Dev DB recreated empty. |
| 13 | GPU + idle unload, first sign-in setup, unlock prompt for every locked PDF. Plan: `docs/plan/phase-13-gpu-setup-unlock.md`. | **13.1 Done** — `d32a720` (1 fix round: an empty `COMPOSE_FILE=` breaks every compose command, so setup deletes the line; wake retry only for the bundled `llm`/`ocr` hosts, ConnectError + 503). `setup.sh` asks about an NVIDIA GPU (never detected); `docker-compose.gpu.yml` (server-cuda-b13043); `--sleep-idle-seconds` from `LLM_IDLE_SECONDS` (default 300, 0 = never); `LLM_TIMEOUT` 180. Real stack: /health does not wake a sleeping server; llm 1.4 GiB to 198 MiB asleep; SMS parsed against a sleeping model in 6 s. GPU path checked by compose config only (no NVIDIA host). **13.2 Done** — `5a84db4`. `users.setup_completed_at` (0002), `POST /auth/me/setup-complete`, `/setup` after the forced change: name/DOB plain, PAN + labelled document passwords as encrypted secrets. Browser verified: forced change to setup, no bypass, secrets saved as masked hints. **13.3 Done** — `f57f4fb` (1 fix round: duplicate Review card for locked mail statements, Inbox chip for locked statements, refuse dismiss/create/merge on locked receipts, orphaned copy cleanup, two-tap discard). `receipts.needs_password` (0003, file_path nullable); `/documents/locked` + unlock/discard shared with statements and the 10/h limit; unlocked receipts copied unprotected (pypdfium2) and re-queued; saving any password retries waiting documents (cap 100). Accepted deviation: mail-origin receipts have no sender (sealed), so their remembered password label is "receipt". Browser verified: wrong password error, unlock with Remember to transaction, same-password receipt opened automatically, saving a password opened two waiting receipts, two-tap discard. Checkbox layout fix `3031a89`. |
| 14 | Prebuilt GHCR images + deploy bundle installer, host port 3426, origin set-up instructions + public URL check. Plan: `docs/plan/phase-14-installer-images-origin.md`. | **14.1 Done** — `189fec2` (1 fix round: idempotent release upload, GGML_NATIVE=OFF, native arm64 runners + digest merge instead of QEMU, no file changes over an existing install, safe bundle extraction). `.github/workflows/release.yml` builds ghcr.io/<owner>/dhan-{backend,frontend}:<tag> and attaches `paisa-deploy.tar.gz` (+.sha256); `install.sh` needs no git; setup update downloads the bundle and pulls; host port 3426 (`PAISA_PORT`). **14.2 Done** — `331b096` (1 fix round: Cloudflare 52x while Caddy issues its cert, http to https redirect hint, proxy env ignored, missing client IP). Questions URL, proxy, Cloudflare, proxy software; instructions screen before start; `GET /setup-check` + `./setup.sh check` / menu option 4 diagnose DNS, connection, TLS, 502/52x, redirect, wrong host and client-IP forwarding. Verified end to end: `cat install.sh | sh` from a locally built bundle and images (rc1) started all services on 3426, check passed; failure and the interactive retry/instructions/skip menu exercised in a pty. Note: the paisa-network subnet is fixed (172.28.0.0/16), so only one Paisa stack per Docker host. **14.4 Done** (mail records the negotiated TLS version per SMTP delivery and the Inbox shows "Arrived encrypted (TLS x)"; self-signed cert and SMTP greeting named after MAIL_MX_HOST; docs explain opportunistic STARTTLS; trusted cert via Cloudflare DNS token + MTA-STS deferred as optional) — released as v1.2.2. **14.3 Done** (setup questions explain themselves and link guides first, numbered choices, plain Docker-proxy question with LAN IPs, exact DNS records incl. grey-cloud mail host + MX, final records screen; 1 fix round) — released as v1.2.1. Release v1.2.0 published: workflow run 48052207616 green, both GHCR images public (amd64+arm64), bundle checksum verified. |
| 15 | Casino module (V2) | **Deferred; owner decision 2026-12-07: will be a separate service sharing paisa's login, not a module in this app (overrides Invariant 4 for the casino). No casino code in this repo.** Decided: leisure budget is user-chosen; Savings is a user-designated bank account. Open: winnings-cap formula, stake source. |
| 16 | Processing page + past data import (statements CSV/Excel/PDF, old mail export). Plan: `docs/plan/phase-16-processing-and-history.md`. | **16.1 Done** (1 fix round: polling after unmount, concurrent cached health probes, outcomes for dismissed and chained receipts, readable failure reasons, a11y). More, Processing with per-item state, retry and model-health banner; `/ai/tasks` summary/outcome/reason, `/ai/tasks/{id}/retry`, `/ai/status`. Browser verified with mocked API at 390 px. Released as v1.3.0. **16.2 Done** (1 fix round: xlsx width DoS, unmarked-amount direction per column/account type, stricter two-pass duplicate matcher, payee as description, phone preview, IST day compare, Excel serial dates, deferred/cleared raw cells, Review paging, card-payment transfer match). CSV/XLSX bank statement import with preview, mapping override, duplicates and Review group with Approve all; migration 0005. Browser verified with mocked API at 390 px. **16.3 Done** (1 fix round: preview hook-order crash, per-page headers for unruled pages (98/98 on the reviewer fixture), locked refresh with populate_existing, chunked model pages with skipped notes instead of silent loss, polling when hidden, same-page wrap merge, safe downgrade). PDF statements: pdfplumber tables, model/OCR for pages without a table, locked PDFs via documents flow; migration 0006. 16.4 next. |
