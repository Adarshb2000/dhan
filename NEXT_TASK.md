# NEXT_TASK.md — Phase 4: Splits, Multi-Currency & UI Polish

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first.

## REJECTED — Round 4 Review Feedback (2026-12-07)

The round-3 lock is verified fixed. One regression remains: **round-2 blocker 1 is back** through the effective-value compare. `_guard_split_locks` treats equal components as "no change", but `update_transaction` still runs the delete/re-insert block whenever `components` is in the body. Splits get orphaned (`component_id` NULL) and net goes back to gross. Reproduced with a full-object resend on both settled and unsettled splits.

**Ruling:** on a transaction with any split, compare components as the multiset of `(category_id, amount, description)`.
- **Equal:** remove `components` from the update **before** the replace block, so no row is deleted.
- **Different, including description only:** 409, as before.

Tests:
- Full-object resend with unchanged components on a transaction with an **unsettled** split returns 200. `net_amount` is still 750.00 and the split's `component_id` is unchanged.
- The same on a **settled** split.
- Same components with a changed component description returns 409.

## REJECTED — Round 3 Review Feedback (2026-12-07)

All 14 round-2 items were verified fixed. Unstaged again for one blocker plus two nits. Fix them, test, and re-stage.

1. **Blocker: a transaction with a settled split can still be repriced or moved.** Reproduced: a USD expense with a settled $10 split. `PUT {"exchange_rate": "90"}` moves the Splits balance from 0 to 68.77. Moving it to an INR account moves it to −821.23.
   **Ruling, a general rule rather than per-field patches:** a transaction with **any settled split** is ledger-locked. Any `PUT` that changes an effective value of `total_amount`, `currency`, `exchange_rate`, `type`, `source_account_id`, `destination_account_id` or `components` returns **409** ("has a settled split; its amounts are locked"). `description`, `date`, `notes`, tags and `status`-neutral fields stay editable. Compare *effective* values, so resending an unchanged value is not a change. Reuse the settled-split count query from `delete_transaction`. Add a test that covers rate, currency+account, account alone and type, plus a test that a description edit still returns 200.
   Frontend: when `transaction.splits.some(s => s.is_settled)`, disable amount, type, both account pickers, the rate field and components, and show the reason once.
2. **Nit:** with **any** split (settled or not), block **every** `type` change (409), not only the change to `transfer`.
3. **Nit:** `PullToRefresh` needs a direction lock. Decide on the first `touchmove`, and engage only if `|dy| > |dx|` and `dy > 0`. Otherwise ignore the whole gesture, so a horizontal row swipe that drifts downward never refreshes.

## REJECTED — Round 2 Review Feedback (2026-12-07)

Staged diff reviewed and unstaged (`git restore --staged .`; working tree untouched). Tests passed (128) and the build was clean. These findings were reproduced against real requests. Fix **all** of them, add a test for every backend item, re-verify, and re-stage the whole phase.

**Blockers**
1. **Editing a transaction strips its splits off their components** (`transactions/service.py` `update_transaction`, ~L376). Replacing components orphans `splits.component_id` (set to NULL), so net goes back to gross, which breaks Invariant 2. The frontend always sends `components` on edit (`TransactionForm.jsx` ~L163).
   **Ruling:** if the transaction has any splits, a request that supplies `components` returns **409** ("remove its splits before changing its line items"). Changing `total_amount` requires `components` (the sum rule), so that is covered by the same 409. Frontend: send `components` only when the user actually changed them. When the transaction has splits, render the components read-only in the form with that explanation.
2. **Deleting a transaction with a settled split corrupts the Splits balance** (`delete_transaction`, ~L399). Splits cascade away but the settlement transfer stays (balance becomes −250). **Ruling:** 409 if any split on the transaction `is_settled`. Deleting with only unsettled splits stays allowed (they cascade, and balance and aggregation return).

