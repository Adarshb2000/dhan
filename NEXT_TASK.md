# NEXT_TASK.md — Phase 8: Dashboard, Settings, PWA & Production Serving

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first.

## FIX ROUND (2026-12-07)

The reviewer **approved** Phase 8: 399 tests, clean build, 4 services. Fix all of the following, add tests for the backend items, re-stage, and do not commit.

1. **Accidental approve/discard from a swipe on a Review card** (`SwipeActions.jsx`, `Review.jsx`).
   - In `SwipeActions` `onPointerDown`, ignore drags that start on `input, select, textarea, [contenteditable]`.
   - Disable swipe while the card is in edit or create mode.
   - Swipe-discard opens the existing in-app `Modal` confirm. Never use `window.confirm`.
2. **A far-future `to` date gives a 500** (`OverflowError` in `categories/service.py` `_day_start(date_to + 1 day)`). Return 422 when `to` or `from` is later than `date.max - 1 day`. Apply this to the dashboard range endpoints and the existing `/categories/tree/aggregated`. Test with `to=9999-12-31`.
3. **nginx resolves the backend IP only once.** Add `resolver 127.0.0.11 valid=10s;` and `set $upstream http://backend:8000;`. Then use `rewrite ^/api/(.*)$ /$1 break;` with `proxy_pass $upstream;`. Preserve the query string and the prefix stripping.
4. **nginx security headers.** Add `X-Content-Type-Options nosniff`, `Referrer-Policy strict-origin-when-cross-origin`, `X-Frame-Options DENY` and `Permissions-Policy "camera=(self), microphone=(), geolocation=()"`. The camera is needed by the Upload page. Put them in a snippet `include`d in **every** location that has its own `add_header`, or repeat them there, because a location-level `add_header` drops the server-level ones. Do not add a CSP.
5. **`frontend/Dockerfile.dockerignore`:** exclude `**/.env*`, but keep `!**/.env.example` if any build step needs it. Also add a root `.dockerignore` excluding `.git`, `**/node_modules`, `**/.venv`, `**/.env*`, `**/__pycache__`, `.worktrees`, `data`, as a fallback for the legacy builder.
6. **Currency change lock** (`auth/service.py`). Lock the user row (`SELECT ... FOR UPDATE`) before the no-transactions check. The Settings UI warns that existing budget amounts will be read in the new currency.
7. **"Add transaction" from the quick-actions menu while already on `/transactions` does nothing.** React to the `new=1` search param in an effect, open the form, then clear the param.

## Setup

Phases 1–7 are committed on `main`. Work in `.worktrees/phase-8` on branch `phase-8`, created from `main`.

- Backend: `cd backend && python3.12 -m venv .venv && .venv/bin/pip install -q -r requirements.txt -r requirements-dev.txt`, then `.venv/bin/pytest -q` against the standalone Postgres on `localhost:5432` (`paisa_test`). Do not start, stop or remove Docker containers.
- Frontend: `cd frontend && npm ci && npm run build`.
- The only new npm dependency allowed is `recharts`. `PROJECT_STATE.md` §2 already sanctions it for Phase 8. No new Python dependencies.

## Current Goal

