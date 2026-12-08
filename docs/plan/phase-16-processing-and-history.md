# Phase 16: Processing view and past data import

Owner requests (2026-12-08):
- "I uploaded a receipt and an SMS. Where are they, and what is happening to them? No clue."
- "An ability to upload past data, for example entire statements from banks."

Owner decisions:
- Statements: both CSV/Excel and PDF.
- Old mail: upload a mail export (Google Takeout `.mbox`, saved `.eml` files). No forward-as-attachment unpacking.
- The Processing view is its own page under More, and the Upload page links to it.

Phase 15 (casino) stays deferred.

## 16.1 Processing page

Every SMS, email and receipt the user sent in, with what happened to it.

**Backend**
- `GET /ai/tasks` exists. Add the fields the page needs:
  - `summary`: a short safe preview.
    - SMS: the first 80 characters.
    - Receipt: the original filename.
    - Email typed or pasted on Upload: the subject if one can be parsed, else "Email".
    - Mail from the Inbox: "Email from Inbox". The mail is sealed, so the server shows nothing from it.
  - `outcome`, one of:
    - `transaction`: has `linked_transaction_id` and the transaction is confirmed.
    - `review`: pending review, a potential merge, or unlinked.
    - `merged`: `matched_transaction_id` points to an existing transaction.
    - `needs_password`.
    - `dismissed`.
    - `failed`.
    - `none`: completed with no transaction found, for example a non-financial SMS.
  - The id of the transaction it links to.
  - Reuse the classification in `review/service.py`. Do not duplicate it.
- `POST /ai/tasks/{id}/retry`:
  - Only for `failed` tasks the user owns.
  - It sets the task back to `queued` and clears the error.
  - It is limited to 30 retries per hour per user.
- `GET /ai/status`: counts of queued and processing tasks for this user, the age of the oldest queued task, and whether the local models answer their health check. Keep the check short and cached, and never wake a sleeping model. A sleeping model counts as "idle", not down.

**Frontend: More → Processing**
- Newest first. Filter chips: All, Working, Done, Needs you, Failed.
- Each row shows:
  - an icon for the type;
  - the summary;
  - the time it arrived;
  - its state in words: "Waiting", "Reading…", "Added: ₹250 at Shop", "In Review", "Matched an existing transaction", "Needs a password", "Failed: <reason>" with a Retry button, or "No transaction found".
- Rows with a transaction or a Review item link there.
- While any task is waiting or being read, poll every 5 s, and stop polling when the tab is hidden.
- Banner: if a task has waited more than 10 min and the models are not healthy, show "The local model is not running yet. It may still be downloading. On the server: `docker compose ps`."
- After the Upload page submits, show "Sent. Track it in Processing", and show a small "N processing" chip on Upload that links to the page.

**Also**
- Admin badges stretched to the height of the name block. The CSS fix is already in the working tree: `align-items/align-self: flex-start` and `nowrap`.
- Check the badge and chip classes elsewhere for the same flex-stretch problem.

## 16.2 Bank statement import: CSV and Excel

**Backend: new module `app/statements/`**
- `POST /statements/imports` (multipart) takes a file and an `account_id`, which is required and must be the user's own bank, card or wallet account.
  - Accepts `.csv` and `.xlsx`. A legacy `.xls` gets a 415 with "Save it as .xlsx or CSV."
  - Limits: 10 MiB, 5000 rows.
  - The file's sha256 is stored per user. Uploading the same file again returns the existing import.
- Parsing finds the header row within the first 30 rows, then maps the columns:
  - date: Date, Txn Date, Transaction Date, Value Date (prefer transaction date over value date);
  - description: Narration, Description, Particulars, Remarks;
  - reference: Ref No, Chq/Ref No, UTR;
  - debit (Withdrawal, Debit, Dr) and credit (Deposit, Credit, Cr), or one amount column with a Dr/Cr column or sign;
  - balance.
  - Dates are day-first: `dd/mm/yyyy`, `dd-mm-yy`, `dd MMM yyyy`, `dd-MMM-yy`, and ISO.
  - Amounts may use Indian grouping (`1,23,456.78`).
  - Rows with no date, opening and closing balance lines, and totals rows are skipped. Each skipped row is listed with its reason.
