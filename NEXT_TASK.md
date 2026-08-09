# NEXT_TASK.md — Phase 2: Accounts & Transactions

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first.

## REJECTED — Round 1 Review Feedback

Staged diff reviewed and unstaged. Rest of this file is unchanged (still your
scope) — fix the two items below, re-run the Verification checklist, and
re-stage.

1. **Bug — `status` param shadows the `status` module.** `backend/app/transactions/router.py:95` declares `status: Literal[...] | None = None` as a query param in `list_transactions`. That name binds for the whole function body, so `backend/app/transactions/router.py:110` (`status_code=status.HTTP_422_UNPROCESSABLE_ENTITY`) resolves `status` to the query param, not the `fastapi.status` module. Concrete failure: `GET /transactions?tag_ids=not-a-uuid` hits the except branch and raises `AttributeError` on `None.HTTP_422_UNPROCESSABLE_ENTITY` (or on a str, if a status filter is also passed) → unhandled 500 instead of the intended 422. Rename the query param (e.g. `tx_status`) and keep `filters=TransactionFilters(..., status=tx_status)`, or alias the import (`from fastapi import status as http_status`) and use that in the exception.
2. **Spec deviation — pagination defaults.** `NEXT_TASK.md` §C.10 (now below) says `per_page` default 50, max 200. `backend/app/transactions/router.py:88` implements `Query(default=20, ge=1, le=100)`. Match the spec numbers exactly.

Everything else reviewed clean: balance-on-read invariant held (no column write, `get_balances` is single-query), leg/component/category/tag validation matches §6a, filters use `EXISTS` subqueries (no row multiplication), soft-delete-only on accounts, no schema changes, tests are substantial. Two minor, non-blocking notes for your judgment, no re-review needed just for these: `color: #fff` in `Accounts.css`/`Transactions.css` FAB icon isn't a design-system token (nearest is `--text-primary`); `client.js`/`AuthContext.jsx` interceptor logic was moved to module scope to fix a real Phase 1 race condition (auth header missing on first request after hard navigation) — legitimate fix, but it does touch Phase-1 files, flagging per the "don't rewrite Phase 1" constraint in case it wasn't intentional.

## Current Goal

Ship full CRUD for **accounts** (balance computed on read, never stored) and **transactions** (with line-item components, transfers, and advanced filtering), plus the React pages that drive them: Accounts grid + detail, Transactions list + filters + search, multi-step Transaction form, Transaction detail.

## Required Reading (in this order)

1. `PROJECT_STATE.md` — the rules you are reviewed against. §6 (resolved discrepancies) and §6a (cross-module contracts) are binding for this phase.
2. `PROJECT_SUMMARY.md` — the four invariants.
3. `docs/plan/phase-2-accounts-transactions.md` — the phase scope.
4. `docs/plan/00-architecture.md` — §"Two Fixed Design Decisions" (the balance SQL), §Project Structure, §Design System.
5. `docs/plan/01-database-schema.md` — `accounts`, `transactions`, `transaction_components`, `tags`, `transaction_tags`, `categories`. **Authoritative; do not invent columns.**

Do not load other phase docs. Phase 1 code is already in the repo (commit `fcba0f5`) — read it and match its style; do not rewrite it.

---

## Action Items

### A. Accounts module — `backend/app/accounts/`

Files: `__init__.py`, `schemas.py`, `service.py`, `router.py`. Router = HTTP only; service = no FastAPI types.

1. **`service.py::get_account_balance(session, account_id) -> Decimal`** — the single source of truth (`PROJECT_STATE.md` §6a). Implement exactly the SQL in `00-architecture.md` §1: `opening_balance + SUM(total_amount WHERE destination_account_id = a.id) − SUM(total_amount WHERE source_account_id = a.id)`, filtered to `status = 'confirmed'`.
2. **`service.py::get_balances(session, account_ids) -> dict[UUID, Decimal]`** — the same aggregate for many accounts in **one** query. `GET /accounts` uses this. A per-row loop over `get_account_balance` is an automatic rejection (N+1).
3. Endpoints, all mounted at `/accounts` in `main.py`, all requiring `get_current_user`:
   - `POST /accounts` — fields: `name`, `type`, `currency`, `last_four_digits`, `bank_name`, `opening_balance`, `icon`. Reject `type="splits"` (system-only, created by the registration seeder).
   - `GET /accounts` — active accounts + balance each. Query param `include_inactive: bool = False`.
   - `GET /accounts/{id}` — account + balance + the 20 most recent transactions touching it (either leg), newest first.
   - `PUT /accounts/{id}` — partial update. `type` on the seeded Splits account is immutable.
   - `DELETE /accounts/{id}` — **soft delete only** (`is_active = False`). Never `session.delete()`. Refuse to soft-delete the Splits account.