**Should-fix (all required this round)**
3. `PUT` with `"exchange_rate": null` gives a 500 (NotNullViolation). Treat an explicit null as "not supplied".
4. Rounding mismatch leaves a cent in the Splits account. Round **per split** inside the SUM: `func.round(Split.amount * Transaction.exchange_rate, 2)` in `_balance_stmt`'s split delta **and** in `splits/service.py::summary()`. That way it matches `settle()`'s per-split rounding. Test with rate 83.123456 and two $10 splits: Splits balance is exactly 0 after settling both.
5. Concurrent settles can double-book. Lock the split row (`with_for_update()`) in the lookups used by `settle()` and `DELETE /splits/{id}`.
6. Account reads never commit FX rates they fetch, and one missing rate gives a 503 for the whole list. **Ruling:** the account read handlers commit after rate resolution. `AccountOut.balance_in_default` becomes `Decimal | None`. It is `None` when the rate is unavailable (`RateUnavailable`/503 condition), and the list still returns 200. The frontend shows the native amount only when it is null, and excludes that account from the default-currency total with a small "excl. N accounts without a rate" note.
7. Account currency is still mutable after transactions exist. **Ruling:** `PATCH /accounts/{id}` changing `currency` returns 422 if the account has any transaction on either leg, and always for `type='splits'`. `AccountForm`'s `CurrencyPicker` is read-only in edit mode.
8. Pull-to-refresh almost certainly never fires on touch. `touch-action: pan-y` lets the browser take the vertical pan and fire `pointercancel`. Fix it per the reviewer: at `scrollTop === 0` with a downward drag, use non-passive `touchstart`/`touchmove` (preventDefault only while pulling), or toggle `touch-action` dynamically. Keep pointer events for swipe rows (they are unaffected).
9. Transfers report net 0 in the detail view. **Ruling:** splits on `transfer` transactions are rejected with 422 at split creation. Detail `net_amount` for a component-less transaction = `total_amount`.
10. There is no test for round-1 fix 1 (settle into a different-currency account → 422). Add one.

**Nits (do these too, they are cheap)**
11. The settlement transfer's `date` = `settled_date`, not `now()`.
12. `settle()` rejects an inactive settlement account (422), matching normal transactions.
13. `get_rate`'s stale fallback also tries the inverse pair.
14. Guard the bulk insert against an empty `rates` dict from the API.

Known V2 limitation (no action): the settlement transfer itself can still be edited or deleted, which brings back the receivable. Fixing that needs a link column. The architect records it in `PROJECT_STATE.md`.

## STATUS CHECK — 2026-12-07 (architect, before Round 2 review)

Your unstaged working tree in `.worktrees/phase-4` already appears to address
Round 1 findings **1, 2, 3 and 5**:
- 1: `splits/service.py::settle()` rejects a settlement account whose currency differs from the Splits account (R3), and books the transfer in the Splits account's currency.
- 2: `transactions/service.py` has `_check_leg_currency` (R3/R4) and `_resolve_exchange_rate` (§16); the schemas carry `exchange_rate`.
- 3: `AccountOut.balance_in_default` exists.
- 5: `test_transactions.py` has the currency/exchange-rate tests.

These have **not** been verified by a test run: the DB was unreachable during the check (the Docker daemon was not running).

**Remaining work:**
1. **Finding 4: all of Section D (Frontend, items 19–24).** Not started. Zero files under `frontend/` changed. This is the main job.
2. Start the stack (`docker compose up -d postgres`) and run the full backend suite. It must be green.
3. Run the Verification checklist end to end, then `git add .` the **whole** phase (backend + frontend) in one go. Do not commit.

Do not re-open the backend design. Fix backend code only if a test fails.

## REJECTED — Round 1 Review Feedback

Staged diff (`.worktrees/phase-4`, base `246408a`) reviewed and unstaged
(`git restore --staged .` — working tree left as-is, nothing discarded).
Rest of this file is unchanged (still your scope). Fix everything below,
re-run the Verification checklist, and re-stage.