- `GET /statements/imports/{id}` returns:
  - the detected mapping, editable;
  - a preview of the first 50 rows, each marked new or duplicate;
  - counts of new, duplicate and skipped rows.
- `PUT /statements/imports/{id}/mapping` re-parses with the user's mapping.
- `POST /statements/imports/{id}/apply` creates one transaction per new row:
  - `status=pending_review` and `ai_source="statement"` (add the enum value in a migration);
  - type from debit or credit;
  - merchant from the description through `merchant_rules`;
  - category from the rules-based categorizer only, with no LLM call per row; uncategorised is fine.
  - It is idempotent.
- `POST /statements/imports/{id}/discard`.
- `GET /statements/imports` lists the user's imports.
- **Duplicates:** a row is a duplicate when an existing non-discarded transaction on the same account has the same amount and direction within ±1 day, and either the same reference or a similar description.
  - This is what makes it safe to import a statement for a period the SMS and email already covered.
  - Use the existing matcher where it fits.
  - Duplicates are not created. The preview shows each one with a link to the existing transaction.
- Imported rows never trigger budget alerts or notifications.

**Review**
- Imported rows appear in Review grouped by import: "HDFC statement, 312 rows".
- The group has **Approve all** (one request, server-side), and each row can still be opened and edited.

**Frontend**
- Upload page: a new "Bank statement" option.
- Flow: pick the account, choose the file, then the preview screen. The preview shows the mapping as dropdowns, the preview table, and the counts, with Import and Cancel.
- After Import, show "312 added to Review" and link there.

## 16.3 PDF bank statements

- Accept `.pdf` in the same import endpoint.
- **Locked PDFs** use the existing flow:
  - try the saved document passwords first;
  - otherwise the import waits in Review → Needs a password (new kind `statement_import` in `/documents/locked`), with the same failure limit and remember option.
- **Text PDFs:** extract tables with pdfplumber, then run the same header detection and mapping as 16.2.
  - The header row repeats on every page; join the pages.
  - Rows that wrap across lines are merged into the row above.
- **Pages with no usable table:** read the page text with the local model (≤3B, as now), one page per task, into the same row shape.
  - Mark these rows low-confidence and say in the preview that they were read by the model.
  - Cap: 50 pages per statement.
- **Scanned PDFs:** OCR, then the model, with the same low-confidence marking.
- The preview, duplicate checks, apply and Review grouping are identical to 16.2.

## 16.4 Old mail from an export

- **Inbox → Import old mail.** The page explains each source:
  - Gmail: Google Takeout, Mail, then choose only one label (for example create a "Bank alerts" label first) to get an `.mbox` file.
  - Outlook (desktop or web): select the mails, then Save as or drag them out, to get `.eml` files.
- `POST /mail/imports` (multipart, one `.mbox` or several `.eml`).
  - Upload cap 500 MiB, streamed to a temporary file under `DATA_DIR`. The file is deleted when the import finishes or fails.
  - It needs the mail receiver to be on (`MAIL_DOMAIN`) and the user to have a mail key.
- A background job reads each message and stores it through the same path as forwarded mail (`ingest_raw`):
  - sealed to the user's key;
  - `source="import"`, a new enum value with a migration;
  - `transport_tls` stays NULL;
  - the received time is the message's own Date header, falling back to now;
  - Message-ID duplicates are skipped, as now.
- Parsing and Review work as for forwarded mail, with the transaction dated from the mail.
- Progress comes from `GET /mail/imports/{id}`: total, stored, duplicate, skipped (too large or unreadable).
- The Processing page (16.1) shows the queued work.
- Nothing from the mail is logged.

## Order

16.1, then 16.2, 16.3 and 16.4, one sub-phase at a time, each with the implementer/reviewer loop. Release after 16.1, and again after 16.4.
