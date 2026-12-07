# NEXT_TASK.md — Phase 9.2: Document passwords, statements by email, broker transfers, dividends

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first. Phase 9.1 (`07a3784`) added `brokerage` accounts, holdings, `holding_imports`, prices and the Portfolio page. Read `backend/app/investments/` before starting.

## Setup

Work in `.worktrees/phase-9-2` on branch `phase-9-2`, created from `main` with `git worktree add .worktrees/phase-9-2 -b phase-9-2 main`.

- **Backend:** `backend/.venv`; `.venv/bin/pytest -q` against `localhost:5432` (`paisa_test`). Before EVERY pytest invocation wait until `pgrep -f 'bin/[p]ytest'` is empty.
- **Frontend:** `npm ci && npm run build`.
- **Docker:** do not run Docker.
- **Dependencies:** no new runtime dependencies. `cryptography` is already installed via `python-jose[cryptography]`, and `pdfplumber` and `pypdf` are present. `reportlab` may be added to `requirements-dev.txt` only, for building test PDFs.

## Owner decisions (2026-12-07)

- Encrypted statements (password usually the PAN, in uppercase) are opened with stored secrets when they exist. Otherwise the user is asked in Review, with an optional "Remember".
- Remembered secrets are stored Fernet-encrypted in the DB. The key comes from the env var `SECRETS_KEY`.
- Prices and data must stay free.
- Build on obvious assumptions about statement formats: there are no real samples. Every parsed statement goes to review, never auto-applied.

## Rulings

- **S1. Secrets store.**
  - **Table** `user_secrets`:
    - columns: `id`, `user_id` (FK, cascade), `kind` enum (`pan`, `pdf_password`), `label` (String 60), `ciphertext` (LargeBinary), `hint` (String 12), `created_at`, `last_used_at`;
    - unique (`user_id`, `kind`, `label`).
  - **Module** `app/secrets/` (crypto, service, router, schemas):
    - Encryption: `MultiFernet` built from `SECRETS_KEY` (comma-separated Fernet keys; the first encrypts, all decrypt).
    - With no key, or an invalid one, `secrets_enabled()` is False. Storing returns 409 "Remembering passwords is disabled: SECRETS_KEY is not set". Asking each time still works.
    - Plaintext never appears in logs, responses, exception messages or task `parsed_result`.
    - The `pan` value is normalised to uppercase and validated against `^[A-Z]{5}[0-9]{4}[A-Z]$` (422 otherwise).
    - `hint` is the masked value: the last 4 characters, prefixed with `••••`.
    - A decrypt failure (for example after key rotation without the old key) is logged by class only and the secret is skipped.
  - **API:**
    - `GET /secrets` returns `id`, `kind`, `label`, `hint`, `created_at` and `last_used_at`.
    - `POST /secrets` takes `{kind, label, value}`.
    - `DELETE /secrets/{id}`.
    - There is no endpoint that returns a value.
    - Rate-limit POST the same way other write endpoints are limited, if such a helper exists.
  - **Config:** `.env.example` gets `SECRETS_KEY=` (empty) plus a comment with the generation command: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
  - **README:** keep the key out of DB backups; a lost key means stored secrets are unrecoverable (re-enter them).
- **S2. Password candidates.**
  - Extend the existing PDF password candidate list in `receipt_processor.py` so that **after** the current name/DOB guesses come:
    1. the user's stored `pan`;
    2. each stored `pdf_password`.
  - Update `last_used_at` on the one that opened the file.
  - Receipts and statements both use it.
  - Decrypted secrets live only in local variables for the duration of the attempt.
- **S3. Investment emails.**
  - **Detection:** in the email task, before transaction parsing, an email is an investment document if the sender domain ends with one of `zerodha.com`, `zerodha.net`, `groww.in`, `cdslindia.com`, `cdslstatement.com`, `nsdl.co.in`, `nsdl.com`, `camsonline.com`, `kfintech.com`, `upstox.com`, `angelone.in`.
    - Make the list configurable: settings `INVESTMENT_SENDER_DOMAINS`, with the defaults above.
    - Match on the domain suffix at a dot boundary.
  - **Classification by subject and attachment:**
    - **Holdings statement:** subject matches `statement|holding|CAS|consolidated account` and there is a PDF attachment. Go to S4.
    - **Contract note:** subject matches `contract note`. Complete the task as `unlinked`, reason `investment_document` ("An investment document; holdings update from statements"). Never create a transaction.
    - **Anything else from those senders** (funds added, payout, alerts, marketing) goes through the normal pipeline. The fail-safe still applies, so "funds added" credits or debits on the broker's side are not double-booked with the bank's message. Because the account matching uses card or account numbers, a broker email normally ends `no_account_match`. That is acceptable.