1. **Bug — cross-currency settlement corrupts the Splits account balance.**
   `backend/app/splits/service.py::settle()` (~line 271) builds the ledger
   transfer with `currency=account.currency` and `total_amount` = the split
   amount converted into the *settlement account's* currency. But one leg of
   that transfer is always the Splits account, whose currency is the user's
   `default_currency` (`backend/app/auth/seed.py:138`) — not necessarily
   `account.currency`. `accounts/service.py::_balance_stmt` sums
   `total_amount` for both legs with **no per-account conversion**, on the
   assumption (true everywhere else) that a transaction's currency equals
   both leg accounts' currency. Concrete failure: default currency INR,
   settle a ₹250 `owed_to_me` split into a USD account → the transfer books
   ~$3 as `total_amount`, so the Splits account's balance lands at
   `250 − 3 = 247`, not `0` as required by Verification step 4. Either
   reject cross-currency settlement the same way R3 rejects cross-currency
   transfers, or book the transfer in the Splits account's own currency and
   let the settlement-account leg's amount be resolved the way a normal
   cross-currency transfer would be — but a normal transfer between
   different-currency accounts is supposed to be a 422 (R3), so the former
   is almost certainly the right call. State your reasoning in a comment
   either way.

2. **Bug — R3/R4 currency validation and exchange-rate resolution (§15,
   §16) are entirely absent from `backend/app/transactions/service.py`.**
   `create_transaction` (line 144) and `update_transaction` (line 202)
   never check that `data.currency` matches the currency of the account on
   the transaction's leg, never reject a transfer between two
   different-currency accounts, and never resolve/store `exchange_rate` —
   `Transaction(...)` is constructed at line 155 with no `exchange_rate=`
   at all. `TransactionCreate`/`TransactionUpdate` in `schemas.py` don't
   even have an `exchange_rate` field. Concrete failure: create an expense
   with `currency="USD"` against an INR account, or a transfer between an
   INR and a USD account — both are accepted with no 422, silently
   corrupting both accounts' balances the same way as finding 1, since
   `_balance_stmt` trusts leg-currency consistency it never enforces. R3
   and R4 are both explicitly "getting either wrong is a rejection" in this
   file's own ruling section — implement them per §15/§16 exactly.

3. **Missing — `AccountOut.balance_in_default` (§18).** Not present in
   `backend/app/accounts/schemas.py`, and no single-pass rate resolution
   over the distinct currencies in a list response was added.

4. **Missing — all of Section D (Frontend, items 19–24).** The staged diff
   touches zero files under `frontend/`: no `SplitEditor.jsx`, `Splits.jsx`,
   `PersonSummary.jsx`, `CurrencyPicker.jsx`, `frontend/src/utils/money.js`,
   `Skeleton.jsx`, `EmptyState.jsx`, `PullToRefresh.jsx`, `haptics.js`,
   swipe actions, or page transitions. This is not optional polish — gross
   vs. net visibility in the transaction UI is called out in §19 as "the
   point of the phase, not decoration," and none of it shipped.

5. **Missing — `test_transactions.py` additions (§27).** Not in the staged
   diff. Given finding 2, there's currently nothing to test — write these
   once the currency validation and exchange-rate resolution exist.

Everything else reviewed clean: R1 (splits balance delta) and R2
(settlement-as-ledger-event, DELETE/settle idempotency) are both correctly
implemented in `accounts/service.py` and `splits/service.py` for the
same-currency case; component over-split capping (§7), `component_id`
auto-resolution, and the single-query `/splits/summary` aggregation all
match spec; `currency/service.py`'s cache/stale/inverse fallback chain
(§A2–4) is sound and does no float arithmetic. The two bugs above are both
instances of the same root cause — nothing in this codebase enforces "a
transaction's currency matches its leg accounts' currency" — so fixing
finding 2 first may make finding 1 straightforward (settle() can then reuse
the same validation/rejection path instead of inventing its own).

## Setup (do this before anything else)

Phase 3 is on branch `phase-3` (commit `246408a`) and is **not** merged into `main`. Branch Phase 4 off Phase 3:

```
git worktree add .worktrees/phase-4 -b phase-4 phase-3
```

Then copy the current `PROJECT_STATE.md` and this `NEXT_TASK.md` from the main checkout into that worktree — the committed copies inside `phase-3` are stale. Work entirely inside `.worktrees/phase-4`.

## Current Goal