4. **Hard check: no balance is ever written to a column.** Balance appears only in response schemas.

### B. Transactions module — `backend/app/transactions/`

Files: `__init__.py`, `schemas.py`, `service.py`, `filters.py`, `router.py`.

5. **`POST /transactions`** — creates the transaction and its components in one DB transaction. Validation, all in `service.py`:
   - `total_amount > 0`.
   - Account legs by type (`PROJECT_STATE.md` §6a): `expense` → `source_account_id` required, `destination_account_id` must be null; `income` → destination required, source null; `transfer` → both required and **must differ**. `casino_bet` is rejected in V1.
   - `expense`/`income`: ≥1 component, and `sum(components.amount) == total_amount` compared as `Decimal` quantized to 2dp — exact equality, no epsilon.
   - `transfer`: components must be empty.
   - Every `category_id` must exist, belong to the caller, and have `is_leaf = True`.
   - Every referenced account must belong to the caller and be active.
   - Optional `tag_ids` → `transaction_tags` rows; tags must belong to the caller.
   - **No balance write of any kind.**
6. **`GET /transactions`** — filtered, paginated list. Response envelope: `{ items, page, per_page, total, total_pages }`.
7. **`GET /transactions/{id}`** — detail: transaction + components (**gross** `amount`, with category id/name/path) + tags. **No split fields** — splits are Phase 4.
8. **`PUT /transactions/{id}`** — full replace of components when `components` is supplied (delete-and-recreate inside one transaction); same validation set as create. `tag_ids`, when supplied, replaces the tag set.
9. **`DELETE /transactions/{id}`** — hard delete; components and tag links go via `cascade="all, delete-orphan"`. (`status='discarded'` belongs to the Phase 7 review queue — do not use it here.)

### C. Filters — `backend/app/transactions/filters.py`

10. One reusable function/dependency building the `WHERE` clause from: `date_from`, `date_to`, `amount_min`, `amount_max`, `account_id` (matches **either** leg), `category_id`, `type`, `status`, `search`, `tag_ids`.
    - `category_id` — resolve the category's `path`, then match components whose category `path` is that path or starts with `path + '/'` (materialized-path prefix, so children are included).
    - `search` — `ILIKE '%term%'` across `description` **and** `notes`.
    - `tag_ids` — transaction has **any** of the given tags.
    - Pagination `page` (≥1), `per_page` (default 50, max 200); `sort_by` ∈ {`date`, `amount`}, `sort_dir` ∈ {`asc`, `desc`}, default `date desc`.
    - Joins to components/tags must not multiply rows — use `EXISTS` subqueries or `DISTINCT`, and make sure `total` counts transactions, not join rows.

### D. Read-only support endpoints (explicitly in scope — see `PROJECT_STATE.md` §6)

11. `backend/app/categories/` — `router.py` + `service.py` only, one endpoint: `GET /categories` returning the caller's full tree flat (`id`, `name`, `parent_id`, `path`, `level`, `sort_order`, `is_leaf`), ordered by `path`. **No POST/PUT/DELETE, no reorder, no aggregation** — that is Phase 3.
12. `backend/app/tags/` — `router.py` + `service.py` only, one endpoint: `GET /tags` (`id`, `name`, `color`). **No mutations** — Phase 3.
13. Mount all four routers in `main.py` with the existing `include_router(..., prefix=..., tags=[...])` pattern.

### E. Frontend

API clients under `frontend/src/api/` — one module per backend module: `accounts.js`, `transactions.js`, `categories.js`, `tags.js`. They use the existing `client.js` axios instance (auth header is already wired by `AuthContext`). No `fetch()`, no second axios instance.

