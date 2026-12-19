# Phase 22: bulk statement upload with remembered columns

## Why

Card statements come monthly. Today a year of statements is twelve rounds of: upload one file, fix its columns,
add it, upload the next. The owner wants to choose many files at once, set the columns once, check one combined
preview and add them all together.

## Owner decisions (2026-12-11)

1. All three formats: CSV, XLSX and PDF, in any mix, in one upload.
2. Columns are remembered per account and header layout, but **never applied silently**: a remembered setting
   only pre-fills the preview, the preview says so, and nothing is added until the user presses Add. The setting
   is saved when the user adds an import (that press is the review).
3. One combined preview for the whole upload: rows grouped by file, duplicates checked against the account and
   across the files of the upload (overlapping statement periods), one "Add all" button. Locked PDFs ask for the
   password once for the whole upload.
4. Release v1.10.0 when it passes review and tests (approved in advance).

## Design

### Data (migration 0016)

- `statement_imports.batch_id uuid NULL`, indexed (`ix_statement_imports_batch_id`). No batch table: a batch is
  the imports that share an id; all of them belong to one user and one account. A single-file upload has
  `batch_id NULL` and works exactly as today.
- `statement_imports.layout_signature varchar(64) NULL`: sha256 hex of the normalised header row (cells
  lower-cased, whitespace collapsed, joined with `\x1f`, plus the table width). NULL when no header row is known.
- `statement_imports.mapping_source varchar(8) NOT NULL DEFAULT 'detected'`: `detected | saved | user`.
- New table `statement_layouts`: `id`, `user_id` (FK users, cascade), `account_id` (FK accounts, cascade),
  `signature varchar(64)`, `mapping jsonb`, `updated_at`. Unique `(account_id, signature)`.
  The mapping is column positions and the Dr/Cr setting only: no cell contents, no amounts.

### Remembered columns

- `parser.layout_signature(cells, header_row) -> str | None`.
- On create (single or batch, CSV/XLSX and the table cells of a PDF): when the detected header row's signature
  has a saved layout for this account, validate the saved mapping against this file's width and row count; if it
  validates, use it and set `mapping_source="saved"`, else keep the detected one. If no header row is detected,
  try each saved layout of the account whose header row index is within the file and whose signature matches the
  row at that index.
- `update_mapping` sets `mapping_source="user"` and recomputes `layout_signature` from the new header row.
- `apply_import` upserts `statement_layouts(account_id, signature) = imp.mapping` when the import has a signature
  and its mapping has a usable date + amount (or debit/credit) set. Model-read PDF rows are unaffected.
- The preview (single and batch) shows "Columns from your last import of <account>: check them before adding." when
  `mapping_source == "saved"`. No auto-apply path exists: every import still needs the Add press.

### API (all under `/statements`, the active user only)

- `POST /batches` multipart: `account_id`, `files` (1..24 files, each the existing 10 MB limit). Creates one import
  per file with a new `batch_id` and returns the batch view. Per-file problems (unsupported type, too large,
  unreadable) do not fail the batch: they appear in the view as `files[].error` with no import. The same file
  already imported for this account (existing sha rule) is listed as `already_added` (applied) or joins the batch
  (pending/discarded reopened, its `batch_id` set to this batch). Two identical files in one upload: one import.
  At least one usable file or 422.
- `GET /batches/{batch_id}`: refreshes processing PDFs (as `refresh_processing` does) and returns:
  - `files[]`: import id, filename, file type, status, row count, mapping_source, processing progress, error.
  - `layouts[]`: groups of pending imports with the same `layout_signature` (NULL = its own group per import):
    signature, column labels, mapping, mapping_source, import ids.
  - `rows[]` per file as the single preview shows them, each row marked `duplicate_of` (an existing transaction)
    or `duplicate_in` (the import id + line of an earlier row of this batch: same amount, direction, date
    within one day, and same reference or payee, using the same rules as `find_duplicates`).
  - totals: new rows, duplicates, skipped; `blocked` lists files still processing or needing a password.
- `PUT /batches/{batch_id}/mapping` `{signature | import_id, mapping}`: applies the mapping to every pending import
  of that group (same validation as the single endpoint; one import failing validation fails the whole call).
- `POST /batches/{batch_id}/unlock` `{password, remember}`: tries the password on every `needs_password` import of
  the batch through the documents unlock path (one hourly-limit attempt per call, not per file). Returns which
  opened. Files it does not open stay locked.
- `POST /batches/{batch_id}/discard-file/{import_id}`: discard one file of the batch (existing discard).
- `POST /batches/{batch_id}/apply`: 409 while any file is processing or needs a password (the message names the
  files; the user unlocks or removes them). Otherwise under `dup.lock_user` once, applies every pending import in
  the order of each file's earliest row date, in **one DB transaction**: all files are added or none.
  Rows that duplicate an earlier file's row in the batch become duplicate evidence of the transaction that row
  created (the existing `find_duplicates` sees the flushed rows of earlier files in the same session: verify, and
  if not, pass them in). Saves layouts. Returns the view with per-file results.
- `POST /batches/{batch_id}/approve-all`: confirms every pending transaction of the batch's imports.
- Refactor `apply_import` into a lock-free inner `_apply_one(session, user, imp, account)` used by both the single
  and the batch path; no duplicated logic.

### Frontend

- Sync page, "Bank and card statements": the file input takes `multiple`. One file keeps today's route
  (`/upload/statement/:id`). Two or more post to `/batches` and open `/upload/statements/batch/:batchId`.
- Batch page (`pages/StatementBatch.jsx`), reusing `RowsTable` and the column editor from `StatementImport.jsx`
  (extract them to `components/statements/` rather than copying):
  - Header: account, file count, totals.
  - Locked files: one password field + Remember, "Unlock N files".
  - Processing PDFs: progress per file, polled like the single page (bounded, the existing interval).
  - Columns: one editor per layout group ("Columns for 11 files"), the saved-columns note when it applies.
  - Files: collapsible section per file with its rows; per-file error lines; remove-file action.
  - "Add all N transactions" (disabled while blocked, says why), then the result and "Approve all".
- Upload progress for many files: one bar for the whole request.
- Token-only styling (Phase 21 rules); works from 320px; keyboard and screen-reader labels as the single page.

### Limits and safety

- 24 files and 10 MB each per batch; the request body cap must allow it (check the server and nginx limits; raise
  only the statement batch route if needed).