Ship bill splitting with settlement that lands in the ledger, multi-currency accounts and transactions backed by a cached Frankfurter rate table, gross-vs-net made visible in the transaction UI, and the mobile polish pass (skeletons, empty states, swipe actions, pull-to-refresh, haptics, page transitions).

## Required Reading (in this order)

1. `PROJECT_STATE.md` — the rules you are reviewed against. §6 (resolved discrepancies) and §6a (cross-module contracts) contain four architect rulings that override the phase plan where they conflict. **They are binding; the phase plan is not, where they disagree.**
2. `PROJECT_SUMMARY.md` — the four invariants. Invariants 1 (balances computed) and 2 (totals net of splits) are both load-bearing this phase.
3. `docs/plan/phase-4-splits-currency.md` — the phase scope.
4. `docs/plan/01-database-schema.md` — `splits`, `currency_rates`, `transactions` (`currency`, `exchange_rate`), `accounts.currency`, and the `component_net_amounts` view DDL. **Authoritative; do not invent columns, do not add columns.**
5. `docs/plan/00-architecture.md` — §"Two Fixed Design Decisions" (why `i_owe` is not netted), §Project Structure, §Design System.

Do not load other phase docs. Phase 1–3 code is in the branch — read it, match its style, do not rewrite it.

---

## The four rulings you must implement (read before writing code)

The phase plan is under-specified in four places. `PROJECT_STATE.md` §6/§6a records the resolutions; here they are in one place, because getting any of them wrong is a rejection.

**R1 — Splits account balance.** `splits` rows are not transactions, so Phase 2's balance formula cannot see them. Extend `_balance_stmt` in `app/accounts/service.py` with a split-delta term that applies **only** to accounts with `type = 'splits'`. Still one query, still computed on read, still no stored balance. Delta = `SUM(owed_to_me) − SUM(i_owe)` over the user's splits (join `splits → transactions` for user scoping), each amount multiplied by its parent transaction's `exchange_rate` so the delta lands in the user's default currency.

**R2 — Settlement is a ledger event.** `POST /splits/{id}/settle` flips `is_settled`/`settled_date` **and** writes a confirmed `transfer` transaction. Because of that, the R1 delta counts **all** splits, settled or not — the transfer is what cancels a settled one. A settled split is immutable (`DELETE` → 409); there is no unsettle in V1.

**R3 — No cross-currency transfers.** The schema has no per-leg destination amount and `exchange_rate` means "to the user's default currency", so a transfer between accounts of different currencies is a **422**. Do not repurpose `exchange_rate` as a transfer rate. Do not add a column.

**R4 — Currency of a transaction follows its account.** `expense` → source account's currency; `income` → destination's; `transfer` → both (which must match, per R3). 422 otherwise. Balances sum in the account's own currency with no rate math; conversion to the default currency happens in the response schema.

---

## Action Items

### A. Currency module — `backend/app/currency/` (new package; do this first, splits and transactions both depend on it)

Files: `__init__.py`, `schemas.py`, `service.py`, `router.py`. (`00-architecture.md` omits `schemas.py` here; add it anyway — see `PROJECT_STATE.md` §6.)

1. **`config.py`** — add `currency_api_url: str = "https://api.frankfurter.app"`. Add the matching line to `.env.example`. No secret, no key — Frankfurter is unauthenticated.

2. **`service.py::fetch_latest_rates(base: str) -> dict[str, Decimal]`** — the **only** outbound HTTP call in the codebase. `httpx.AsyncClient` (already in `requirements.txt` — **no new dependencies this phase**), `GET {currency_api_url}/latest?from={base}`, short timeout (5s), returns the `rates` dict as `Decimal`. Never parse rates through `float`. Raise a typed `RateFetchError` on any transport/HTTP/parse failure — do not let `httpx` exceptions escape the module.

