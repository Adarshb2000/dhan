# NEXT_TASK.md — Phase 9.1: Investments core (brokerage accounts, holdings, prices, portfolio)

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first.

## Setup

Work in `.worktrees/phase-9-1` on branch `phase-9-1`, created from `main` with `git worktree add .worktrees/phase-9-1 -b phase-9-1 main`.

- **Backend:** reuse or create `backend/.venv` (python3.12); `.venv/bin/pytest -q` against the standalone Postgres on `localhost:5432` (`paisa_test`). Before EVERY pytest invocation wait until `pgrep -f pytest` shows no other process.
- **Frontend:** `npm ci && npm run build`.
- **Docker:** do not run Docker. One new dependency is allowed: `openpyxl` (pinned) in `backend/requirements.txt`.

## Context and owner decisions (2026-12-07)

- Investments are a new **account type**, not a category kind. Each broker is its own account (a Zerodha account, a Groww account). Holdings attach only to `brokerage` accounts.
- The portfolio is built from **holdings snapshots** (what is held now: ISIN, quantity, average cost). It is not built from a trade history. Prices are fetched daily and separately, so a snapshot stays valid until the next trade.
- Prices are end of day from free sources only:
  - AMFI `NAVAll.txt` for mutual funds;
  - the NSE daily CM bhavcopy for listed securities.
- Few insights: value, invested amount, gain.
- Phase 9.2 (not this task) adds:
  - encrypted document passwords;
  - PDF statements and CAS arriving by email;
  - bank debits to a broker as transfers;
  - dividends.

  Do not build any of that here, but do not block it.

## Rulings

- **I1. Account type.**
  - Add `brokerage` to the `account_type` enum (Alembic, `ALTER TYPE ... ADD VALUE` inside an autocommit block; a downgrade cannot drop an enum value, so document it as a no-op).
  - A brokerage account is an ordinary account for transactions: its transaction balance is its **cash** (money added minus money withdrawn).
  - Frontend: account create/edit offers "Brokerage". Existing pickers allow brokerage accounts as transaction legs (cash moves in and out of the broker), except where Splits rules already apply.
- **I2. Tables** (one DDL migration; every query scoped by `user_id`):
  - **`holdings`:**
    - columns: `id`, `user_id`, `account_id` (FK accounts, cascade), `isin` (String 12), `symbol`, `name`, `asset_class` enum (`equity`, `mutual_fund`, `etf`, `bond`, `other`), `quantity` Numeric(20,6), `avg_cost` Numeric(18,4) nullable, `as_of` date, `import_id` FK nullable, timestamps;
    - unique (`account_id`, `isin`).
  - **`holding_imports`:**
    - columns: `id`, `user_id`, `account_id`, `source` (`zerodha_xlsx`, `groww_xlsx`, `generic_csv`, …), `filename`, `as_of`, `status` (`pending_review`, `applied`, `discarded`), `rows` JSONB (the parsed rows), `warnings` JSONB, `created_at`, `applied_at`.
  - **`security_prices`:**
    - columns: `isin`, `price_date`, `close` Numeric(18,4), `source` (`amfi`, `nse`, `manual`), `fetched_at`;
    - primary key (`isin`, `price_date`);
    - global, not per user (public market data).
  - Money stays Decimal everywhere. No floats.
- **I3. Guard.** Holdings and holding imports can only reference an account of type `brokerage` owned by the user. A violation is 422. Changing a brokerage account's type while it has holdings is 422.
- **I4. File import.**
  - `POST /investments/imports` takes multipart: `account_id`, `file` (XLSX or CSV, ≤5 MB), optional `as_of` (default today).
  - Parsing:
    - Use openpyxl `read_only=True, data_only=True`, and stdlib `csv`.
    - Scan every sheet.
    - The header row is the first row containing a cell that normalises to `isin`.
    - Map columns by synonyms, case- and space-insensitive:
      - name: `symbol`, `instrument`, `stock name`, `scheme name`, `name`;
      - quantity: `quantity available`, `quantity`, `qty`, `units`;
      - average cost: `average price`, `avg. cost`, `avg cost`, `average cost`, `avg price`.
    - Read rows until a blank ISIN.
    - Zerodha Console holdings has `Equity` and `Mutual Funds` sheets with metadata rows above the header; handle both.
  - Validation:
    - The ISIN must match `^IN[A-Z0-9]{9}[0-9]$` (non-IN ISINs allowed by `^[A-Z]{2}[A-Z0-9]{9}[0-9]$`; record a warning).
    - The quantity must be > 0; zero rows are skipped.
    - Duplicate ISINs within a file are summed, with a weighted average cost.
  - `asset_class`:
    - `INF…` ISINs are `mutual_fund`, unless the sheet or name says ETF/BeES;
    - `INE…` and others are `equity`;
    - a name containing `ETF` or `BEES` is `etf`.
  - Never trust or evaluate formulas. Reject macro-enabled or encrypted files with a clear 422.
  - The import is created as `pending_review` with a diff against the current holdings: added, changed (quantity or average cost), and removed (held now but absent in the snapshot).