- **S4. Statement import.**
  - **Opening:** for each PDF attachment, try the S2 candidates.
    - **If it opens:** parse it per S5 and create one or more `holding_imports` with `source` `email_statement` or `email_cas`, status `pending_review`, and `filename`. Complete the task as `unlinked`, reason `holdings_statement` ("Holdings statement ready to review in Portfolio").
    - **If it can't be opened:** create a `holding_import` with the new status `needs_password`, store the attachment path (new nullable column `file_path`; the file stays where email attachments are already stored), and complete the task with reason `pdf_locked`.
  - **Schema** (migration with DDL):
    - add `needs_password` to the import status;
    - add `file_path` and `email_subject` (nullable);
    - make `account_id` nullable for imports only, since a CAS section may not match an account. Applying requires an account.
  - **`POST /investments/imports/{id}/unlock`** takes `{password, remember: bool}`:
    - It tries the password. On failure it returns 422 "Wrong password", with a per-user rate limit (10 per hour).
    - On success it parses and turns that import into the parsed import or imports (it keeps the id for the first section and creates siblings for further sections).
    - If `remember` is set, it stores the password as `pdf_password`, labelled from the sender domain, or as `pan` if it matches the PAN pattern.
    - The password is never persisted otherwise.
  - **`POST /investments/imports/{id}/apply`** accepts an optional `account_id`, required when the import has none. That account must be an active brokerage account of the user (422 otherwise).
  - **`GET /investments/imports?status=`** lists the user's imports (newest first, limit 50) for the Portfolio page.
- **S5. PDF holdings parser** (`app/investments/statement_parser.py`), no LLM:
  - Read with pdfplumber, page by page.
  - **Sections:**
    - A new section starts at a line containing a demat identifier: `DP ID`, `Client ID`, `BO ID`, a 16-digit CDSL BO ID, or `IN` + 14 characters for NSDL.
    - Mutual-fund folio blocks start at `Folio No`.
    - Each section records `identifier`, its last 4 digits, and a broker name if the line or the next 3 lines contain one of: zerodha, groww, nextbillion, upstox, angel, icici, hdfc, kotak.
    - A statement without section markers is a single section.
  - **Rows:**
    - Prefer `page.extract_tables()`. A table counts if its header row has an ISIN-like column and a quantity-like column (`Qty`, `Quantity`, `Units`, `Balance`, `Free Bal`, `Curr. Bal`, `Current Bal`, `Closing Bal`, `Holding`). Map the columns with the 9.1 synonyms plus these.
    - **Fallback** to text lines: a line containing an ISIN (`\b[A-Z]{2}[A-Z0-9]{9}[0-9]\b`) takes as quantity the first number token after the ISIN that is not a date and not a currency amount with `₹`/`Rs`.
      - If the line has 2 or more numbers and a column header line was seen, use the header position.
      - Otherwise record a warning, `quantity_guessed`.
      - The name is the text before the ISIN, trimmed.
    - Use linear regexes only. Cap at 2,000 rows and 50 pages.
  - **Dates:** `as_of` comes from `as on|as of|as at|statement (?:date|period).*?(?:to|-)` followed by a date (the existing date parser). If there is none, use the email date.
  - **Account matching per section:** `account_id` is the user's active brokerage account whose `last_four_digits` equals the section's last 4 digits. Failing that, use the single active brokerage account whose name contains the section's broker name (case-insensitive). Otherwise null.
  - **Output** has the same row shape as the 9.1 file import (`isin`, `name`, `symbol`, `quantity`, `avg_cost` = null unless a cost column exists, `asset_class`), plus warnings. Duplicates are merged per section.
  - **No rows found:** the import is still created as `pending_review` with 0 rows and the warning `no_holdings_found`. Applying an empty import requires `force=true` (it would delete every holding).