This is the end of V1. Deliver:
- the dashboard (every figure net of splits, in the user's default currency, computed fresh)
- a settings and profile page
- a real PWA (installable; static assets cached)
- app-wide polish (toasts, error boundaries, onboarding, directional transitions)
- production serving behind nginx, **still exactly 4 containers**

## Required Reading

1. `PROJECT_STATE.md`, the whole file.
2. `docs/plan/phase-8-dashboard-pwa.md`.
3. `docs/plan/00-architecture.md` § Design System.
4. Existing services you must reuse:
   - `categories.service.aggregate_net_by_category`
   - `accounts.service.get_balances` / `balances_in_default`
   - `budgets.service.get_budget_progress` / `compute_period_bounds`
   - `currency.service`
5. Existing frontend:
   - `api/client.js` (baseURL `/api`)
   - `vite.config.js` (dev proxy strips `/api`)
   - `public/sw.js`, `public/manifest.json`, `public/icons/`
   - Phase 4 UI components (Skeleton, EmptyState, PullToRefresh, SwipeActions, haptics)
   - `pages/Dashboard.jsx` (currently a placeholder)

## Rulings

- **R1 — Fix: spend aggregation ignores currency (pre-existing bug, fix it here, at the single source).**
  - `aggregate_net_by_category` sums `component_net_amounts.net_amount` across transactions of different currencies with no conversion, so a USD expense is counted as INR in categories, budgets and (now) the dashboard.
  - Change it to sum `round(net_amount * transactions.exchange_rate, 2)` **per component**. That puts every figure in the user's default currency, using each transaction's frozen write-time rate. This matches the per-split rounding rule in §6a.
  - Same-currency data (rate 1) is unchanged, so every existing test must still pass untouched.
  - Add tests: a USD expense with a split shows the converted net in the category tree, a budget, and the dashboard.
- **R2 — Dashboard endpoints** (`app/dashboard/{router,schemas,service}.py`). All figures are in the user's default currency and computed on read. Each endpoint uses a bounded number of queries (assert this with `before_cursor_execute` counting, as `test_budgets.py` does). Use only confirmed transactions.
  - `GET /dashboard/summary?period=monthly|weekly|yearly`:
    - `spent` = sum of `aggregate_net_by_category` over the period.
    - `income` = sum of confirmed `income` `round(total_amount * exchange_rate, 2)`.
    - `net` = income − spent.
    - The same three figures for the previous period, plus `%` change. When the previous value is 0, change is `null`, never a division by zero.
    - Period bounds: weekly = ISO week (Mon–Sun) containing today; monthly = calendar month; yearly = calendar year. Implement them as a small pure helper in the dashboard service and unit-test it. `compute_period_bounds` is budget-anchored and may be reused only if its semantics match.
  - `GET /dashboard/spending-by-category?from=&to=&depth=1`: top-level (or `depth`-level) rollups from the one aggregation, using the existing path-prefix rollup approach. Never one query per node.
  - `GET /dashboard/spending-trend?months=6`: monthly net spend for the last N months (1–24).
    - Either add `aggregate_net_by_month(session, user_id, date_from, date_to)` to `categories.service` (same view, same rate rule, `GROUP BY date_trunc('month', ...)`, one query), or make one bounded call per month. The grouped function is preferred.
    - Months with no spend appear as 0.
  - `GET /dashboard/budget-progress`: every active budget via `get_budget_progress`. No re-derived math.
  - `GET /dashboard/recent?limit=10`: latest confirmed transactions in the shape of the existing transactions list item.
  - `GET /dashboard/account-balances`: via `get_balances` and `balances_in_default`. Nulls behave as in Phase 4.
  - `GET /dashboard/top-merchants?from=&to=&limit=5`: confirmed expenses grouped by normalised `description` (trimmed, case-folded), ordered by count then converted net total, with both returned.
- **R3 — Settings and profile** (extend `app/auth/` or add `app/settings/` with the same module shape; your choice, stated in your report):
  - `PATCH /auth/me` updates `name` and `date_of_birth`. The date of birth feeds Phase 6 PDF password guessing, so validate it is a real past date.
  - `default_currency` is editable **only while the user has no transactions**; otherwise 422.
    - Every stored `exchange_rate`, the Splits account currency, and all split math are relative to the default currency, so changing it later would silently corrupt history.
    - When it is changed (no transactions yet), the system Splits account's currency changes with it in the same DB transaction.
  - `POST /auth/change-password` takes `{current_password, new_password}`. Wrong current password → 400. Minimum length matches registration.
  - Data export is a disabled "coming soon" control in the UI only. No backend.
- **R4 — PWA.**
  - `manifest.json`: name, short_name, start_url `/`, display `standalone`, theme and background colours from the design tokens, icons 192/512 PNG (exist) plus a `maskable` entry. Add `apple-touch-icon` and the iOS meta tags in `index.html`.
  - **Service worker:**
    - Precache the built app shell and hashed static assets, **cache-first**. Generate the asset list at build time with a tiny Vite plugin or post-build script written by you; no workbox or other new dependency. Version the cache by build hash and delete old caches on activate.
    - **API (`/api/*`) is network-only. Never write an API response to Cache Storage.** This deviates from the plan's "network-first for API" on purpose: authenticated financial data must not persist in Cache Storage after logout or across users on a shared device.
    - Navigations are network-first, falling back to cached `index.html`.
    - Logout also clears any caches the app itself created.
  - **Offline banner:** `navigator.onLine` plus `online`/`offline` events, together with an axios interceptor that flags network errors.
  - **Install prompt:** capture `beforeinstallprompt` and offer "Install app" in Settings/More when available. On iOS, show a one-time "Add to Home Screen" hint (dismissal stored in localStorage).
- **R5 — Production serving, 4 containers.**
  - Add `nginx.conf` at the repo root as the plan specifies.
  - **Do not add an nginx container.** Make the `frontend` image multi-stage: build with node, then serve `dist/` from `nginx:alpine` using that config.
  - The config:
    - proxies `/api/` → `http://backend:8000/` (strips the prefix, like the dev proxy)
    - SPA fallback to `index.html`
    - gzip
    - long-cache immutable headers for hashed assets, `no-cache` for `index.html` and `sw.js`
    - `client_max_body_size` ≥ the backend attachment limit (Phase 5/6)
    - an SSL server block present but commented, as a Let's Encrypt placeholder
  - Keep the dev workflow: a `docker-compose.override.yml`, or a documented profile, that still runs `vite dev` with the bind mount. State in your report which one you chose.
  - The default `docker compose up` produces the production-like frontend on port 3000.
- **R6 — Frontend dashboard** (`pages/Dashboard.jsx` replaces the placeholder; `components/dashboard/*` + one CSS file). Use Recharts with the design-token colours; keep charts accessible (titles, `aria-label`s, readable on dark and light).
  - Hero: spent this month as an animated number (respect reduced motion) with vs-last-period change.
  - Horizontal account strip.
  - 6-month trend area chart.
  - Category donut with tap-for-details.
  - Budget bars (reuse the existing colour bands).
  - Recent transactions linking to their detail pages.
  - Quick actions in the existing FAB menu: Add transaction, Upload receipt, Paste SMS (a small form that posts to `/ai/sms`).
  - Skeletons while loading; EmptyState for a brand-new user.
- **R7 — App-wide polish:**
  - `ToastContext` + `Toast` component. Saved/deleted/error toasts on mutations app-wide (replace ad-hoc alerts and inline success text where present).
  - React error boundary at the layout level, with a friendly page and "Reload".
  - Directional page transitions: forward/back slide based on the BottomNav index or history direction. CSS only, reduced-motion respected.
  - First-login onboarding tour (3–5 cards). Seen-state stored in localStorage keyed by user id; no schema change.
  - Pull-to-refresh and swipe actions on any list page that still lacks them: Budgets, Tags, Splits, Review. Reuse the Phase 4 components.
  - `pages/Settings.jsx` (route `/settings`, linked from More): profile, currency (disabled with an explanation once transactions exist), change password, theme toggle (existing ThemeContext), install app, export (disabled), logout.

## Tests (backend)

1. R1 currency fix: mixed-currency category totals, budgets and dashboard spend are all in the default currency. Every existing test passes unchanged.
2. Summary: spent net of splits; income; net; previous-period comparison; null % when previous is 0; period-bounds helper unit tests (month and year boundaries, ISO week across a year end).
3. Spending-by-category rollup matches the category tree endpoint for the same range.
4. Trend: N months, zero-filled, one query (or bounded), correct month bucketing at UTC boundaries.
5. Top merchants: normalisation, ordering, limit.
6. Account balances and budget progress match their existing endpoints.
7. Query-count bounds for each dashboard endpoint.
8. Settings: profile update; DOB validation; currency change allowed with no transactions (Splits account currency follows) and 422 otherwise; change-password success, wrong current password, and that the new password logs in.
9. Cross-user isolation on every new endpoint.

## Constraints

- No schema change or migration. Invariants 1–4 hold. Exactly 4 compose services.
- All spend figures come from the single aggregation source (after the R1 fix). No new spend SQL elsewhere.
- No float money in the backend. The frontend does display formatting only.
- No new npm deps except `recharts`; no new Python deps. Vanilla CSS with existing tokens. Reduced motion respected.
- No casino (Phase 9 is deferred by the owner).
- Do not touch `PROJECT_SUMMARY.md`, `docs/plan/**`, `PROJECT_STATE.md`, `NEXT_TASK.md`, `.claude/`, `.opencode/`.

## Verification

1. `pytest` green and `npm run build` clean.
2. `docker compose config` validates and lists exactly 4 services. Do not run `up`.
3. Run nginx config syntax check if feasible without Docker (skip and say so if not).
4. Self-review the diff against the Rulings and Constraints.

## When Done

`git add -A` in `.worktrees/phase-8`. **Do not commit.**