3. **`service.py::get_rate(session, base, target) -> Decimal`** —
   - `base == target` → `Decimal("1")`, no query, no fetch.
   - Look for a `currency_rates` row for the pair with `fetched_at >= today's UTC midnight`. Hit → return it.
   - Miss → `fetch_latest_rates(base)`, persist **every** returned pair in one bulk insert with `fetched_at =` today's UTC midnight (`ON CONFLICT (base_currency, target_currency, fetched_at) DO UPDATE`), then return the requested one. Writing UTC midnight rather than `now()` is what makes the unique constraint mean "one row per pair per day" — say so in a comment.
   - Fetch failed → fall back to the **most recent cached row** for the pair and mark it stale in the caller-visible response. No cached row at all → raise `RateUnavailable`, which the router maps to **503**. **Never return 1.0 for differing currencies.**
   - If the API has no row for the pair but the inverse is cached, use `1 / inverse_rate`. Round to 6 dp (the column is `DECIMAL(12,6)`).

4. **`service.py::convert(session, amount, from_currency, to_currency) -> Decimal`** — `amount * get_rate(...)`, quantized to 2 dp, `ROUND_HALF_UP`. This and `get_rate` are the only FX math in the app (`PROJECT_STATE.md` §6a).

5. **`GET /currency/rates?base=INR`** — `{base, date, rates: {...}, stale: bool}`. Base defaults to the caller's `default_currency`. Auth-scoped like every other endpoint.
   **`GET /currency/convert?amount=&from=&to=`** — `{amount, from, to, rate, converted}`. Thin wrapper over §4.

6. Mount in `main.py`: `app.include_router(currency_router, prefix="/currency", tags=["currency"])`.

### B. Splits module — `backend/app/splits/` (new package)

Files: `__init__.py`, `schemas.py`, `service.py`, `router.py`. One router with **no prefix** and full paths inside (it serves both `/transactions/{id}/splits` and `/splits/...`); mount as `app.include_router(splits_router, tags=["splits"])`. **Declare `/splits/summary` before any `/splits/{split_id}` route** or the literal path gets swallowed by the UUID param.

7. **`POST /transactions/{transaction_id}/splits`** — body `{person_name, amount, type, component_id?, notes?}`.
   - Transaction must belong to the caller (404 otherwise). `component_id`, when given, must belong to that transaction (404).
   - **`component_id` resolution:** omitted + transaction has exactly one component → attach to it. Omitted + more than one component → **422** (`owed_to_me` splits that hang off no component net against nothing — the view joins on `component_id`). Omitted + no components (income/transfer) → leave null.
   - `amount > 0`. **`SUM(owed_to_me)` on a component must never exceed that component's `amount`** → 422; a negative `net_amount` would corrupt every aggregation downstream. Same check against `total_amount` for component-less splits.
   - `person_name` is stripped on write; `min_length=1`, `max_length=100`.
   - `type` ∈ {`owed_to_me`, `i_owe`}. `is_settled` starts `False`.

8. **`GET /transactions/{transaction_id}/splits`** — the transaction's splits. 404 if not the caller's.

9. **`GET /splits/summary`** — one row per person over **unsettled** splits: `{person_name, owed_to_me, i_owe, net, split_count}`, plus a top-level `{total_owed_to_me, total_i_owe, net}`. **One grouped query** — no per-person query. Group by exact `person_name` (stripped on write); state in a comment that casing is not folded. Amounts converted to the user's default currency via each transaction's `exchange_rate`.

10. **`GET /splits?person_name=&is_settled=`** — flat list for the person drill-down, newest transaction first, joined to give `{id, transaction_id, transaction_description, transaction_date, component_id, person_name, amount, currency, type, is_settled, settled_date, notes}`. Scoped by the caller through `transactions.user_id`.

11. **`POST /splits/{split_id}/settle`** — body `{account_id, settled_date?}` (default today, UTC).
    - 404 if the split or the account isn't the caller's. **409** if already settled.
    - Sets `is_settled = True`, `settled_date`.
    - Writes one confirmed `transfer` transaction, amount = the split amount converted into the settlement account's currency (§A4), description `"Split settlement — {person_name}"`, `ai_source = 'manual'`, no components:
      - `owed_to_me` → `source_account_id` = the Splits account, `destination_account_id` = `account_id`.
      - `i_owe` → the reverse.
    - Both writes in **one DB transaction** — a settled flag without its transfer permanently corrupts the Splits balance.
    - The user's Splits account is found by `type = 'splits'` (auto-created at signup). If it is missing, 409 with a clear message; do not create one here.
    - Returns the updated split plus the created transaction's id.