- **S6. Bank debits to a broker as transfers.**
  - **Rule** (`merchant_rules.py`): `broker_for(text)` returns a broker key for counterparty text matching a token-bounded word.

    | Key | Matching words |
    |---|---|
    | zerodha | `zerodha`, `zerodha broking` |
    | groww | `groww`, `nextbillion` |
    | upstox | `upstox`, `rksv` |
    | angelone | `angel one`, `angel broking` |
    | (none) | `indian clearing corporation`, `iccl`, `nse clearing` |

    The last row means a mutual-fund or SIP settlement with no broker key. It is mapped to the single active brokerage account if there is exactly one.
  - **AI path:**
    - A debit (or credit) parsed from a bank message whose counterparty matches, when the user has exactly one matching active brokerage account (by the key in the account name, or the clearing-house rule above), creates a **transfer** with status `pending_review`:
      - bank to brokerage for a debit;
      - brokerage to bank for a credit (a payout);
      - no components, as with existing transfers;
      - `parsed_result.category_source = "broker_transfer"`.
    - With no or ambiguous match, the existing behaviour is unchanged.
  - Make sure transfers created here pass the existing transfer validation and appear in Review like other pending transactions.
- **S7. Dividends.**
  - Seed and add a data migration for the income leaf `income/dividends` ("Dividends"): idempotent, for every user, `is_default`. Freeze the SQL in the revision.
  - Add an income rule ordered **before** interest: `dividend`, `div` followed by `pay`/`pd`/`cr`, `interim div`, `final div`, and `ACH C-` lines containing `div`. The test-count assertions change accordingly (54 becomes 55).
- **S8. Frontend.**
  - **Settings, new "Document passwords" section (or page linked from More):**
    - lists secrets with label, hint and last used, plus Delete;
    - an "Add PAN" form and an "Add PDF password" form, using password inputs with autocomplete off;
    - a banner when the server reports `secrets_enabled=false` (add that boolean to an existing settings or me endpoint, or to `GET /secrets`).
  - **Portfolio, "Statements to review" list** (from `GET /investments/imports`):
    - `pending_review` imports show the source, subject and section identifier, plus an account picker when `account_id` is null. They open the existing diff, then Apply or Discard.
    - `needs_password` imports show a password field, a "Remember for future statements" checkbox and Unlock.
  - **Review:** the reasons `holdings_statement`, `investment_document` and `pdf_locked` link to Portfolio.
  - **Transaction list:** broker transfers display like existing transfers.

## Tests

- **S1:** round-trip; key rotation (old key decrypts, new key encrypts); no key returns 409; bad PAN returns 422; the value never appears in any response or log (use caplog); user scoping.
- **S2:** a stored PAN opens an AES-encrypted test PDF; ordering; `last_used_at`.
- **S3:** domain suffix matching (`evilzerodha.com` must NOT match); a contract note is unlinked and no transaction is created; a statement goes to import; other broker mail goes through the normal path.
- **S4:**
  - unlock with the wrong password returns 422 and is rate-limited;
  - remember stores a secret, and no remember stores nothing;
  - a locked file gets `needs_password`;
  - apply with a null account requires `account_id` and rejects non-brokerage accounts;
  - list scoping.
- **S5** (build fixture PDFs with reportlab in the tests):
  - a Zerodha-style holdings statement table;
  - a CDSL-style CAS with two demat sections (Zerodha and Groww) plus an MF folio section;
  - section-to-account matching by last 4 digits and by name;
  - the text fallback with `quantity_guessed`;
  - no rows found;
  - the page and row caps.
- **S6:** a ZERODHA BROKING UPI debit becomes a pending transfer to the Zerodha brokerage account; no brokerage account gives an unchanged expense; two matching accounts give an unchanged expense; a payout credit becomes a transfer the other way; ICCL with a single brokerage account.
- **S7:** a dividend SMS gets `income/dividends`; the migration is idempotent; counts.
- The full suite passes. `npm run build` is clean.

## Constraints

- Invariants 1–3 hold. No float money. User scoping everywhere. Linear regexes.
- No secret values in logs, errors, `parsed_result`, test output or fixtures, other than obviously fake ones such as `ABCDE1234F`.
- Do not touch `PROJECT_SUMMARY.md`, `docs/plan/**`, `PROJECT_STATE.md`, `NEXT_TASK.md`, `.claude/`, `.opencode/`, `opencode.json`.
- README: document `SECRETS_KEY`, the investment emails, and statement review.

## When Done

Run `git add -A` in the worktree. Do not commit. Report the files changed, the tests and why, the full pytest summary line, the build result and the judgement calls.