- **I5. Apply.**
  - `POST /investments/imports/{id}/apply` replaces that account's holdings with the snapshot in one transaction: upsert present ISINs and delete absent ones. It also sets `as_of` and `import_id`.
  - `POST /investments/imports/{id}/discard`.
  - Applying an import older than the current holdings' `as_of` is 409, unless `?force=true`.
- **I6. Prices.**
  - `app/investments/prices.py` has three functions:
    - `fetch_amfi()` parses `NAVAll.txt` (semicolon-separated; ISIN columns "ISIN Div Payout/ISIN Growth" and "ISIN Div Reinvestment"; NAV; date `DD-Mon-YYYY`);
    - `fetch_nse(day)` downloads the UDiFF CM bhavcopy zip (`https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{YYYYMMDD}_F_0000.csv.zip`), reads columns `ISIN` and `ClsPric`, and uses rows with `SctySrs` in `EQ`/`BE`/`ETF`-like series (keep every ISIN; the last write wins);
    - `refresh_prices(session)` only upserts ISINs that some user holds.
  - Configuration:
    - URLs come from settings (`AMFI_NAV_URL`, `NSE_BHAVCOPY_URL_TEMPLATE`).
    - Use httpx with a 30 s timeout, `follow_redirects`, and a plain browser-like `User-Agent` plus `Accept` headers (no personal data).
  - NSE falls back day by day up to 7 days back (holidays and weekends).
  - A source failure is logged and leaves the old prices in place; it never raises out of the scheduler.
  - Zip safety: open in memory, read only the single expected `.csv` member, cap uncompressed size at 50 MB.
- **I7. Schedule.** The `ai-worker` loop calls `refresh_prices` at most once per calendar day (IST), after 20:00 IST, and also once at startup if today's or yesterday's prices are missing. It records the last run in a DB row (a small `job_runs` table, or a key in an existing settings table if one exists) so restarts don't refetch. `POST /investments/prices/refresh` (authenticated, rate-limited to once per 10 minutes per user) triggers it manually.
- **I8. Valuation.** `app/investments/service.py::portfolio(session, user_id, account_id=None)` returns, per holding:
  - `quantity`, `avg_cost`, `invested = quantity × avg_cost` (null if `avg_cost` is null);
  - the latest `close` and its `price_date`, plus `value = quantity × close`;
  - `gain` and `gain_pct`;
  - `stale` (price older than 5 days, or none).

  It also returns totals per account and overall, and `snapshot_as_of` per account. Holdings are assumed to be INR. Totals convert into the user's default currency via the existing currency service, with a graceful fallback (if the default is INR, no conversion). Quantise only at the output: value 2dp, gain_pct 2dp.
- **I9. Accounts integration.**
  - `GET /accounts` gains `holdings_value` (null for non-brokerage) alongside the existing cash balance. The account card shows "Cash ₹x · Holdings ₹y". Do not change how cash balances are computed (Invariant: computed on read).
  - Dashboard: add an "Investments" tile showing total value and gain, only if the user has a brokerage account. Spend figures are untouched.
- **I10. Frontend.**
  - A new `Portfolio` page in the nav (route `/portfolio`) shows:
    - total value, invested and gain (absolute and %);
    - an account filter;
    - a holdings table: name/symbol, quantity, avg cost, price (with date), value, gain; with a stale badge;
    - the "Snapshot from <date>" text per account, with a hint when older than 14 days;
    - an "Import holdings" button: pick a brokerage account, upload the file, then a diff preview (added, changed, removed) with Apply/Discard;
    - "Refresh prices".
  - An empty state explains how to download the holdings file from Zerodha Console (Portfolio → Holdings → Download) or Groww.
  - It must be mobile-first and follow the existing CSS tokens.

## Tests

- I1/I3: the enum value exists; the guards return 422.
- I4:
  - a generated Zerodha-style XLSX (metadata rows, two sheets, ETF row) parses;
  - CSV parses;
  - synonym headers are recognised;
  - a bad ISIN gets a warning;
  - duplicates are merged;
  - formulas and encrypted or garbage files return 422;
  - the size cap is enforced.
- I5: the diff is correct; apply replaces the holdings; discard; the stale-import 409; user scoping (another user's import or account is 404).
- I6/I7:
  - the AMFI and NSE parsers work on small fixture texts and zips;
  - the fallback over holidays;
  - a failure keeps the old prices;
  - only held ISINs are stored;
  - the once-per-day gate;
  - the zip cap.
  - No network in tests: stub httpx like the currency tests do.
- I8: Decimal math; a null `avg_cost`; stale; totals; a non-INR default currency.
- I9: `holdings_value` on accounts; the cash balance is unchanged.
- The full suite passes. `npm run build` is clean.

## Constraints

- Invariants 1–3 hold. No float money. User scoping everywhere.
- No secrets in code or logs.
- Do not touch `PROJECT_SUMMARY.md`, `docs/plan/**`, `PROJECT_STATE.md`, `NEXT_TASK.md`, `.claude/`, `.opencode/`, `opencode.json`.
- README: a short "Investments" section (how to import; where prices come from; that prices are end of day and free sources may lag).

## When Done

Run `git add -A` in the worktree. Do not commit. Report the files changed, the tests added or changed and why, the full pytest summary line, and the build result.