12. **`DELETE /splits/{split_id}`** — 204. **409 if `is_settled`** (R2 — the settlement transfer cannot be reversed, no link column exists). 404 if not the caller's.

13. **Balance integration** — `app/accounts/service.py::_balance_stmt` gains the R1 split-delta term, applied via `CASE WHEN Account.type = 'splits' THEN ... ELSE 0 END` inside the same single query. **Do not add a second query, a loop, or a splits-specific balance function.** `get_account_balance`/`get_balances` stay the single source of truth (`PROJECT_STATE.md` §6a). This is a sanctioned edit to a Phase 2 file.

### C. Transactions — currency + gross/net exposure (edits to Phase 2/3 files, sanctioned)

14. **`schemas.py`** — `TransactionCreate`/`TransactionUpdate` gain optional `exchange_rate: Decimal | None` (explicit override; `gt=0`). `ComponentOut` gains `net_amount: Decimal`. `TransactionDetailOut` gains `splits: list[SplitOut]`, `gross_amount: Decimal` (= `total_amount`) and `net_amount: Decimal` (gross − `owed_to_me` on this transaction). `TransactionOut` gains `exchange_rate` and `amount_in_default: Decimal`.

15. **`service.py` currency validation (R4)** — on create and update, the transaction's `currency` must equal the currency of the account on its leg (`expense` → source, `income` → destination, `transfer` → both). 422 otherwise, with a message naming both currencies. **Cross-currency transfer → 422 (R3)**, message: record the two legs as separate transactions.

16. **`exchange_rate` resolution** — if the caller supplies it, use it verbatim. Otherwise: `currency == user.default_currency` → `1.0`; else `currency_service.get_rate(session, currency, user.default_currency)`. If that raises `RateUnavailable`, return **422** asking for an explicit `exchange_rate` — never book at 1.0. Resolved **once at write time**; an update that does not change `currency` must **not** re-resolve it (historical rates are frozen — say so in a comment).

17. **`net_amount` comes from the view, never from arithmetic over `splits`.** The detail endpoint reads `component_net_amounts` for the transaction's components in one query and returns both `net_amount` and `gross_amount` per component. `SUM(transaction_components.amount)` as a spend figure remains an automatic rejection.