- Never log file names, cell contents or passwords. Batch ids are UUIDs, scoped to the user on every query
  (another user's batch id is a 404).
- A data reset deletes batches with their imports (no separate table, nothing to add) and the layouts (add
  `statement_layouts` to the reset; layouts are settings-like but derived from data: reset removes them).

## Tests (mock providers only)

- Signature: same header in two files gives the same signature; whitespace/case differences match; a different
  column order differs.
- Saved layout pre-fills only after an apply; it never applies itself (no transaction exists until apply);
  `mapping_source` is `saved`; a saved mapping wider than the file falls back to detection.
- Batch create with CSV + XLSX + PDF + an unsupported file + an over-size file + the same file twice.
- Group mapping change updates every import in the group and no import of another group.
- Cross-file duplicates: two monthly CSVs overlapping by three rows add each once; the second file's three rows
  are duplicate evidence.
- Atomic apply: a failure in the third file rolls back the first two (force it, e.g. a credit with no income
  category).
- Apply refused while processing / needs password; batch unlock opens the files the password fits and counts one
  attempt.
- Another user's batch: 404 on every endpoint. Reset clears layouts.
- Frontend: build, lint, `check:tokens`, `check:contrast`; a Playwright Chromium run of the batch page at 360px
  and 1280px with three CSVs (screenshots for the reviewer).

---

# Phase 22.2: more than one card number on one account

## Why

Two cards can share one bill (an add-on card, or two cards on one card account): spends from either are one
liability and one statement balance. Messages and statements name a different last 4 for each card, so today the
second card's spends match no account. Also true of a bank account whose debit card number differs from the
account number.

## Owner decision (2026-12-11)

An account keeps its main last 4 and may list other last 4s. A message, receipt, statement marker or card payment
naming any of them is that account. Ships in v1.10.0 with 22.1.

## Design

- Migration 0017: `accounts.other_last_fours varchar(4)[] NOT NULL DEFAULT '{}'`. `last_four_digits` stays the
  main number (shown on the card); the others are extra matches only.
- Validation (schemas + service): each exactly 4 digits, no repeats, none equal to the main number, at most 8,
  only when a main number is set. Account types that take a last 4 today take others too.
- One helper in `app/accounts/numbers.py`: `last_fours(account) -> tuple[str, ...]` (main first) and
  `matches_last_four(column_main, column_others, value)` SQL expression (`main == v OR v = ANY(others)`). Every
  site that compares `Account.last_four_digits` with a number uses it; no other comparison is left (grep proves
  it). Sites today: `ai/service.py` (account match), `ai/deposits.py` (paying account), `ai/transfers.py`
  (named card on a bill payment, card leg checks, rival cards), `ai/reverse_link.py`, `ai/processing.py`,
  `ai/transaction_matcher.py`, `statements/service.py` (markers), `investments/service.py` (brokerage section),
  `review/transfers.py` (shows the number the payment named when it is one of the others).
- Ambiguity rule unchanged: a number on two active accounts matches neither (existing behaviour, now over all
  numbers). Saving a number another active account of the user already has (main or other) is a 422 naming that
  account.
- Adding numbers re-checks unmatched messages for each new number (`_recheck_messages` per added number).
- Frontend: account form gets "Other card numbers on this bill" (chips of 4 digits, add/remove, same input rules
  as the main field), hint text "Add-on cards or other cards billed to this account". Account detail shows
  `••••1234 · also ••••5678`. Token-only styling.
- A data reset keeps accounts as today (numbers are part of the account).

## Tests

- SMS/email for the other number books on the account; receipt card number too.
- A card bill payment naming the other number pairs with the card (transfer), auto rules unchanged.
- Statement credit marker naming the other number.
- Adding an other number re-matches an unmatched message.
- Validation: duplicate, equals main, non-digits, >8, a number used by another account (422).
- Ambiguous number across two accounts matches neither.

---

# Phase 22.3: Apple Mail exports and big mail imports

## Why

The owner exported mail from Apple Mail and got "Choose one .mbox file, or up to 500 .eml files". Apple Mail's
Export Mailbox writes a folder `Name.mbox/` holding a file named `mbox` (no extension) and `table_of_contents`;
exporting several mailboxes writes several such folders. Safari zips a picked folder into `Name.mbox.zip`. The
export was 1.57 GB, over the 500 MB cap, and a large mailbox can pass the 20,000-message cap.

## Owner decision (2026-12-11)

Build it now as 22.3; release separately from v1.10.0 (v1.10.1, tag needs the owner's yes).

## Design

### What can be chosen (frontend `ImportMail.jsx` + `api/mail.js`)

- "Choose files" (existing input) accepts: `.mbox` files, a file named exactly `mbox`, `.zip` files, or `.eml` files.
- New "Choose a folder" button (`<input type="file" webkitdirectory>`): from the picked tree, keep every file named
  `mbox` or ending `.mbox`, else every `.eml`; ignore `table_of_contents`, `Info.plist`, dot files, anything else.
  An Apple Mail export of one or many mailboxes therefore needs no renaming.
- One import may hold up to 50 mbox files (several mailboxes), or one zip, or up to 500 .eml files. Kinds do not
  mix in one import.
- `checkFiles` returns a specific reason for each refusal: the total and the limit in MB/GB when too large; "Apple
  Mail: choose the exported folder, or the file named mbox inside it" when a `table_of_contents` or a folder-like
  name is seen; "Choose only one kind" for a mix; the counts when over 50 mboxes / 500 eml.
- Short help text under the buttons: Apple Mail → Mailbox → Export Mailbox, then choose the exported folder.

### Server (`backend/app/mail/importer.py`, `router.py`, `schemas.py`, `ai/limits.py`, `config.py`)

- `kind` is `mbox | eml | zip`. mbox: 1..50 files stored as `mail-0000.mbox`, `mail-0001.mbox`, ...; zip: exactly 1
  file stored as `upload.zip`; eml unchanged.
- `_Source` reads several mbox files in order: `count` is the sum of their message counts, `read(i)` maps the
  global index to (file, key). Positions stay global, so resume works unchanged.
- Zip: unpacked by the job (worker), not the request, before `_Source` opens, into the same private import dir:
  - only members whose base name is `mbox`, ends with `.mbox` (a member path like `X.mbox/mbox` counts), or ends
    with `.eml`; everything else is skipped;
  - written under generated names (`mail-NNNN.mbox`, `NNNN.eml`), never the member's own path (no traversal);
  - streamed with a running byte count; stop and fail the import ("The zip holds more than the import limit")
    when the unpacked total passes `MAIL_IMPORT_MAX_BYTES`, or when one member's ratio of unpacked to packed size is
    over 200 (zip bomb);
  - encrypted members, or none usable → fail with a plain reason;
  - the zip is deleted after unpacking; resume after a restart re-unpacks only if the unpacked files are not
    complete (write a marker file last).
- Limits become settings (env), with the error texts naming them:
  - `MAIL_IMPORT_MAX_BYTES` default 4 GiB (was 500 MB constant).
  - `MAIL_IMPORT_MAX_MESSAGES` default 100,000 (was 20,000 constant).
  - `limits.py` reads them from `settings`; the frontend gets the byte limit from the server (add it to an
    existing mail status/config response the page already loads, or a small `GET /mail/imports/limits`) rather
    than hard-coding it.
- Disk check at start: `shutil.disk_usage(data_dir)`; refuse (507 "Not enough free disk space: the import needs
  about X GB free") when free space is under 2 × total bytes (+ zip: 2 × the byte limit is not required; use
  2 × declared size, the unpack check covers the rest).
- Router error texts: BadUpload names the reason (kind mix, counts), UploadTooLarge says "The files add up to X;
  the limit is Y (MAIL_IMPORT_MAX_BYTES)".
- Never log file names, member names or message content.

## Tests (mock providers only)

- Two mbox files in one import: all messages stored in order; resume from a middle position crosses the file
  boundary correctly.
- Zip holding `A.mbox/mbox` + `A.mbox/table_of_contents` + `B.mbox/mbox`: both mailboxes imported, the toc ignored.
- Zip with `../evil.mbox` member: written under a generated name inside the import dir only.
- Zip bomb ratio and unpacked-total cap: import fails with the reason, files removed.
- Encrypted zip / zip with nothing usable: failed with a reason.
- Limits from settings (override in test): bytes over → 413 text with both numbers; messages over → counted as
  skipped with the reason.
- Disk check refuses with 507 (monkeypatch disk_usage).
- 51 mbox files or mixed kinds → 422 with the specific text.
- Frontend: build, check:tokens, check:contrast; `checkFiles` cases are pure functions — if the repo has no JS test
  runner, cover them by a Playwright run of the page picking (a) an Apple-Mail-shaped folder, (b) a zip, (c) a
  `table_of_contents` alone; screenshots at 360px and 1280px.

---

# Phase 22.4: a locked PDF links to the mail it came with

## Why

The "Needs a password" list shows only the file name ("26270CABNG026118.pdf"). The password rule is in the mail
the PDF came with ("the password is the first four letters of your name in capitals and your date of birth as
DDMM"), but nothing links the card to that mail, so the owner cannot tell what to type.

## Owner request (2026-12-11)

Link each locked document from mail to its mail, so the expected password can be read there.

## Design

- Every locked item that came from mail carries `inbox_message_id` (UUID or null) in `GET` locked documents
  (`documents/service.list_locked` and its schema): receipts chained from an email task (the email AITask whose
  `parsed_result.receipt_task_ids` holds the receipt task; the InboxMessage whose `ai_task_id` is that email task)
  and email statements (`HoldingImport` from email). Use an existing link where one exists; if a kind has none,
  store one when the item is created (migration `0018_*` with down_revision '0017' only if a column is needed; add
  it to `test_release_prep.py`). One batched query per kind, no N+1. Scoped to the user. A message deleted or
  sealed to an old key gives null.
- Locked card (`frontend/src/components/review/LockedDocuments.jsx`): when `inbox_message_id` is set, an
  "Open the mail" link to `/inbox/<id>?hint=password` under the title; otherwise for a mail item, the line "The
  mail is no longer in Inbox". Show the sender domain when known.
- Inbox message page (`frontend/src/pages/InboxMessage.jsx`): with `?hint=password`, after the body is shown, a
  box at the top, "Password hint from this mail", lists the sentences of the body (text part, or HTML converted
  to text the way the page already does) that mention password / PDF / protected / open the attachment / date of
  birth / DOB / PAN / first four letters (case-insensitive; at most 5 sentences, each at most 300 characters).
  If none match: "This mail does not say. Banks often use your PAN in capitals, or the first 4 letters of your
  name in capitals followed by your date of birth (DDMM)." A "Back to the locked file" link returns to Review.
  The search runs in the browser on the text the page already decrypted/shows: nothing new is stored or sent to
  the server, and no mail text is logged.
- Token-only CSS, accessible link names ("Open the mail for 26270CABNG026118.pdf"), 360px.

## Tests

- Backend: a receipt chained from a stored mail lists the message id; an email statement lists it; a message of
  another user is never returned; a deleted message gives null; an uploaded (not mail) item has none; query count
  does not grow with items.
- Frontend: build, check:tokens, check:contrast; the hint extraction is a pure function in its own module, checked
  by a Playwright run (bundled Chromium) of the inbox page with a mocked message that has a password sentence and
  one without; screenshots at 360px and 1280px of the locked card and the hint box.

---

# Phase 22.5: trusted senders, and two layout fixes

## Why

- Review holds many transactions at 95%. Those are model reads: a model read is capped at 0.95
  (`parsing.LLM_MAX_CONFIDENCE`, `receipt_processor.LLM_CONFIDENCE_CAP`) and only 0.97 and up is confirmed without
  Review (`ai/service.CONFIRM_THRESHOLD`). The owner approves the same senders' reads over and over.
- The tag picker in the transaction form lists every tag as a 44px-tall row: eleven tags fill a phone screen.
- The Transactions filter panel opens in the narrow column beside search: date inputs are cut ("11/:"), Reset and
  Apply spill out of the panel, and a large empty area opens on the left.

## Owner decisions (2026-12-11)

- Learn per sender: after the user approves N model reads from one sender with no edits, later model reads from
  that sender are added without Review. Plus an "Approve all model reads" action in Review for the backlog.
- Ship with the Review crash hotfix (002e685) and 22.4, not before.

## Design

### Trusted senders

- Sender key: SMS → the sender ID as received (e.g. `VM-HDFCBK`, normalised: upper case, the 2-letter operator
  prefix and dash removed → `HDFCBK`); mail → keyed HMAC (same key family as `message_id_hash`) of the lower-cased
  From address, with the display label = the address's domain. Receipts uploaded by hand have no sender and never
  learn. Never store a mail address in plain text.
- New table `trusted_senders` (migration `0019_*`, down_revision '0018' — 22.4 may add 0018; if 22.4 adds no
  migration, use 0018 with down_revision '0017' and the architect renumbers at merge): `id`, `user_id` (FK cascade),
  `kind` (`sms|mail`), `sender_hash` (64), `label` (≤100, SMS ID or mail domain), `clean_approvals` int,
  `trusted` bool, `trusted_at`, `updated_at`; unique (user_id, kind, sender_hash).
- Counting (in the review service, where a pending transaction is approved): only a transaction whose source task
  was a model read (`ai_confidence` equal to the cap, or a flag the parser sets: prefer an explicit
  `parsed_result["read_by"] = "model"` marker set where the cap is applied) counts. Approved with no field changed
  → `clean_approvals += 1`; reaching `TRUST_AFTER = 5` sets `trusted`. Approved after an edit, rejected or deleted
  → `clean_approvals = 0` and `trusted = false`. A later edit or delete of an auto-added transaction from a trusted
  sender also revokes trust (counts reset).
- Booking: when a model read's sender is trusted, its status is `confirmed` instead of `pending_review`, the
  transaction is marked (`parsed_result["trusted_sender"] = true`, and a visible reason "Added: trusted sender
  <label>") and it appears in the existing "added automatically" list (`/review/auto-merged` or the equivalent) so it
  can be checked and undone. Every rule that already sends an item to Review (duplicates, transfers, FD, ambiguous
  account, amount problems, model_says_no) still wins: trust only replaces the confidence gate.
- Settings → "Trusted senders": list label, approvals, trusted since; "Stop trusting" resets. Shows the rule text.
- Review: "Approve all model reads (N)" with a confirm sheet stating the count; it approves only pending model
  reads with no other open question; each counts as a clean approval.

### Tag picker

- Tags render as wrapping toggle chips (button `aria-pressed`, dot + name), 44px hit height kept by padding, in the
  transaction form, the review edit form and the filters. One shared component.

### Filters

- The filter panel opens full width below the search row (not in the side column), its fields in a responsive
  grid; date inputs at least 150px; Reset/Apply inside the panel, right-aligned, wrapping on phones. Nothing
  overflows from 320px up. Token-only CSS.

## Tests

- Sender key normalisation (SMS prefixes; mail HMAC, no plain address stored).
- 5 clean approvals trust a sender; the 6th model read is confirmed and listed as added automatically; an edit
  before 5 resets; editing or deleting an auto-added one revokes; a hand-uploaded receipt never counts; a
  rule-based read (0.99) does not count; another user's trust never applies.
- Trust never bypasses: a duplicate, a transfer pair, an FD advice, an ambiguous account still go to Review.
- Approve-all: approves only plain model reads, counts them.
- Frontend: build, check:tokens, check:contrast; Playwright (bundled Chromium) screenshots at 360px and 1280px of
  the form with 11 tags, the filter panel open, Settings trusted senders, Review approve-all sheet.

---

# Phase 22.6: every Review item shows where it came from

## Why

The owner cannot check a Review item by hand: the card shows the parsed fields but not the mail or message
they came from ("each review should have the mail attached to it, so that I can manually check what happened").

## Design

- Review items (`/review/pending` and the auto-added / auto-merged lists) carry `source`:
  `{kind: "mail"|"sms"|"statement"|"receipt"|"manual", inbox_message_id?, sms_text?, statement_import_id?,
  statement_line?, filename?, receipt_task_id?}`.
  - mail → the InboxMessage of the email task (same lookup as 22.4: `InboxMessage.ai_task_id` = the email task,
    sealed to the current mail key, else null with `gone: true`). Generalise the 22.4 helper into one shared
    function (documents and review both call it); one batched query per listing, no N+1.
  - sms → the SMS text only if paisa still stores it today (find where: task raw_input or evidence). Do not start
    storing anything new; if it is erased after processing, show sender + received time only.
  - statement → file name and row number from the statement import / evidence.
  - receipt → link to the existing receipt file view.
- Review card: a "Source" row: "Open the mail" (to `/inbox/<id>`, link text names the item), the SMS text in a
  quote block, "Statement <file>, row N", or "Receipt <file>". The mail is not inlined in Review (it stays sealed
  and opens through the Inbox flow the user already unlocks).
- The Inbox message page gets a "Back to Review" link when opened with `?from=review`.
- Token-only CSS, 360px.

## Tests

- Each kind returns the right source; a mail sealed to an old key or deleted gives `gone: true`; another user's
  message never; batched (query count flat); privacy: no mail text in the Review response.
- Frontend build/checks; Playwright screenshots of Review cards for each source kind at 360px and 1280px.

---

# Phase 22.7: FD debits from statements, card statements are not receipts, Review by sender, mail popup

## Why (owner, after importing old mail and statements)

- An FD (`awaiting_source`, advice read from mail) never got its funding debit: the statement row "FD THROUGH MOBILE"
  −₹3,60,000 on the start date stayed an expense. Cause: statement apply (`statements/service.py` apply loop) runs
  `transfers.settle` and `reverse_link.link_receipts` but never `ai.deposits.link_debit` / `link_credit`, which only the
  SMS/mail path (`ai/service.py`) calls. And an FD booked before its statement is imported has no later re-check.
- A credit card statement PDF attached to a mail ("Amazon Pay ICICI Bank Credit Card Statement for the period …") was
  read as a receipt of ₹23,544.64 (Dining Out) and sent to Review.
- ~630 model reads (95%) from imported mail sit in Review one card each. Imported mail never counts toward trust (no
  DKIM at import, 22.5) and that stays. Owner chose: group them by sender.
- "Open the mail" leaves Review for the Inbox page; owner wants a popup. HTML mail should show formatted by default.

## Design

1. **FD from statements.** In statement apply, for each fresh row that `transfers.settle` did not pair, call
   `deposits.link_debit` (debit) / `deposits.link_credit` (credit) exactly as `ai/service.py` does (same lock, same
   savepoint pattern; narration + reference as text); count them in the import result (`deposits` count) and show it in
   the result line. After every statement apply and after every mail import job finishes, sweep: for each of the user's
   `awaiting_source` deposits run `try_fund_existing_debit` (it already demands exactly one candidate and no rival).
   The FD card on Accounts (awaiting) gets "Look for the debit again" (POST `/deposits/{id}/find-debit`, same function,
   returns funded or "no single debit fits" with the reason). This fixes the owner's existing FD without a migration.
2. **Card statements are not receipts.** A receipt/attachment whose text is a card or bank statement (a statement
   period plus "total amount due"/"minimum amount due"/"statement date", or "statement for the period") makes no
   transaction and no Review item: the task completes with `parsed_result.not_receipt = "card_statement"` and the
   Processing page says "A card statement, not a purchase: import it under Statements". Rule-based, tested on the
   owner's wording; an ordinary invoice that mentions "statement" must still be a receipt.
3. **Review by sender.** `GET /review/model-reads/groups`: model reads grouped by sender (the same sender identity
   trust uses: mail From address / SMS header; imported mail included), each with label, kind, count, newest 3 samples
   (merchant, amount, date, account, category) and the item ids. Review's model-read area shows the groups ("HDFC Bank
   alerts · 214 reads", samples, "Approve these 214", "Show all"). Approve a group = the existing approve-all endpoint
   with those ids (409 on mismatch) and it counts once per sender toward trust; imported mail still never makes a sender
   trusted. Sorted by count. Items with a review flag (duplicate, transfer, FD, doubt) are never in a group.
4. **Mail popup.** "Open the mail" in Review opens a dialog over Review: mail key gate (asks once; the tab memory from
   f5bc14b), the message rendered by the same component as the Inbox page (extract it), password hints when the item is
   a locked PDF, "Open in Inbox" link, close returns focus to the link and keeps the scroll. Accessible dialog (focus
   trap, Esc, labelled), full screen at 360px. HTML mail shows formatted by default on both the popup and the Inbox page
   when there is an HTML part (it stays sandboxed with remote loads blocked); "Show plain text" toggles.

## Tests

- Statement row funds the waiting FD (auto) and pays out a maturity credit; two candidate FDs → nothing; the sweep after
  apply funds an FD whose debit was imported earlier; find-debit endpoint (funded / none / another user's FD 404).
- Card-statement text → no transaction, no Review item; an invoice with "statement" → still a receipt.
- Groups: grouping, counts, samples, flagged items excluded, approve group (ids mismatch 409, one trust count per
  sender, imported never trusted), user scoping.
- Frontend checks; Playwright: Review groups and the mail popup at 360/1280 (mocked API), focus return.

---

# Phase 22.8: holdings upload accepts any broker export (Kite first)

## Why

The owner uploaded Kite's holdings download and got "No holdings table found: need a header row with an ISIN column".
Kite's export has no ISIN (`Instrument, Qty., Avg. cost, LTP, Invested, Cur. val, P&L, Net chg., Day chg.`), and the
parser (`investments/parsing.py:_parse_table`) only finds a header whose cell is exactly "ISIN". Other brokers say
"ISIN Code", "ISIN No.", etc. The upload should work for any common export.

## Design

- Header detection: the first row (within the first 50 of a sheet) that has a quantity column and at least one of an
  ISIN column or a symbol/name column. ISIN aliases: isin, isincode, isinno, isinnumber. Symbol aliases add tradingsymbol,
  scrip, scripname, stock, security, securityname, tickersymbol; quantity aliases add qty, quantityheld, holdingqty,
  freequantity, totalquantity, balance; cost aliases add avgcost, averagecostprice, buyavg, buyprice. Quantity columns of
  "pledged"/"T1"/"collateral" are not the holding (Zerodha's quantityavailable rule stays, plus the others summed only
  when the export documents it: keep it simple — pick the total if present, else available).
- Rows without an ISIN are resolved by symbol from the free files paisa already fetches: the NSE CM bhavcopy
  (TckrSymb → ISIN, series EQ/BE/etc.; strip Kite suffixes like "-BE", "-SM", "-ST") and, for funds, AMFI NAVAll.txt by
  exact scheme name; plus BSE scrip code if a column has it and the BSE bhavcopy is already used (else skip). Cache the
  symbol map for the day. An unresolved row is kept out with a clear warning ("RELIANCEX: no NSE symbol found"), never
  guessed; the preview shows resolved ISINs and their names so the user can check before applying.
- Source label `kite_csv` when the Kite header set is seen. Error text when nothing fits names what it looked for.
- No network call in tests (fixtures for bhavcopy/AMFI maps). No new paid or keyed API.

## Tests

Kite CSV (real header, symbols incl. "-BE" and an SGB/ETF), Zerodha Console xlsx (unchanged), Groww (unchanged), a
generic "ISIN Code" sheet, unresolved symbol warning, a header deep in the sheet, a quantity column picked correctly,
MF by scheme name, preview shows resolved ISIN/name, apply works.

---

# Phase 22.9: cash, and Review re-checks items when an account number is added

## Why (owner)

- Cash payments leave no SMS or mail. ATM withdrawals are recognised (`merchant_rules.is_cash_withdrawal`, kept out of
  spend as `non_spend_reason == "cash"`) but the money never reaches the Cash account, so cash balance and cash spend
  are invisible. Owner chose: ATM fills Cash, itemised cash spends come out of it, and each month the cash withdrawn
  but never itemised shows as one "Cash spent, not itemised" line so totals stay right.
- The owner's debit card was not on the account, so many mail reads sit in Review as `no_account_match`. Adding the
  number only rechecks SMS/email from the last 90 days whose `raw_input` is still there
  (`ai/processing.recheck_unmatched`); mail `raw_input` is erased after processing, so mail never rechecks. Owner
  chose: every waiting Review item that found no account is matched again from its stored fields, no time limit;
  approved transactions are untouched.

## Design

1. **ATM → Cash.** A bank or card debit that `is_cash_withdrawal` recognises (SMS, mail, statement row) becomes a
   transfer bank → Cash when the user has exactly one active `cash` account; with none, one named "Cash" is created
   (type cash, user's currency); with more than one, Review asks which (a possible-transfer style card). Same status
   rules as the source (statement rows stay pending until the statement is approved; a pending SMS/mail debit is
   not converted automatically). Undo puts the expense back like other pairings. A "Move past ATM withdrawals into
   Cash" action on the Cash account (preview count, then convert; idempotent) handles history.
2. **Itemised cash spend.** Manual add and receipt upload can pick the Cash account (check it is offered and easy:
   a "Paid in cash" choice on receipt upload sets the account to Cash). Nothing else new.
3. **Cash spent, not itemised.** For each closed month (IST) in which Cash received money, a system-owned expense
   from Cash on the month's last day, category "Cash (not itemised)" (created if missing, an expense category under
   Miscellaneous), amount = the Cash account's balance at month end minus the user's "cash kept on hand" setting
   (default 0, on the Cash account), never below 0. Recomputed (not duplicated) when a cash transaction in that month
   is added, edited or deleted later, and when the setting changes; removed when the amount becomes 0. Marked so the
   user cannot edit it directly (explain on its detail page: "paisa keeps this up to date from your cash entries").
   Runs on a daily schedule and on those triggers; reports, budgets and the dashboard count it as spend.
4. **Re-check Review.** `recheck_unmatched` is replaced by a re-match from stored `parsed_result` fields (last four,
   amount, currency, direction, date, merchant): for every completed SMS/email task still in Review with
   `no_account_match` or `ambiguous_account_match`, run account resolution and, when it now resolves, book it through
   the same path as a fresh read (same confidence/trust rules, duplicates/transfers/deposits checks). No time limit,
   no `raw_input` needed, bounded per run (batches), idempotent. Triggers: an account's main or other number
   added/changed (as today), and a "Check Review again" button on Review (POST, shows "N items matched").
   Auto-dismissed messages are not brought back.

## Tests

ATM SMS/statement row → transfer to Cash (one cash account / none → created / two → Review); undo; past-withdrawals
conversion idempotent; the monthly line (amount, recompute on later entry, removed at 0, kept-on-hand setting,
never negative, not duplicated, not editable); re-check: mail task without raw_input matches after a number is added,
ambiguous stays, approved untouched, another user's untouched, button endpoint count; budgets/report include the line.

---

# Phase 22.10: Review list view, bulk dismiss, steady card actions

## Why (owner)

- In the Review grid, cards in one row have different heights, so the action buttons (Create, Dismiss, View
  receipt) sit at different heights card to card and "jump around" while the owner works down the page.
- After a mail import there are hundreds of items. The owner wants a compact list view with a per-row expand, and to
  select many items at once and dismiss them together.

## Design

1. **Steady actions in the grid.** Cards in a row stretch to the row height, and the action row is pinned to the
   card's bottom (`margin-top: auto` in a column flex card), so buttons line up across a row. Long merchant names
   are clamped to two lines with the full name in `title` and in the expanded/detail view. Tokens only.
2. **List view.** A Grid/List toggle on Review, remembered per device (localStorage). A list row shows: checkbox,
   kind badge, confidence, merchant (one line, ellipsis), date, account or "No account", amount, and an expand
   button (`aria-expanded`). Expanding shows the full existing card body and its actions in place (reuse the card
   component; no second copy of the action logic). Works at 360px (row wraps to two lines; amount stays visible);
   44px targets. Group-by-sender cards (22.7) keep working in both views.
3. **Select and dismiss many.** Checkboxes in both views; "Select all shown" (only the items currently loaded and
   visible after filters, never hidden ones) and a count bar: "N selected · Dismiss · Clear". Dismiss asks once
   ("Dismiss N items? You can undo right after.") and calls one endpoint:
   `POST /review/dismiss-many` with `{items: [{kind, id}]}` (max 500), owner-scoped. Each item takes exactly the path
   its single Dismiss/Discard button takes today (same locks, same refusals). Each item runs in its own savepoint;
   items that are refused or already handled are reported, not fatal. The result is `{dismissed: [...],
   skipped: [{id, reason}]}`. An "Undo" toast restores exactly that batch (`POST /review/undismiss-many`) when the
   single-item action is reversible today. If the single action for some kind cannot be undone, the confirmation
   says so and that kind is listed by count.
4. Nothing else changes: no automatic dismissal, no change to which items reach Review.

## Tests

Bulk dismiss: mixed kinds, another user's id refused, an already-dismissed or locked item skipped with a reason,
more than 500 refused, one failing item does not stop the rest, undo restores exactly the batch and nothing else.
Frontend: build, check:tokens/contrast/hints; Playwright (bundled Chromium only, mocked API) at 360 and 1280: grid
buttons aligned in a row of unequal cards, list view toggle remembered, expand, select all shown, count bar,
confirm, undo toast, no horizontal overflow.

---

# Phase 22.11: a card statement mail is not a purchase

## Why (owner)

An "Amazon Pay ICICI Bank Credit Card Statement for the period October 13, 2026 to November 12, 2026" mail was read
from its body as a ₹22,985.29 expense on the card and waits in Review (EMAIL, 95%). The bill payment itself was
correctly paired as a transfer to the card, so this pending item looks like a leftover half of that transfer. It is
not: it is the statement notice, and booking it would count the month's spend twice. 22.7's card/bank statement rule
(`ai/card_statement.is_card_statement`) runs only on receipt attachments (`receipt_processor`), never on a mail or
SMS body.

## Design

1. **Mail and SMS bodies.** Before a mail (subject plus body) or SMS read is booked, run the statement rule on its
   text. Add one more card-notice branch for bodies only: card wording, AND a statement period or date (`_STATEMENT`),
   AND "total amount due" or "minimum amount due". A plain spend alert ("spent Rs X on your credit card") never has
   a statement period, so it is not caught. When it matches, no transaction is made. The task keeps its parsed
   fields with `unlinked_reason = "card_statement_notice"`, an information-only reason: it is added to
   `review.service.INFO_ONLY_REASONS`, so it stays out of Review and shows on Processing as "A card statement
   notice, not a purchase. Import the statement under Statements." The 22.7 override ("Not a statement: read it as
   a receipt" / `not-statement`) also works here and books it through the normal path.
2. **Items already waiting.** A one-time, idempotent sweep (in the existing daily or startup job pattern, bounded,
   owner by owner) finds Review transactions that are `pending_review`, came from email or SMS (`ai_source`), and
   whose stored description and merchant match the card rule on the stored fields (card wording plus "statement
   for the period" or "statement date/period"). Each one is discarded the way the single Discard button does it,
   and its task is marked `card_statement_notice`. Confirmed or approved transactions are never touched. Message
   text is not needed (mail text is erased); nothing new is stored or logged.
3. Spend alerts, payment confirmations ("payment of Rs X received towards your card") and the transfer pairing are
   unchanged.

## Tests

ICICI/HDFC/SBI-style statement notice mail bodies (subject "Credit Card Statement for the period ...", total and
minimum amount due) are set aside with the info-only reason and are not in /review/pending; a spend alert and a
payment-received mail on the same card still book; the override books it; the sweep discards a waiting notice
transaction, is idempotent, leaves an approved one and another user's alone; a statement PDF attachment keeps its
22.7 behaviour.

---

# Phase 22.12: Processing as a pipeline with batches

## Why (owner)

After a 500-mail import the Processing page is a grid of identical "Email from Inbox · Waiting" cards. Nothing says
how far the import got, and most rows cannot be clicked. The owner chose "Pipeline + batches" and asked that it look
good, not basic.

## Design

1. **Stage strip (top).** Six stages, each with a live count: Waiting, Reading, Booked, In Review, Set aside
   (dismissed, duplicate, merged, statement, deposit, information-only), Failed. They are connected left to right by a
   flow line. While anything is Waiting or Reading, small dots travel along the line (CSS animation, tokens only; it
   stops with `prefers-reduced-motion`). A stage is a button: clicking it filters the list below. Counts come from a
   new `GET /ai/tasks/summary` (owner-scoped, one grouped query): counts per stage overall and per batch.
2. **Batches.** Every task belongs to a batch:
   - a mail import: a new nullable `ai_tasks.mail_import_id`, set by the importer; migration 0021;
   - a statement import (the existing `statement_import_id`);
   - otherwise live mail, SMS or uploads, grouped by IST day ("Mail, 12 Dec").
   A batch row shows its name, when it started, the total, a segmented progress bar (one segment per stage, coloured
   by stage tokens), the per-stage counts, and the time left while it runs (from the observed rate). Running batches
   come first, then the newest. A batch row expands into its items.
3. **Items.** Every item row is clickable and opens a side panel (a bottom sheet at 360px). The panel holds:
   - what was read (merchant, amount, date, account, category and the category's source);
   - the outcome and its reason;
   - links to the mail (OpenMail popup), the receipt or the statement, and the transaction or Review item;
   - the existing actions (retry, send to Review, not a statement...).
   The list is paginated on the server (`GET /ai/tasks` gains `stage` and `batch` filters and a cursor) instead of the
   fixed 100.
4. **Look.** It follows the active theme: stage colours from tokens, numbers in the display face, and progress bars
   that animate their width as counts change. Polling every 3 s while anything runs, every 30 s when idle. 44px
   targets. At 360px the strip becomes a horizontal scroller of stage chips with counts.

## Tests

Summary counts per stage and per batch (owner-scoped; another user's tasks are not counted); mail import tasks carry
`mail_import_id`; stage and batch filters and the cursor; migration 0021. Playwright (bundled Chromium, mocked API)
at 360 and 1280: the strip with counts, the flow animation present and absent under reduced motion, a batch with its
progress bar, stage click filters, the item panel opens with mail, transaction and actions, no overflow.

---

# Phase 22.13: icons, Sources that open, why a category, Categories clarity

## Why (owner)

- Accounts have a free-text "icon" field that nothing shows; categories and tags have none. The owner chose an
  emoji picker.
- A transaction's Sources row ("Email · 14 Dec") cannot be opened; the owner wants to go to the mail, receipt or
  statement.
- "Youtube" ₹299 was filed under Credit Card Fees, and nothing says whether the model, a rule or history chose it.
  The choice is stored only on the task (`parsed_result.category_source`).
- Categories showed ₹0: it counts only approved expenses from the last 30 days, and the page does not say so. The
  owner chose to keep approved-only. The expand caret is a 20px "▸" that looks like a dot.

## Design

1. **Emoji icons.**
   - Migration 0022 adds `icon` (varchar 16, nullable) to categories and tags. The existing account `icon` is kept
     and limited to one emoji in the schema.
   - Validation: one emoji grapheme (including ZWJ sequences and skin tones), or empty.
   - A shared `EmojiPicker` component: a searchable grid (bundled emoji names, no network), recent picks, and a
     "type your own" field. It is used in the account, category and tag forms.
   - The icon is shown wherever the name is: account cards and the account detail hero (in place of the type glyph
     when set), category rows, tag chips, and the transaction list and detail.
2. **Sources open.** `GET /review/duplicates/evidence/{tx_id}` rows gain `origin` from `review/sources.resolve()`.
   Each Sources row becomes a button:
   - mail opens the OpenMail popup;
   - a receipt opens the ReceiptViewer;
   - a statement links to its import;
   - an SMS shows the stored read.
   A row whose source is gone says so.
3. **Why this category.**
   - Migration 0022 adds `transactions.category_source` (history|rule|llm|llm_abstain|fallback|manual|receipt,
     nullable). It is set wherever reads book a transaction and wherever a user edits the categories ("manual").
   - The detail page shows one line under Components: "Category picked by the model", "...from your earlier
     'Youtube' entry", "...by a rule", "...set by you".
   - When the user changes a model-picked category, the existing history rule learns it (check that it does, for
     mail reads too).
   - Also check the categorizer prompt and the debit flow for why a bare subscription merchant lands in Financial.
     Add a keyword rule for common subscriptions (youtube, netflix, spotify, prime video, hotstar, apple.com/bill,
     google play) mapping to Subscriptions.
4. **Categories clarity.** The header shows the range and the rule ("Last 30 days · approved spends only") with the
   existing range control. The caret is a 44px target with a clearly visible chevron. The whole row toggles, and the
   edit pencil stays separate.

## Tests

Emoji validation (single emoji, ZWJ, skin tone, text refused); icons saved and returned for accounts, categories and
tags; migration 0022; evidence rows carry origin (mail, receipt, statement, gone; owner-scoped); category_source set
for history, rule, llm, fallback and manual edit; subscription keywords map to Subscriptions; the categories header
text. Playwright at 360 and 1280: the picker (search, pick, type), icons shown on cards, chips and rows, the Sources
mail popup, the caret target size, no overflow.

---

# 22.14 Review sections, go to the exact item, FD balance, grouped Accounts

## Why (owner)

- Review mixes "Needs account", "Duplicate", "Transfer" and "New" items in one list sorted by date. The owner wants
  them grouped by kind.
- An FD whose funding debit waits in Review says so, but there is no way to reach that debit: finding it by hand in
  a long queue is not possible. Any "go to Review" link should scroll to the item and highlight it.
- The FD detail page header shows ₹0.00 while the debit waits. The account card already shows the principal; the
  detail hero does not.
- Accounts is one flat grid. The owner wants sections: bank accounts, credit cards, FDs, brokerage and so on.
  (There is no loan account type today; none is added here.)

## Design

1. **Review sections by kind.**
   - Loose items, the ones not in a statement group or a sender group, are split into sections in this order:
     Needs account (`unlinked`), Duplicates (`possible_duplicate`), Transfers (`possible_transfer`), Possible
     matches (`potential_match`), Fixed deposits (`fixed_deposit`), New (`transaction`). Any unknown kind falls into
     a last "Other" section, so nothing is ever hidden.
   - Each section has a header showing the label and the count, collapsible with a 44px target. Its open state is
     stored in localStorage (`paisa.review.sections`). Inside a section, items keep their current order.
   - The header has "Select all" for its bulk-dismissable items when the section has any (BULK_KINDS).
   - Sections are used in both the grid view and the list view. Statement groups and sender groups stay as they
     are, above the sections. Empty sections are not shown.
2. **Go to the exact Review item.**
   - Review accepts `?focus=<kind>:<id>`, the same key the page already uses per item (`keyOf`).
   - On load:
     1. Find the item.
     2. If it is hidden, make it visible: clear a "Show all" sender filter or show every card if it sits in a sender
        group, open its statement group, open its kind section, and expand its row in list view.
     3. Scroll it into view (`block: 'center'`).
     4. Highlight it for about 3 s with a token-based outline that respects `prefers-reduced-motion`.
     5. Move focus to the card for keyboard and screen-reader users.
   - If the item is not pending any more, show a toast: "That item is no longer waiting in Review." Then remove the
     param with `replace`.
   - Expose the key a deposit needs: `DepositOut` gains `funding_review_key` and `closure_review_key`
     (`"<kind>:<id>"` or null). The server computes them from the pending item that holds the funding or closure
     transaction, which may be a plain pending `transaction` or a transfer/duplicate pair item. Check which item kind
     actually carries an FD funding debit today, and resolve to that.
   - DepositPanel: the funding and closure notices each get a "Go to it in Review" link to `/review?focus=<key>`
     when the key is set.
   - Other existing "go to Review" links should pass `focus` too where they know the item. List the ones changed in
     the report.
3. **FD detail balance.** While `funding_pending` is set, the AccountDetail hero shows the principal with "Debit
   waiting in Review" as its secondary line, the same as AccountCard. Factor the rule into one helper used by both.
4. **Accounts grouped by type.**
   - Sections in this order: Bank accounts (`bank`), Credit cards (`credit_card`), Wallets and cash (`wallet`,
     `cash`), Fixed deposits (`deposit`), Brokerage (`brokerage`), then Splits (`splits`) and any unknown type under
     "Other".
   - Each section heading shows its count and its total in the default currency, using the same conversion and the
     same "without a rate" exclusion as the page's Net total.
   - Empty sections are hidden. The grid layout inside a section is unchanged, and swipe edit/delete still works.

## Tests

Backend: `funding_review_key` points at the pending item holding the funding debit, for each kind it can sit in. It
is null once approved, owner-scoped, and the same for the closure key.

Frontend, Playwright at 360 and 1280:
- Review shows the sections in order with their counts, collapses them, and remembers that.
- Select all inside a section works.
- `?focus=` on an item inside a collapsed section, inside a statement group, and inside a sender group scrolls to it
  and highlights it.
- A stale `?focus=` shows the toast.
- The FD detail hero shows the principal while the debit waits.
- Accounts shows the sections with their totals.
- No horizontal overflow; `check-tokens` passes.

---

# 22.15 Upcoming-debit notices are not spends; date filters that never drop silently

## Why (owner)

- HDFC sends "There is an upcoming E-mandate (Auto payment) of INR 299.00 for Youtube. Amount will be debited from
  your HDFC Bank Debit Card ending 4699 on 14/12/2026. SI Hub ID: ..." The model books it as a spend at 95%. When the
  real debit arrives, the two then show up in Review as a duplicate pair. The owner asked whether to fine-tune the
  model or change the prompt.
  - Answer: neither. This is a fixed bank template, and a rule catches it with no model involved, as 22.11 did for
    card statement notices.
- The Transactions date filter "does nothing", and no date reaches the request. The architect reproduced it in
  Chromium at 390px:
  - A click in the middle of the date box lands on the month or year part.
  - Typing the full date from there leaves the box incomplete, and `e.target.value` is `''`.
  - `cleanFilters` then drops the empty date without a word. Apply sends no date, and the panel closes as if it
    worked.
  - The same happens with any half-filled date on any width.

## Design

1. **Upcoming-debit notice rule.** Add `backend/app/ai/debit_notice.py` with `is_upcoming_debit_notice(text)`. It
   has the same shape and placement as `card_statement.is_card_notice`, and is called next to it in
   `ai/service.py` for debit reads only.
   - A match needs a future-tense debit phrase: "will be debited", "is due to be debited", "upcoming (e-)mandate",
     "upcoming auto(-)payment", "pre-debit notification", or "scheduled to be debited".
   - It also needs no past-tense money-moved phrase: "has been debited", "was debited", "debited from ... on" with a
     date in the past relative to the message date, "spent", "txn", "transaction of".
   - Recognise the common Indian bank templates (HDFC E-mandate/SI Hub, ICICI/SBI/Axis "pre-debit", NACH/standing
     instruction reminders, card "auto-debit for ... will be processed") as fixtures.
   - Result: the same "info" outcome and `unlinked_reason` handling as card notices, with a new reason
     `upcoming_debit_notice` in INFO_ONLY_REASONS. Processing shows it as set aside, with the reason "Reminder of
     a future debit, not a spend".
   - The override is the same as card notices: "Not a reminder: book it" goes through `rematch_task`.
   - Old reads: a once-only sweep like card_notice_job (job_runs markers `debit_notice_sweep...`) moves existing
     pending model-read transactions that match into the notice state. It never touches confirmed transactions.
     List the count in the log.
2. **Date filters.**
   - Read dates from `e.target.validity.badInput` as well as the value. If a date box is half-filled, Apply keeps
     the panel open and shows an inline error under that box ("Enter the full date, or clear it"). No request is
     sent.
   - From > To is refused inline the same way.
   - Add quick ranges above the date boxes: This month, Last month, Last 30 days, This year, All time. They set both
     dates (Indian calendar, local date, no UTC drift), so most users never type a date.
   - Show the applied filters as removable chips above the list, for example "1 Oct – 31 Oct 2026 ×" or "Expense
     ×". Removing a chip re-runs the query, so it is always visible what is applied.
   - Keep the applied filters in the URL (`?date_from=...&date_to=...&type=...`), so a reload or back keeps them and
     a link can share them. This extends the existing `tag_ids` deep link.
   - Date boxes keep `min-width:150px`.

## Tests

Backend:
- The rule matches the HDFC E-mandate text above and at least 4 other bank templates.
- It does not match real debits ("has been debited", a card spend, a UPI debit, an NACH debit done today).
- It never applies to credits.
- Old pending reads are swept once, confirmed ones are untouched, and the override books the read.

Frontend, Playwright at 390 and 1280:
- A half-typed date blocks Apply with the inline error.
- A quick range sends both dates.
- A chip shows and removes the filter.
- Reload keeps the filters.
- No overflow; `check-tokens` passes.

---

# 22.16 Accounts linked to senders (Amazon Pay and other wallets)

## Why (owner)

- Amazon Pay mails ("Your payment to Zomato Limited was Approved ... Transaction ID P04-... Payment date ...") carry
  no account or card number. Account matching is by last four only, so every one lands in Review as Needs account.
  The owner pays this way often.
- Matching by the name "Amazon Pay" is wrong: the Amazon Pay ICICI credit card is a different account.
- The same sender also mails order and booking receipts (a flight: "Order Total ₹13796.00, Amazon Order ID ...")
  that were paid by a card. The card's own alert arrives too. So a mail from the sender does not always mean money
  left the wallet.
- The owner accepts checking a few items a week in Review.

## Design

1. **Sender link on an account.**
   - Accounts gain a list of linked senders: the mail address, or its domain, whose DKIM proof paisa already checks
     (22.5), and SMS sender IDs. This means a new table or JSON column, migration 0023 with down_revision '0022'.
     Owner-scoped, and unique per owner, so one sender can link to one account only.
   - Only a DKIM-verified mail sender, or an SMS sender ID, counts. An unverified From never matches.
   - It is used only when the read has no account or card number. A number always wins. So Amazon Pay ICICI card
     mails, which name the card ending, still go to the card.
   - The account form shows the linked senders, and you can remove them there.
2. **Learn from Review.** When the owner picks an account for a Needs account item whose sender is verified, offer
   "Always use <account> for mail from <sender>?" One click adds the link. Never add one silently.
3. **Match the funding leg with a cross-account twin rule.** Revised by the owner: there is no hold, no job, and
   no waiting state.
   - A read whose account came only from a sender link is booked to that account at once, like any other read.
   - A new rule in `ai/duplicates.py`, `linked_twin`, gives a "possible" hit when:
     - one side came from a sender link and the other is on a different account;
     - both have the same amount, direction and currency;
     - their times are within ±15 minutes. Use the payment time in the mail when present, otherwise the message
       date, never the import time.
   - The existing same-account twin rule is unchanged.
   - It works in either order. `find()` already runs for every new read against stored evidence, so a card or bank
     leg that arrives first flags the linked read, and one that arrives later is flagged itself. Bulk imports work
     the same way.
   - Such pairs go to Review as possible duplicates and are never merged automatically (the Phase 18 policy).
   - On merge, the card or bank account is kept. The merchant, order ID and line items come from the linked read
     when the kept side lacks them.
   - Evidence records that its account came from a sender link (migration 0023).
   - Owner's reasoning: every payment produces a mail from whatever paid it (card, bank, or Amazon Pay's own debit
     mail), so matching on stored mail at read time is enough, and a few Review checks a week are fine.

## Tests

Backend:
- A linked sender books a numberless read to the account.
- A read with a card number ignores the link.
- An unverified From is ignored.
- Learn-from-Review creates a link only on accept.
- Cross-account twin:
  - The leg first, then the linked read: Review.
  - The linked read first, then the leg: Review.
  - 16 minutes apart: no flag.
  - A different amount: no flag.
  - The same-account twin is unchanged.
  - Bulk import order does not matter.
- Owner scoping, and migration 0023.

Frontend, Playwright at 390 and 1280:
- The account form sender list.
- The Review "always use" offer.
- No overflow; `check:tokens` passes.

---

# 22.17 Reward credits, and "Set balance" on an account

## Why (owner)

- Amazon Pay mails a reward credit: "Thank you for using Amazon Pay ICICI Bank Credit Card. We have added reward
  points ... to your Amazon Pay balance 'Gifts and Credits'. Received / Amount / Amazon Pay eGift Card ₹3,895.00 /
  Reference ID ...". The mail has no number.
  - Nothing deterministic says it is a credit. "Thank you for using ... Credit Card" can lead the model to read it
    as a ₹3,895 card spend.
  - The category is left to the model.
  - With 22.16 the sender link puts it on the wallet, but the direction and category still need to be right.
- After importing six months of mail, an account's balance can differ from the bank's. The owner asked for an
  adjustment option, but only if it is really needed.
- Architect's decision: no new adjustment transaction type.
  - A plain transaction would count as spend or income in budgets, categories and reports.
  - Accounts already have `opening_balance` (in the form, and used by `_balance_stmt`).
  - What is missing is a way to say "the balance today is X" without doing the arithmetic.

## Design

1. **Reward and gift-card credits.**
   - `backend/app/ai/reward_credit.py` gets `is_reward_credit(text)`. It matches when the text has:
     - a credit phrase: "added ... to your (Amazon Pay|wallet|...) balance", "reward points ... (added|credited)",
       "cashback (of ...)? (credited|added)", or "Received" together with "eGift|gift card";
     - and no spend phrase. Reuse the 22.15 money-moved veto idea, but note that "Thank you for using" alone must not
       veto.
   - When it matches, the read is forced to `type=credit` and the category to `income/refunds-and-cashback`
     (`category_source="rule"`).
   - It also never becomes a card statement or debit notice.
   - Place it where the 22.11 and 22.15 checks run. The model still extracts the amount and the merchant.
   - Fixtures: the Amazon Pay reward mail above (sanitised), a bank cashback credit SMS, and a CRED reward. As
     negatives: a card spend that mentions "earn reward points", and a statement that lists reward points earned.
2. **Set balance.**
   - The account detail gets a "Set balance" action. The owner enters the real balance today. For a credit card,
     that is the amount owed, entered as the bank shows it; follow the existing card sign convention.
   - The server sets `opening_balance` so the computed confirmed balance equals the figure:
     `POST /accounts/{id}/set-balance {balance}` sets `opening_balance += balance − current_balance`, returns the
     new balance, and is owner-scoped. It is refused for splits, deposit and cash-rollup accounts where the balance
     is derived.
   - The form shows the current computed balance and the difference before saving.
   - If the account has items pending in Review, it warns: "N items still wait in Review; approving them will move
     the balance again. Clear Review first for an exact figure."
   - No transaction is created, so budgets and reports are untouched.

## Tests

- The reward rule matches the fixtures and not the negatives; a forced credit gets the Refunds & Cashback category.
- set-balance: the arithmetic for bank and credit card, owner scoping, refused types, and the pending-count warning
  data.
- Playwright at 390 and 1280: the Set balance flow and the warning; no overflow; `check:tokens` passes.

---

# 22.18 Assign many Review items to an account; duplicate check when Review books a read

## Why (owner)

- The owner imported months of mail through Apple Mail. Amazon Pay payment mails have no number, so they wait in
  Review as Needs account.
  - The 22.16 sender link never applies to them: imported mail is never DKIM-checked (`mail/service.py`, `source !=
    "import"`), so `trusted.sender_of` gives None.
  - Re-uploading changes nothing: imports are de-duplicated by Message-ID.
- Assigning them one by one is not practical.
- Gap found:
  - `review.service.create_from_task` runs the bank comparison only for OCR receipts.
  - A mail or SMS read booked from Review never gets its evidence recorded and never goes through `dup.find`.
  - A Zomato order mail and its Amazon Pay payment mail, both assigned by hand, become two silent expenses.

## Design

1. **Duplicate check on booking from Review.**
   - When `create_from_task` books a mail or SMS read, record its primary evidence as the worker does: a `Candidate`
     from the stored read, with the read's own time, content hash and rrn where stored.
   - Then run `dup.find`:
     - An exact `duplicate` hit is not merged automatically from here. It shows as a possible duplicate, because
       the owner is acting and should see it.
     - A `possible` hit (twin, linked_twin, mail_text, ...) puts the new transaction in Review as a possible
       duplicate, exactly as at read time.
   - Same locks as the worker: `dup.lock_user` first.
   - Applies to the single Create and to the bulk action. Check whether the stored read keeps enough (occurred_at,
     precision, content_hash) after the raw input is erased; use what is stored and note any gaps.
2. **Assign many.**
   - `POST /review/assign-many {account_id, task_ids[] (max 500), from_sender_group?: key}` books each selected
     Needs account item to the account through the same `create_from_task` path, each in a savepoint.
   - The result counts booked, flagged as possible duplicates, and failed with a reason.
   - Owner-scoped. Only `unlinked` items whose type is mail or SMS. The account must be active and of a linkable
     type (wallet, bank, credit_card: `sender_links.LINKABLE`).
   - When the call comes from a sender group, the owner has confirmed that the sender's mail belongs to this
     account. Mark the evidence `via_sender=True`, so `linked_twin` compares it with card or bank debits on other
     accounts (±15 min, same amount). This applies to the bulk path only.
   - It never creates an `account_senders` link: imported mail is unverified.
3. **Review UI.**
   - The bulk toolbar (22.10) gets "Assign to account…" when the selection contains Needs account items. It opens an
     account picker, then shows a summary toast: "38 booked to Amazon Pay · 6 may be duplicates · 1 failed".
   - Each sender group header (22.7, ModelReadGroups) whose group contains Needs account items gets "Assign all to
     account…", which sends `from_sender_group`.
   - After the call, the list reloads. Flagged items appear in the Duplicates section (22.14).

## Tests

Backend:
- Single Create of a mail read runs `dup.find`:
  - Zomato and Amazon Pay mails on the same account 3 minutes apart: a possible duplicate.
  - An unrelated read: stays booked.
- assign-many:
  - books N reads and flags twins;
  - from a sender group, a card debit on another account within 15 minutes is flagged (`linked_twin`); 16 minutes
    apart, not flagged;
  - refuses non-unlinked items, foreign tasks and accounts, deposit, splits and cash accounts, and more than 500
    items;
  - one bad item does not undo the others;
  - never creates an `account_senders` row.

Frontend, Playwright at 390 and 1280:
- Select, then Assign to account, then the summary toast.
- The sender group "Assign all".
- No overflow; `check:tokens` passes.

---

# 22.19 Looser receipt matching, receipts picked up when Review books, Amazon Pay pairs by day

## Why (owner)

- Receipt matching is exact to the paisa. Real cases break:
  - a COD order: the receipt says ₹113.57 and the driver was paid ₹114;
  - Rapido rides: several rides close together, and the mails arrive late.
  - An amount that is close never matches, not even as a possible match. The owner calls "no match at all" broken.
  - Time vetoes based on a mail's arrival time reject real pairs when the mail is delayed.
- Owner: loosen significantly. Obvious matches merge directly; everything plausible goes to Review.
- Bug: a transaction booked from Review never looks for waiting receipts. `reverse_link.link_receipts` runs only in
  the worker's `_book_read` and in statements, not in `review.service.create_from_task` (single Create and 22.18
  assign-many). Imported Amazon Pay mails assigned in bulk therefore never pick up their receipts.
- Amazon Pay pairs: the owner wants the `linked_twin` window widened to the same Indian day, going to Review. A
  ±15 min window misses delayed mail and imported mail (day precision). Obvious pairs should still merge by
  themselves.

## Design

1. **Receipt matcher** (`ai/transaction_matcher.py`; the forward path and `reverse_link` share `judge` and
   `decide`).
   - Auto-merge (obvious) requires exactly one candidate and no splits, and one of:
     - a shared reference (unchanged);
     - an amount that is exact or differs by rounding only (`|diff| < ₹1`), on the same Indian day, with a printed
       time and a bank time within the existing 60-minutes-before / 5-minutes-after window, and no payment-line
       conflict.
   - Possible match (Review):
     - the amount is within `max(₹10, 5% of the receipt total)`;
     - the Indian day is within ±2 days;
     - any other mismatch: no printed time, no bank time, outside the window, another day, cash, another card, a
       tie, or splits.
     - Remove the 3h/4h time veto entirely. Delayed mail makes arrival times unreliable, and Review decides.
   - The candidate query (`find_candidates`) widens to the amount band and ±2 days, still restricted to expenses
     not already carrying a receipt and not paisa's own cash rollup line.
   - Ranking within a tie: the exact amount first, then the smallest amount difference, then nearness in time,
     then nearness in day.
   - The Review possible-match card shows the difference ("Receipt ₹113.57 · paid ₹114.00 · ₹0.43 more") and the
     day gap.
   - On merge with a different amount, the bank transaction's amount stays (it is what was paid). The difference
     becomes a "Tax/fees/rounding" component (`BALANCING_DESCRIPTION` already exists): positive or negative, in
     the category of the largest line item. `build_components` may already do this; check it, and that undo
     restores everything.
2. **Receipts picked up when Review books.**
   - `create_from_task` (single and assign-many) calls `reverse_link.link_receipts(session, tx)` for debit
     mail/SMS reads, after the 22.18 duplicate check, in the same DB transaction, as the worker does. It is skipped
     when the duplicate check flagged the new transaction.
   - Also check every other path that creates a bank debit: manual transaction create, statement rows (already
     done), and Review undo-duplicate. List them in the report and wire them where it is sensible.
3. **Amazon Pay pairs** (`ai/duplicates.py` `_is_linked_twin`).
   - The window becomes the same Indian day, and any precision is allowed, including day-only. It stays a
     possible duplicate in Review.
   - The `find()` candidate query must cover the whole IST day for `via_sender` candidates and counterparts. Do not
     widen the other rules' windows.
   - Obvious pair, merged automatically: exactly one counterpart on that day, both sides timed to the minute or
     better, within 10 minutes, same amount, direction and currency.
     - The merge uses the same code path as Review "Same" (22.16 `_wallet_yields`: the card or bank leg survives
       and takes the wallet mail's merchant). It is recorded so that undo works, and it is shown under Review's
       auto-added list so the owner can check it.
     - Two or more counterparts: Review, never automatic.
   - The same-account `twin` rule (10 min) is unchanged.
4. **Merge all.** Review's Possible matches section gets "Merge all with one candidate". It lists how many will
   merge, asks for confirmation, then merges each item through the existing single merge path in its own
   savepoint, and reports merged / failed. Items with ties are skipped.

## Tests

Receipt matcher:
- ₹113.57 against ₹114: a possible match, not none. Merging gives two components (items plus +₹0.43
  Tax/fees/rounding), and undo restores everything.
- ₹113.60 against ₹114 with a timed same-day single candidate: auto (rounding).
- A receipt one day later with no time, exact amount: a possible match.
- Two days apart: a possible match. Three days: none.
- ₹100 against ₹111: none (outside the band). ₹1,000 against ₹1,040: a possible match (within 5%).
- A tie of exact and near candidates ranks the exact one first and stays in Review.
- The old veto case (print 5 hours after the bank time): now a possible match.

Review booking:
- A single Create and assign-many of a mail debit pick up a receipt waiting in Review (auto or possible, by the
  same rules).
- A flagged duplicate does not.

linked_twin:
- Same day, 6 hours apart: Review.
- Day-precision imported read against a timed card debit on the same day: Review.
- The next day: none.
- One timed counterpart within 10 minutes: merged automatically, card leg kept with the wallet merchant, undo
  works.
- Two counterparts: Review.
- Same-account twin unchanged.

Merge all:
- Merges only single-candidate items.
- One failure does not undo the others.
- Owner-scoped.

Playwright at 390 and 1280:
- The difference line on the possible-match card.
- Merge all, with its confirmation and result.
- No overflow; `check:tokens` passes.

---

# 22.20 Transfer headings and HDFC payee names (done by the architect)

- A transfer paisa made from a message (card bill payment, wallet top-up, ATM cash, FD funding) is headed by the
  account the money went to, not the bank's words ("CRED Club"). The description is not rewritten: statement matching
  reads it. `transactions.schemas.display_title` gives a `title` on `TransactionOut` and on the account page's
  `TransactionSummary` (there it names the other side). Manual transfers and split settlements keep their words.
  The detail page shows the description in the meta line when the heading differs.
- HDFC's UPI mail says "towards VPA x@paytm (NAME)". The deterministic payee pattern knew only "to VPA x NAME", so
  the description fell back to the mail subject ("You have done a UPI txn"). The pattern now takes "towards" and a
  name in brackets; "(UPI Ref 1)" is still not a name.

---

# 22.21 Order mails match their payment; accounts take senders

## Why (owner)

- Review's Needs-account section lists mail from swiggy.in and zomato.com with "Assign all to account…". The owner
  never wants to put Swiggy or Zomato on an account: these are order mails for a payment made on a card, a bank
  account or Amazon Pay. They should find that payment, like a receipt does, and never sit in Needs account.
- Today every mail goes through `_book_read` (the bank-alert path). A read with no card or account number and no
  sender link stops at `unlinked("no_account_match")`. It is never compared with existing transactions, and
  `reverse_link` (which only looks at receipt tasks, `UNLINKED_REASONS = ("no_account", …)`) never picks it up when
  the debit arrives later. The 22.19 receipt matching therefore never applies to mail-body order mails.
- The owner wants to set "mail from amazonpay.in goes to the Amazon Pay account" on the account itself, and have it
  apply to the mail already imported. 22.16 links work only on live DKIM-checked mail and are created only from a
  Review toast; imported mail is never DKIM-checked, so 83 imported Amazon Pay reads sit in Needs account forever.

## Design

1. **Order mail = receipt-like read.** In `_book_read`, a debit read with no `last_four` that finds no account (no
   number, no sender link) is matched against existing transactions with the 22.19 receipt rules
   (`transaction_matcher.find_candidates` with `account_id=None`, `facts`, `decide`): same band
   `max(₹10, 5%)`, ±2 IST days, same auto-merge conditions (shared reference, or `|diff| < ₹1` with a timed same-day
   single candidate in the window).
   - Auto-merge: the mail becomes evidence on the bank/card/wallet transaction (`via` the existing merge path, with
     undo, listed under Review's auto-added). The transaction takes the order mail's merchant as description when
     its current description is the bank's words (a VPA, "UPI-…", the fallback subject); never over a description
     the user typed. Any amount difference becomes the Tax/fees/rounding component as in 22.19. Undo restores all.
   - Possible match: Review's Possible matches section, same card as receipts (difference line, day gap), same
     Merge / Not this one actions, included in "Merge all with one candidate".
   - No candidate: the read waits with a new reason `awaiting_payment`, not `no_account_match`. It is not in Needs
     account and not in the Review badge count. Review shows it in its own collapsed section "Waiting for their
     payment" (count, per-sender groups like today), each with "Book it on an account…" (the existing assign) and
     Dismiss. Copy: "An order mail with no card or account number. It joins its payment when the bank or wallet
     message arrives."
   - Reverse path: when a debit is booked (worker `_book_read`, Review create/assign-many, manual create, statement
     rows: every place 22.19 calls `link_receipts`), waiting `awaiting_payment` reads are judged with the same rules
     as waiting receipts. Extend `reverse_link` rather than adding a second matcher.
   - Credits (refund mails with no number) keep today's behaviour (`no_account_match`), so do reads that carry a
     number no account has: those genuinely need an account.
   - Existing data: a one-off re-check (the 22.9 Review re-check path, from stored fields) moves current
     `no_account_match` debit reads without `last_four` through the new rule, so the owner's waiting Swiggy/Zomato
     reads match or move to "Waiting for their payment" after upgrade. Run it at startup once per user or from the
     existing "Re-check" action; say which in the report. Imported mail keeps day precision (22.18
     `_stored_moment`).
2. **Senders on the account.**
   - Account page (wallet, bank, credit card only, `LINKABLE`): a "Mail senders" list (label, remove) plus
     "Add a sender": a mail address field. The server lower-cases and hashes it exactly as `trusted` does; the address
     itself is never stored (label = domain, as today).
   - Review's sender-group "Assign all to account…" modal gets a checkbox "Always use this account for mail from
     <label>" (off by default). When checked, the assign also creates the link for that group's sender.
   - A link created by the user applies to:
     - live mail only when DKIM-aligned (unchanged: a spoofed live From never books);
     - imported mail (`source == "import"`) by its From address, unsigned. The owner chose to upload their own
       mailbox export; the link is explicit. Store which key a link holds so both paths look it up; migration 0024
       if the table needs a column or a wider kind check.
   - Adding a link re-checks the reads waiting in Needs account (and `awaiting_payment`) from that sender: they book
     to the account through the normal path (duplicate check, `linked_twin`, receipts). Report how many were booked.
     Bound the work (in parts of 500, like assign-many).
   - 22.18's rule "assign-many never creates account_senders" is replaced by the checkbox.
   - Sender links still never apply when the read has a number (a number wins), and never to a non-LINKABLE account.
3. **Why two amazonpay.in groups.** Groups are per From address (domain label). Two addresses show as two groups with
   the same label. Show the address's local part in the group label when two groups share a domain label (for example
   "amazonpay.in (no-reply)"), from data already stored at grouping time; if the local part is not stored, store it
   for new reads only and leave old groups as they are. No address goes into logs.

## Tests

- A Swiggy order mail (no number, debit ₹250) with an HDFC UPI debit of ₹250 the same day, timed, within the window:
  auto-merged, description takes "Swiggy", undo restores. With the debit 1 day later: possible match.
- Same order mail with no debit yet: `awaiting_payment`, not in Needs account, not in the badge count. The HDFC debit
  arriving later (worker), or booked from Review, picks it up.
- A COD-style ₹113.57 order mail against ₹114: possible match.
- A read with an unknown card number still goes to Needs account. A no-number refund mail: unchanged.
- The one-off re-check moves an old `no_account_match` no-number debit read to matched / `awaiting_payment`.
- Account senders: add by address (stored hashed, label = domain); live unsigned mail from it is not booked; live DKIM
  mail and imported mail are booked to the account; adding the link books the waiting reads from that sender
  (bounded); remove works; refused for a deposit, cash or splits account; owner-scoped.
- Assign-all with the checkbox creates the link; without it, no link.
- Two groups with one domain label show distinct labels.
- Playwright 390/1280: Waiting-for-payment section, account Mail senders list and add, the checkbox; no overflow;
  `check:tokens` passes.

---

# 22.22 Contract notes keep holdings current; funds-and-securities statements set aside

## Why (owner)

- Zerodha mails a weekly "Weekly Account Statement" (funds and securities). paisa reads its PDF as a holdings
  snapshot, finds 0 holdings and offers "Apply to brokerage account", which would remove every holding. The
  securities part of that statement lists only what the broker itself holds for the client (unpaid or pledged
  shares), never the demat holdings, so even a non-empty one would replace the real holdings with a partial list.
- The owner wants the portfolio to stay current without uploading a file after every trade. Zerodha mails an
  e-contract note (PDF, usually locked with the PAN) for every trading day with trades. Today paisa sets contract
  notes aside (`ai/service.py` `_CONTRACT_NOTE` → `investment_document`) and never reads them.
- Snapshots stay the truth: the Console holdings export (22.8) and the CDSL/NSDL CAS already imported from mail
  (Phase 9.2, `email_cas`). Trades fill the gap between snapshots; the next snapshot corrects drift (bonus, split,
  IPO allotment, off-market transfer) that a contract note never shows.
- Owner decisions (from Phase 9, still in force): no paid data, no tax/lot logic; one brokerage account per broker;
  passwords asked once and optionally remembered (existing `needs_password` + stored PAN flow).

## Design

1. **Funds-and-securities statements are not snapshots.**
   - A statement PDF whose text identifies it as a funds/securities statement (markers such as "Weekly Account
     Statement", "Statement of Funds", "Funds and Securities", "Retention Statement"; check the real wording the
     parser sees and keep the rule linear) is set aside: no `HoldingImport` offered for apply. It is recorded on the
     task as `unlinked_reason = "funds_statement"` with Processing text "Funds and securities statement, not your
     holdings". It never appears in Portfolio's pending imports and never in Review.
   - Any holdings import with 0 rows can no longer be applied: the apply endpoint answers 422 ("This statement has
     no holdings; applying it would empty the account"), and the UI shows no Apply button, only Discard. An email
     statement with 0 rows is discarded on arrival with the same Processing note.
   - Existing pending 0-row imports: discard them once (startup sweep, once per user, bounded), and report the count.
2. **Contract notes become trades.**
   - New table `holding_trades` (migration 0025, down_revision '0024'): id, user_id, account_id, isin, symbol, name,
     trade_date, side ('buy'|'sell'), quantity (Numeric 20,6), price (per unit, Numeric 18,4, net of brokerage as
     the note shows it), contract_note_no, task_id (the mail), status ('applied'|'held'|'undone'|'superseded'),
     reason (short code), created_at. Unique (user_id, account_id, contract_note_no, isin, side) so a note mailed twice
     books once.
   - Parser `investments/contract_note.py`: no LLM, linear, page/row caps like `statement_parser`. Reads the note's
     trade date, contract note number, client code (UCC) and the equity delivery trades (symbol or ISIN, buy/sell,
     quantity, net rate). Same-day buy and sell of one security in the note net out (intraday): only the net delivery
     quantity counts. F&O, currency and commodity segments are ignored. Symbols map to ISINs through the existing NSE
     symbol map (`prices.symbol_maps`); a security that does not map is held with reason `unknown_security`.
   - The PDF is unlocked with the existing candidates (stored PAN first-class, name/DOB guesses). If none works, the
     note waits as `needs_password` exactly as statements do (Portfolio asks once, "remember" optional), then is
     read.
   - Account: the brokerage account whose client ID (22.8) equals the note's client code; else the only brokerage
     account for that broker; else the trades are held with reason `no_account` and Portfolio asks which account.
   - Apply rules, per account:
     - A trade dated on or before the account's latest applied snapshot `as_of` is `superseded` (the snapshot already
       has it). Nothing changes.
     - Buy: quantity rises; `avg_cost` becomes the weighted average of the old cost and the trade price (a new holding
       starts at the trade price). `as_of` of the holding becomes the trade date.
     - Sell: quantity falls, `avg_cost` unchanged; at zero the holding row is removed. Selling more than is held
       (missing snapshot, IPO, transfer in) changes nothing: the trade is `held` with reason `oversold` and Portfolio
       shows it with "Upload a holdings file or CAS to fix this".
     - Applied automatically, no review step (the owner asked for hands-off). Every applied note is listed under
       Portfolio → account → "Trades since the last snapshot" with Undo per note (reverses exactly its trades if the
       resulting quantities are still valid, else explains why it cannot).
   - Snapshot after trades: applying a snapshot (Console, CAS, file) replaces holdings as today, then re-applies the
     account's `applied` trades dated after the snapshot's `as_of`, in trade-date order. Trades on or before it become
     `superseded`. The snapshot preview (`compute_diff`) compares against holdings as they are now (trades included),
     so the owner sees drift such as "INFY 10 → 20" before applying.
   - Contract notes still never create transactions and never appear in Review. Processing shows "Contract note:
     3 trades applied to Zerodha" (or held, with the reason).
   - Old contract notes: their attachments were not kept, so only new mail is read. Say so in the report; no
     backfill.
3. **Portfolio UI.** Per brokerage account: "Trades since the last snapshot" (date, security, buy/sell, quantity,
   price, Undo), held trades with their reason and the action (pick account / upload a snapshot / enter password),
   and a line "Last snapshot: <source> as of <date>".

## Tests

- The weekly funds statement text (owner's sample shape: "Weekly Account Statement for <client> <from> - <to>", no
  holdings) is set aside as `funds_statement`; a funds statement listing 2 pledged shares is also set aside, never a
  snapshot. A real CAS and a Console export still import.
- A 0-row import: apply → 422; UI has no Apply. The one-off sweep discards pending 0-row imports only.
- Contract note parser (synthetic PDFs built in the test with the same layout as a Zerodha note: header with trade
  date, contract note no., UCC; equity trade table; an F&O section): delivery buys/sells read; intraday nets to zero;
  F&O ignored; the caps hold (linear on hostile input).
- Locked note: PAN candidate unlocks; wrong → `needs_password`, unlock later applies.
- Apply: buy on an existing holding (weighted average), buy of a new security, partial sell, full sell removes the
  row, oversell held, trade before the snapshot superseded, the same note twice books once, unknown symbol held,
  account by client code / only account / none held.
- Snapshot after trades re-applies later trades; earlier trades become superseded; preview shows the drift.
- Undo of a note; undo refused when a later sell makes it invalid.
- Owner scoping on every endpoint; no PAN or password in logs.
- Playwright 390/1280: Portfolio trades list, held trade with its action, 0-row import without Apply, no overflow;
  `check:tokens` passes.

---

# 22.23 Order mails are read as spending; "Find its payment" on a dismissed mail

## Why (owner)

A Domino's "Order Successful" mail (Order No., Order Total Rs.291.00, Payment Mode Credit Card, no card number) was
auto-dismissed as "not a transaction", so it never waited for or attached to the card payment. The owner wants an order
or receipt mail to supplement the bank transaction with what the money bought, in either arrival order (22.21 already
does both orders once the mail is filed as an order mail). Decision: fix the prompt and add a button. No rule-based
order detector.

Probe (real Qwen3.5-2B Q4_K_M, the app's own `parse_email`, 5 runs each, deterministic):
- Current prompt on the Domino's mail: `is_transaction=false`, `type=credit`. The `credit` alone would also skip the
  order path (`order_mail.is_order_read` needs a debit).
- Amended prompt: `is_transaction=true`, `type=debit`, amount 291, merchant Domino's, date right, on all 5 runs.
- Amended prompt on 8 synthetic mails: HDFC card debit unchanged; salary NEFT credit improved (was `false` with the
  number missed, now `true` with 5678); Swiggy UPI order now `true`/debit; promo "Rs 200 off" and "Rs 500 cashback"
  stay `false` and now return no amount; cash-on-delivery order, "refund will be credited" and statement-ready stay
  `false`.

## Design

1. **Prompt** (`backend/app/ai/parsing.py`, `LLM_FIELDS_PROMPT`, shared by mail and SMS). Exactly these two changes:
   - `"type" ("debit" or "credit")` becomes `"type" ("debit" when the user paid or spent money, including an order or
     purchase; "credit" only when the user received money)`.
   - In the `is_transaction` text, before "promotions, …", add: `an order confirmation, invoice or receipt that shows
     a total paid is true; `.
   Nothing else in the pipeline changes. A new order mail is then a no-number debit with no model doubt, so the 22.21
   order path files it: matched to its payment, a possible match, or waiting for it (and the later bank mail picks it
   up through the existing reverse link).
2. **"Find its payment" on a dismissed mail** (for mail already dismissed, such as the owner's Domino's one).
   - Backend: `POST /ai/tasks/{task_id}/find-payment`, owner-scoped, in `app/ai/processing.py` beside `send_to_review`.
     Eligible (`can_find_payment`): `task.type == "email"`; outcome `dismissed` (by the model or by the user); not an OTP
     dismissal; `status == "completed"`; no `linked_transaction_id`, no `matched_transaction_id`; no chained work
     (`_has_chained_work`), no `duplicate_of`, no existing order child (`order_mail.CHILD`); stored amount > 0; no stored
     `last_four` (a mail naming a card or account number is a bank mail, not an order: it keeps "Send to Review").
     Otherwise 409 "This item cannot be matched to a payment".
   - Action, under the user's duplicate lock first (`dup.lock_user`), then the task row lock, as every booking actor:
     the stored result loses the dismissal keys (`_DISMISS_KEYS`) and `model_said_not_transaction`; `type` becomes
     `debit` (the user says they paid); `is_transaction` becomes `true`; `unlinked_reason` `no_account_match`; a
     marker `order_by_user: true` is kept. Then the existing stored-field path `service.rematch_task` runs (no model call
     for extraction, no new dismissal). Result: attached to a payment that clearly matches, a possible match in Review,
     or waiting under "Waiting for their payment". The response is the decorated task item, its Processing text saying
     which.
   - If the rematch does not file it as an order (for example no expense default category), nothing changes and the
     call returns 409 with the reason; the dismissal stays.
   - Frontend: in Processing, a dismissed mail that is eligible (the task item carries `can_find_payment`) shows a
     "Find its payment" button next to "Send to Review". After the call, the row shows its new state. Same button style
     and tokens as the neighbouring actions.

## Tests

- Prompt text: a unit test pins both new phrases in `LLM_FIELDS_PROMPT`.
- Order path with the model's new answer (mocked provider returning `is_transaction=true`, `type=debit`, no number) for
  the Domino's text: (a) the card payment already booked → the mail attaches to it; (b) the mail arrives first → waits
  as `awaiting_payment`, then the card debit books and the mail attaches.
- Find its payment: a mail dismissed with the old answer (`is_transaction=false`, `type=credit`, amount 291, no number)
  → attaches to the existing Rs 291 card debit; with no payment → waits, then a later debit picks it up; with a close
  but uncertain payment → possible match. Refused (409) for: an OTP dismissal, a mail with `last_four`, no amount, an SMS,
  one already linked, another user's task. Two calls at once book once.
- Real-model check (scratchpad script, not in CI; worker and real containers untouched, use a separate llama-server on
  another port with the `paisa_llama_cache` volume read-only): the Domino's mail and the 8 probe mails give the results
  listed above; also run the existing real-model alert set (HDFC, ICICI, SBI, Axis, Kotak SMS and mail) and report any
  change from the old prompt.
- Playwright 390/1280: Processing dismissed mail shows "Find its payment", after a click the row shows its new state, no
  overflow; `check:tokens` passes.

---

# 22.24 "Find its payment" in the Inbox

## Why (owner)

The owner finds a mail more easily in the Inbox than in Processing. The 22.23 action should also be offered there.

## Design

- Backend: the Inbox list items and the single message (`app/mail/service.py`, `outcome_of` and its callers, plus the
  router schemas) carry `task_id` (the email task's id, already owner-scoped) and `can_find_payment` (bool) computed with
  `app.ai.processing.can_find_payment` and the same outcome that Processing uses for that task (dismissed by the model
  or by the user). Batched: no query per row (a list page computes outcomes for all its tasks in one go, as Processing
  `decorate` does). Avoid an import cycle (a function-level import, as elsewhere in the codebase).
- The action is the existing `POST /ai/tasks/{task_id}/find-payment`. No new endpoint.
- Frontend:
  - Opened message (`frontend/src/pages/InboxMessage.jsx`): when `can_find_payment`, a "Find its payment" button beside
    the outcome line. After success, refresh the message so the outcome line shows its new state (matched, possible
    match in Review, or waiting for its payment); a 409 shows its detail as an error toast.
  - Inbox list (`frontend/src/pages/Inbox.jsx`): an eligible row shows a small "Find its payment" action. Clicking it
    must not open the message (stop propagation), and the row's summary refreshes after.
  - Same button styles and tokens as elsewhere; `check:tokens` passes.
- The Inbox summary text for a mail filed as an order mail (outcome `receipts` with an `order_state`) should read the
  order state (matched / possible match / waiting for its payment), not "Processed".

## Tests

- Backend: the list and the message carry `can_find_payment` true for a model-dismissed no-number mail with an amount,
  false for one with `last_four`, an OTP, a linked one, another user's (not visible at all); after find-payment the
  summary reads the order state; query count of the list does not grow with the number of rows.
- Playwright 390/1280: Inbox list row action and the message-page button, after the click the state text changes, the
  row click still opens the message, no overflow.

---

# 22.25 An order mail's state follows its payment

## Why (reviewer finding on 22.24)

`order_state` on the mail task is written once by `order_mail.file`. When the payment books later (`reverse_link`
merges the waiting child receipt), or the owner answers a possible match in Review (Same / Not this one), the mail task
is not updated. Processing and the Inbox keep saying "waiting for its payment" or "possibly…" after it matched. 22.24
made this visible in the Inbox.

## Design

- The shown state is derived from the child receipt task (`order_receipt_id`), not from the stored `order_state`:
  - merged into a transaction (the child's matched transaction is set) → `merged`;
  - waiting as a possible match → `possible`;
  - waiting as `awaiting_payment` → `waiting`;
  - dismissed by the owner ("Not this one" or a dismissal) → `dismissed`, text "Not matched to a payment".
  The stored `order_state` stays only as the fallback when the child is gone.
- One batched query for all mail tasks on a page (Processing `decorate`, the Inbox list, the single message), keyed by
  `order_receipt_id`, owner-scoped. No query per row. `order_mail.state_text` gains `dismissed`.
- `can_find_payment` is unchanged (a mail with an order child never offers it).
- No migration and no backfill: the derived state is right for old mails too.

## Tests

- Mail first (waiting), then the card debit books → Processing item and Inbox list/message say matched.
- Possible match answered Same in Review → matched; Not this one → "Not matched to a payment".
- Find its payment → waiting → later debit → matched, in the Inbox.
- Child missing → stored state used.
- Query count of the Inbox list and Processing list does not grow with rows.

---

# 22.26 A receipt's date comes from its text; a misread date still finds its payment

## Why (owner)

- A pharmacy bill of 18 Dec 2026, photographed and uploaded by hand, sat in Review as "8 Feb 2026, 95%, no account" next to
  the bank mail of the same shop and amount. The matcher compares the days first (±2), so they could never meet.
- Two faults in how a date is read, both seen with the real models:
  - The text model is asked for YYYY-MM-DD and usually copies the print ("18-12-26"). `parse_iso_date` threw that away,
    so most Indian bills had no date, hence no printed time, hence never an automatic merge.
  - When the OCR model misses the line with the date, the text model does not answer null: it makes a date up out of the
    batch and expiry columns (a synthetic bill with "02/26" gave exactly 2026-02-08), and the receipt scores 95% because every field is present.

## Design

1. **The text decides the date** (`receipt_processor.verified_date`), as it already does for the printed time.
   - The model's date is read in Indian formats, day first (a bill in dollars: month first).
   - "Printed" forgives what OCR and PDFs do to a date: lost spaces, a glued clock or label, a line break inside, no year
     beside a month name. A due, expiry, delivery, travel or next-visit date never beats the receipt's own.
   - A date the text does not print is dropped. The one date next to a clock time or a Date label takes its place; with
     none, the receipt counts from the day it was added (`date_assumed`) and its confidence falls.
   - Imported mail keeps an unprinted date, marked `date_unverified`: its added day means nothing.
2. **`date_disagrees`** (`transaction_matcher`, shared by both arrival orders). Only when nothing matches by date:
   - the same amount (below ₹1), the same shop by name (a word that names the shop, not "medicals" or "store") or the
     same reference, paid from 7 days before to 2 days after the receipt was added, no cash or other-card conflict.
   - Not a payment from before a likely printed date (within the 7 days before it was added): the same shop is often paid
     the same amount every week.
   - When the payment of the receipt's own day arrives later, it replaces such a match.
   - Always a possible match, never automatic, and left out of "Merge all with one candidate" (server and page).
   - Never for imported mail or order mails.
3. **Review.** A receipt says when its date is doubtful: none was read, it was not in the text, or it is more than 30 days
   before (or any day after) the day it was added. Correcting the date on "Create" now also compares the bank transactions
   of the corrected day (and that date is not doubted again), so the receipt is offered as a match instead of becoming a second expense.
4. **Receipts already waiting.** "Check Review again" checks the date of receipts with no account (also those stored without one) against their stored text
   and compares them again, as possible matches only (newest 200). No migration.

## Tests

`backend/tests/test_phase_22_26.py`: Indian formats, invented dates, the owner's layout in both arrival orders (merged when
the date is read, possible when the header is missed), a misprinted date, other shop / ₹1 off / generic name / old receipt /
imported mail are no match, ties, Merge all skips them, stored receipts repaired, corrected date on Create; mangled dates, due and expiry dates, weekly equal payments, hostile text.
`frontend/scripts/e2e-receipt-date.py`: the Review page at 390 and 1280.

## Photo orientation: as stored first, then upright

**Decision (owner, option C; order changed after measuring).** A phone photo stored sideways (EXIF tag) reaches the OCR
model sideways, because scaling drops the tag. Neither way is always better, so a photo may be read both ways. Option C
was first written as "upright, then as stored". Built that way, the only real photo needed a second read for its date, and
lost its payment method, the amount of one item and a category that the sideways reading gets right. So the order is the
other way round: **as stored, then upright only when no date was found**. Whenever one reading was enough before, the
result stays exactly what it was, and the second read can only add a date.

1. **Which files** (`receipt_processor.read_photo`). The first read gets the stored file itself. The second is possible only
   for a JPEG or PNG receipt, uploaded or attached to a mail, whose EXIF orientation is 2 to 8, and gets a temporary
   upright copy. Never PDFs, scanned PDF pages or statement pages (rendered by paisa, no tag), nor HEIC uploads (turned
   upright when converted, no tag left).
2. **When the second read happens.** In the OCR stage, right after the first, so the OCR model is still loaded and the
   queue, the stages on the Processing page and the number of model swaps do not change. The test uses the text alone:
   `verified_date` without a claim from the text model, and no unlabelled date that the model could still claim and
   `verified_date` would keep. Asking the text model first would cost two more swaps per photo. A due or expiry date does
   not count as a date. A photographed deposit advice has its own date rules and is never read twice.
3. **How two readings are used** (`combine_readings`). Shop, items and total always come from the first reading. The
   second gives one line, `[second reading] Date: 18-12-26 08:56 PM`, and only when
   - it prints exactly one date with a Date label or a clock, and
   - both are about the same bill: the main amount of each (the largest beside a total label, else the largest) is
     printed in the other.

   Otherwise the first text stands unchanged. One exception: a first reading without a single digit has no total to lose
   and is replaced by the second.

   The amounts condition stays although the sideways reading may be the poorer one. When it misread the total, the upright
   total is probably right, but the receipt still carries the wrong one: a sure date next to it would let it be matched, by
   day and amount, to another payment. Without the date it stays what it is today, a receipt for the owner to check.
   Taking the total from the upright reading as well would need a rule for which reading to believe.
4. **Where the date goes.** At the end of the one stored text, so `verified_date`, "Read again" and "Check Review again"
   find it there; no new column. The text model is not shown the line (`split_second_reading`): with it in the prompt, its
   answers for a payment method, a category and an item amount changed on 3 of 7 bills. The date and the clock (needed for
   an automatic merge) are taken from the line by rule, so the 4,000-character limit of the prompt does not matter either.
   Only paisa can write the line: the same marker printed on a photographed bill is changed to `(second reading)`, and
   the text of a PDF is never split.
5. **Failures.** The second read failing leaves the first. The first failing fails the task, as before. Nothing is stored
   between the reads, so a crash or a retry starts the OCR stage again. The temporary copy is deleted after the read; what
   a killed worker left (also page pictures of PDFs and statements) is deleted when the single worker starts.

Tests: `backend/tests/test_phase_22_26_photo.py`.

Checked with the real models, against the code before this change. The owner's bill, three uploads on each side: one read,
the same stored text and the same result in every field. Synthetic photos with tags 1, 3, 6 and 8: the eight whose date
was read before did not change (one of them is read as 2020, see Limits); seven had no date (small print with the date in a header box, six with tag 8 and one with
tag 3), and all seven got the right date and clock from the second read, with every other field except the confidence as before.

Limits: a date the first reading prints only in a loose form (`18 12 2026`, `18 Dec`) does not stop the second read; if
the text model claims that date, it still stands. A date that the first reading prints wrongly ("20" for "26") counts as a date, so there is no second read. A bill
whose date neither way shows, or where the totals differ between the readings, still has no date and is offered as a
possible match (Design 2). A photo that needs both reads takes about twice as long in the OCR stage.

---

# 22.27 Order mails with a false card number; one card per purchase

## Why (owner, 2026-12-19)

Review showed three cards for one Eatclub order (an invoice PDF and two mails, Rs 308 each, same day) and two for one Uber
ride (Rs 181.86). Two mails with nothing to assign sat in "Needs an account".

- Their 95% confidence shows that a `last_four` was read (`llm_confidence`: 0.71 without it). `clean_last_four` accepts any
  four digits the model returns. An order or invoice number therefore counts as a card number, the mail gets
  `no_account_match`, and `order_mail.is_order_read` (which needs no number) never sees it.
- Receipts and order mails are only compared with bank transactions, never with each other. Several about one purchase
  stay separate cards, and when the payment books they are a tie that nobody resolves.

## Design

1. **A number must be printed as a card or account number.** For a model read, when no account of the user has the number
   and the text does not print those digits as a card or account number (masked, or beside words such as card, a/c,
   account, ending), the number is dropped and the mail goes on as a no-number read. A number that matches an account is
   never touched, so bank alerts read as today. A clearly printed number of an unknown card still needs an account.
2. **One purchase, one card.** Waiting receipts and order mails describe the same purchase when they have the same shop
   (the strict `same_shop` rule of 22.26) or share an order, invoice or payment reference; the same currency; totals less
   than Rs 1 apart; and days at most one apart. Two with different order or invoice references are never the same
   purchase. Two of the same kind with no reference to tell them apart are not joined silently.
   - A mail and the attachments it carried are the same purchase when their totals agree.
   - Review shows one card for the group, led by the one with the most detail (items first), listing the other sources.
     Create, Merge and Dismiss act on the group, and the purchase can never be booked twice. "Separate" takes one out.
   - When the payment books, in either arrival order, the group counts as one candidate, not a tie. The leader merges under
     the existing rules, and the others are added as further evidence on the same transaction. Undo restores all of them.
3. **Already waiting items** are put right by "Check Review again", within its existing bounds.

No silent merge becomes possible that the 22.19 and 22.26 rules would refuse for the leader alone.

## Tests

- An order number returned as `last_four` does not stop the order path; a masked unknown card still needs an account; bank
  alerts in every existing format are unchanged.
- The Eatclub case (invoice PDF, its mail, a second mail) and the Uber case (two mails): one card each; the payment before,
  between and after them; one transaction; undo.
- Two real orders of the same amount on one day stay two. Different references are never joined.
- Create on a group books once, also when two requests arrive together. Owner scoping, bounded queries.
- Playwright at 390 and 1280: the grouped card, its sources and Separate.