14. **`pages/Accounts.jsx`** (replace the Placeholder) — grid of `components/accounts/AccountCard.jsx` (name, type icon, balance, `••••1234`, colour-coded by type), floating "+" button, `components/accounts/AccountForm.jsx` modal for create/edit with a currency selector.
15. **`pages/AccountDetail.jsx`** — summary header (balance, type, bank), recent transactions for that account, edit button. Route `/accounts/:id`.
16. **`pages/Transactions.jsx`** (replace the Placeholder) — `components/transactions/TransactionList.jsx` grouped by date (amount, description, category badge, account), `TransactionFilters.jsx` as an expandable panel (basic: date range + type; advanced: the rest), `SearchBar.jsx` debounced ~300 ms, floating "+" button.
17. **`components/transactions/TransactionForm.jsx`** — 3 steps: (1) amount, description, date, account, type; (2) components via `ComponentEditor.jsx` (add/remove line items, each amount + leaf-category picker + description; default = one component pre-filled with the full amount) — if type is `transfer`, show a destination-account picker instead of components; (3) tags + notes. Show a live "components must total X" indicator and block submit while they disagree.
18. **`components/transactions/CategoryPicker.jsx`** — tree selector over `GET /categories`, only leaves selectable.
19. **`pages/TransactionDetail.jsx`** — full detail, components breakdown (gross), tags, edit/delete. Route `/transactions/:id`.
20. Register the two new routes in `App.jsx` inside the existing `RequireAuth`/`AppShell` layout route.
21. Styling: **vanilla CSS only**, one co-located `.css` file per component directory, reusing the tokens and utility classes already in `src/index.css` (`--space-*`, `--radius-*`, `.glass`, `.btn`, `.page-container`, `.animate-*`). No new colour literals outside the token set, no CSS framework, no CSS-in-JS.

---

## Constraints (violating any of these = rejection)

- **No `current_balance`, no balance cache, no balance column, no trigger.** Balance is computed on read, every time.
- **No `SUM(transaction_components.amount)` as a spending figure.** Phase 2 doesn't need spending totals at all — do not add any. (Phase 3 adds them via the `component_net_amounts` view.)
- **No schema change.** Every table this phase needs already exists from the Phase 1 migration. If you genuinely believe a column is missing, stop and report it — do not write a migration.
- **All DB access async** (`AsyncSession`, `await session.execute(...)`). No sync `Session`, no blocking I/O in handlers.
- **Module shape:** `router.py` / `schemas.py` / `service.py` (+ `filters.py` for transactions). Routers hold no business logic; services import no FastAPI types.
- **Scope by user on every query**; other users' rows are 404.
- **No Phase 3+ work:** no category mutations, no tag CRUD, no budgets, no splits, no currency conversion, no AI fields in the UI.
- Do not touch `PROJECT_SUMMARY.md`, `docs/plan/**`, `PROJECT_STATE.md`, `.claude/`, `.opencode/`.
- Do not rename or restructure Phase 1 files.

## Verification Before You Stage

1. `docker compose up --build` → 4 services healthy.
2. Register a fresh user → `GET /accounts` shows only the seeded Splits account.
3. Create an HDFC savings account (opening 10000) and an ICICI credit card. Balances read 10000 / 0.
4. Create a ₹450 expense from HDFC with 3 components (200/150/100) → 201. HDFC balance is now 9550, **with nothing written to `accounts`**.
5. Post the same expense with components summing to 449 → 4xx with a clear message.
6. Create a ₹1000 transfer HDFC → ICICI → HDFC 8550, ICICI 1000.
7. Exercise every filter (date range, amount range, account, category incl. a parent category picking up child components, type, status, search, tag_ids) and both sort orders + pagination.
8. `DELETE /accounts/{id}` → row still present with `is_active = false`; it disappears from `GET /accounts` and returns under `?include_inactive=true`.
9. Frontend: create/edit/delete an account and a multi-component transaction end-to-end; filters and debounced search work; detail pages render.
10. Confirm no other user's data is reachable with a second account's token.

## When Done

`git add` your work. **Do not commit** — the architect reviews the staged diff and writes the commit.