18. **Accounts responses** — `AccountOut` gains `balance_in_default: Decimal` alongside the existing `balance` (which stays in the account's own currency). List endpoints resolve the needed rates in **one** pass over the distinct currencies present — not one `get_rate` call per account.

### D. Frontend

API clients: add `frontend/src/api/splits.js` and `currency.js`; extend `transactions.js`/`accounts.js` as needed. Existing `client.js` axios instance only — no `fetch()`, no second instance.

19. **`components/splits/SplitEditor.jsx` + `Splits.css`** — mounted in `TransactionDetail.jsx` (and reachable from `TransactionForm.jsx` after save). "Split this" → rows of `{person, amount, type, component}`; the component selector is required when the transaction has more than one component (mirror the §7 rule client-side so the user gets a field-level error, not a 422 toast). Shows **gross paid** and **net counted toward your budget** side by side with a one-line explanation — this visibility is the point of the phase, not decoration.

20. **`pages/Splits.jsx`** (new route `/splits`) + `components/splits/PersonSummary.jsx` — list of people with net balance from `GET /splits/summary`, each expandable to that person's splits (`GET /splits?person_name=`), "Settle" opening an account picker and calling `POST /splits/{id}/settle`. Settled splits render disabled with their settled date, no delete affordance (the API returns 409).

21. **`components/ui/CurrencyPicker.jsx`** — reused by `AccountForm.jsx` (already has a currency `<select>` — replace it, do not add a second one) and `TransactionForm.jsx`. In `TransactionForm`, the currency follows the selected account and is read-only (R4); when it differs from the user's default, show the fetched rate and an editable `exchange_rate` field with the converted amount underneath, live.

22. **Currency display** — one helper `frontend/src/utils/money.js` (`formatMoney(amount, currency)`), used everywhere. Lists showing mixed-currency accounts show the native amount with the default-currency figure secondary. No `Intl` locale guessing per component; one helper, one place.

23. **Routes & nav** — add `/splits` to `App.jsx` inside the existing `RequireAuth`/`AppShell` layout route. **`BottomNav` stays at five tabs**; add a "Splits" link to `pages/More.jsx`'s existing link list.

24. **UI polish (scoped — implement exactly these six, nothing more):**
    - `components/ui/Skeleton.jsx` + CSS shimmer; replace the ad-hoc "Loading…" text on Transactions, Accounts, Categories, Budgets, Splits.
    - `components/ui/EmptyState.jsx` — inline SVG illustration (no image assets, no icon dependency), title, hint, optional action button. Used by every list page.
    - Swipe actions on transaction and account list items (edit/delete) — pointer events, ~64px threshold, snap-back on release, and a visible non-swipe fallback for pointer/desktop users.
    - Pull-to-refresh on Transactions, Accounts and Splits — `components/ui/PullToRefresh.jsx`, pointer events only, must not fight native scroll (only engage at `scrollTop === 0`).
    - `frontend/src/utils/haptics.js` — thin `navigator.vibrate` wrapper, feature-detected, silent no-op where unsupported (iOS Safari). Fire on swipe-action commit and settle success only.
    - Page transitions — CSS-only, reusing the existing `.animate-*` tokens. **No route-animation library.**
    - **No new npm dependencies for any of this.** Vanilla CSS only, one co-located `.css` per component directory, existing tokens (`--space-*`, `--radius-*`, `--success`, `--warning`, `--danger`, `.glass`, `.btn`, `.page-container`). Respect `prefers-reduced-motion` on every animation added here.

### E. Tests — `backend/tests/`

25. **`test_splits.py`** —
    - Split changes aggregation: ₹1000 grocery expense, `owed_to_me` ₹250 via **the API** (Phase 3's test inserted the row directly) → `GET /categories/tree/aggregated` shows 750 at the leaf and at every ancestor, transaction detail still shows 1000 gross / 750 net.
    - `owed_to_me` ₹250 → Splits account balance +250; `i_owe` ₹300 → −300; both → −50.
    - Settle an `owed_to_me`: Splits balance returns to 0, the settlement account gains 250, a `transfer` transaction exists, and **category totals are unchanged** by settlement.
    - Settle twice → 409. Delete settled → 409. Delete unsettled → gone, balance and aggregation both back.
    - Over-split a component (250 + 800 on a 1000 component) → 422.
    - `component_id` omitted with two components → 422; with one component → auto-attached.
    - `GET /splits/summary` nets multiple splits per person across transactions and excludes settled ones; assert it issues **one** aggregation query (`before_cursor_execute` counting, as `test_budgets.py` does).
    - Another user's transaction/split/account → 404 everywhere.

26. **`test_currency.py`** — **monkeypatch `fetch_latest_rates`; no test may touch the network.**
    - Cache miss populates `currency_rates` with `fetched_at` at UTC midnight; a second call in the same day does **not** re-fetch (assert the patched fetcher's call count).
    - `base == target` → rate 1, zero queries, no fetch.
    - Fetcher raising with a stale cached row → the stale rate, `stale: true`. Fetcher raising with no cached row → 503.
    - Inverse-rate fallback.
    - `convert` quantizes to 2 dp, `ROUND_HALF_UP`, and does no float arithmetic.

27. **`test_transactions.py` additions** — currency mismatch against the account → 422; cross-currency transfer → 422; `exchange_rate` resolved once and **not** re-resolved on an update that leaves `currency` alone; explicit `exchange_rate` honoured; `RateUnavailable` → 422 (never a silent 1.0).

28. Follow the existing async fixture style in `conftest.py`. **Every Phase 1/2/3 test must still pass unchanged** — if one needs editing, stop and report why. `conftest.py` needs no change (the view DDL is already there).

---

## Constraints (violating any of these = rejection)

- **No schema change, no new migration, no new column.** `splits` and `currency_rates` already exist; R2 and R3 are shaped the way they are precisely because adding a column is off the table.
- **No new Python or npm dependencies.** `httpx` is already present; the swipe/pull-to-refresh/animation work is hand-rolled.
- **Balances stay computed on read** — the R1 split delta goes *inside* the existing single balance query. No cached balance, no trigger, no second balance function.
- **All spending figures still read `component_net_amounts`.** No `SUM(transaction_components.amount)` as a spend total, including in tests' expected values.
- **`fetch_latest_rates` is the only network call in the app.** No `requests`, no `urllib`, no HTTP from a router or a model.
- **No float arithmetic on money**, anywhere, including rate math. `Decimal` end to end.
- **All DB access async**; no N+1 (per-account rate lookups, per-person summary queries, per-split balance calls are all rejections).
- **Module shape:** `router.py` / `schemas.py` / `service.py`. Routers hold no business logic; services import no FastAPI types.
- **Scope by user on every query** — splits are scoped through `transactions.user_id`, since the `splits` table has no `user_id`. Another user's row is a 404, never a 403.
- **No Phase 5+ work:** no `ai_tasks`, no worker changes, no SMS/email/receipt ingestion, no dashboard charts.
- Do not touch `PROJECT_SUMMARY.md`, `docs/plan/**`, `PROJECT_STATE.md`, `.claude/`, `.opencode/`.
- Do not rename or restructure Phase 1–3 files. Sanctioned edits are exactly: `accounts/service.py` + `schemas.py` (§13, §18), `transactions/{schemas,service,router}.py` (§14–17), `config.py` + `.env.example` (§1), `main.py` (router mounts), `App.jsx`, `More.jsx`, `AccountForm.jsx`, `TransactionForm.jsx`, `TransactionDetail.jsx`, and the list pages touched by §24.

## Verification Before You Stage

1. `docker compose up --build` → 4 services healthy. `pytest` green, including the Phase 1/2/3 suites.
2. ₹1000 grocery expense → add an `owed_to_me` split of ₹250 through the UI → transaction detail shows **1000 gross / 750 net**, the category tree shows **750** at `groceries`, `essentials` and `expenses`, and the budget covering it drops by 750 not 1000.
3. Splits account balance reads **+250**. Add an `i_owe` ₹300 on another transaction → **−50**.
4. Settle the ₹250 into HDFC → Splits balance **0**, HDFC **+250**, a `transfer` transaction titled "Split settlement — …" appears in the list, and the category tree still shows **750** (settlement must not move spend).
5. Try to delete that settled split → 409. Try to settle it again → 409.
6. Split a component past its own amount → 422 with a clear message.
7. Create a USD account; create an expense on it → the form forces USD, shows the live rate and the INR equivalent. Confirm `currency_rates` has one row per pair for today and a second create the same day issues **no** new HTTP call (check the backend logs).
8. Point `CURRENCY_API_URL` at an unreachable host and restart → existing rates still work (served stale, flagged); a brand-new currency pair returns 503, and creating a transaction in that currency returns 422 asking for an explicit rate. **Nothing books at 1.0.**
9. Attempt a transfer between the INR and USD accounts → 422 naming both currencies.
10. Splits page: people list with net balances, expand a person, settle from there, empty state when nobody owes anything.
11. Mobile polish: skeletons on first load of every list page, empty states, swipe-to-delete on a transaction with haptic feedback, pull-to-refresh on Transactions/Accounts/Splits, and every animation suppressed under `prefers-reduced-motion`.
12. Confirm with a second user's token that no splits, rates-by-account, or settlement endpoint leaks or mutates the first user's data — especially `GET /splits/summary` and `POST /splits/{id}/settle` with a foreign `account_id`.

## Suggested Skills

- `code-reviewer` — self-review the diff before staging.
- `code-simplifier` — on `currency/service.py` (the cache/stale/inverse/fallback branching) and the R1 balance statement specifically.

## When Done

`git add` your work in `.worktrees/phase-4`. **Do not commit** — the architect reviews the staged diff and writes the commit.
