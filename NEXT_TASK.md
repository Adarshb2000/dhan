# NEXT_TASK.md — Phase 6: Receipts, OCR Plumbing, PDF Passwords, Transaction Matching

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first.

## FIX ROUND (2026-12-07)

The reviewer **approved** Phase 6 (335 tests, clean build). Fix these, test each backend item, re-stage, and do not commit.

1. **Camera stream leak** (`CameraCapture.jsx`). A `getUserMedia` call that resolves after unmount, or a double click while the permission prompt is pending, leaves a live stream. Add a `mountedRef` and a `startingRef` guard, and disable the button while starting. After the await, if the component is unmounted or a stream already exists, stop the new stream's tracks and return.
2. **Malformed AI output must never fail the task** (R5/R8).
   - LLM dates outside 2000-01-01..today+1y are treated as missing, so the `date_assumed` path applies. Example: `"0001-01-02"` currently fails with an OverflowError in the matcher.
   - Strip `\x00` in `app/ai/parsing.py::clean_text`, and from OCR text before storing it in `receipts.ocr_text`. Postgres rejects NUL in text and jsonb.
   - Tests for both.
3. **`merge_receipt_into` re-validates item categories.** Map any category id that is missing, not owned, or not a leaf to the fallback category, so a manual merge after a category deletion is not a 500. Test.
4. **Auto-merge race.** Catch `MergeConflict` in the auto-merge path and fall back to the potential-match outcome (`completed`, `merge.merged=false`), not `failed`. Test by pre-merging the target.
5. **Camera fallback after an await.** Do not call `fallbackRef.current.click()` after an await, because user activation may have expired. Show a visible "Use camera app" button instead.
6. **`UploadStatus` polling.** Stop on 404, or after 5 consecutive errors, and show the error state.

## Setup

Phases 1–5 are committed on `main`. Work in `.worktrees/phase-6` on branch `phase-6` from `main` (`git worktree add .worktrees/phase-6 -b phase-6 main` if missing). Backend tests: `cd backend && .venv/bin/pytest -q` against the standalone Postgres on `localhost:5432`. Do not start/stop/remove Docker containers. Frontend: `cd frontend && npm ci && npm run build`.

## Current Goal

Receipt upload → worker OCR → LLM structure + categorization → match against existing transactions → auto-merge or queue for review. **OCR and LLM output quality are out of scope** (owner tunes later). Everything around them — upload validation, file handling, PDF unlocking, the OCR/LLM provider seams, matching math, merge bookkeeping that Phase 7 can undo — must be production-correct, assuming OCR returns text and the LLM returns the asked-for JSON.

## Required Reading

1. `PROJECT_STATE.md` (whole file, including the Phase 5 contracts in §6a).
2. `docs/plan/phase-6-ai-receipts.md`.
3. `docs/plan/01-database-schema.md` § `receipts`, § `ai_tasks`, § `transaction_components`, § `splits`.
4. Existing `backend/app/ai/` (Phase 5: queue, service, parsers, llm/), `transactions/service.py`.

## Rulings

- **R1 — OCR seam.** `app/ai/ocr/` mirrors the LLM layer: `base.py` `OCRProvider` Protocol (`async extract_text(image_path) -> str`), `paddle_provider.py` (real PaddleOCR, imported lazily inside the class, blocking work in `asyncio.to_thread`), `mock_provider.py` (deterministic, test-injectable), factory `get_ocr_provider(settings)` on new setting `OCR_BACKEND` (`paddle` default | `mock`). Worker builds it once and injects it. `paddleocr`, `pdf2image` and HEIC support (`pillow-heif`) go in `requirements-ai.txt`; `poppler-utils` in the Dockerfile.
- **R2 — Upload** (`POST /ai/receipt`, multipart, JWT). Detect type by **magic bytes**, not filename/MIME: PDF, JPEG, PNG, HEIC. Anything else → 415. Size cap `settings.max_attachment_bytes` → 413. Save to `{data_dir}/receipts/{user_id}/{uuid}.{ext}` (server-chosen name; original name only stored in `receipts.original_filename`). Create `ai_tasks(type='receipt')` + `receipts` row in one DB transaction; if the DB write fails, delete the file. Return 202. **HEIC → JPEG conversion happens in the worker**, not the upload request (keeps AI deps out of the request path); the converted file replaces `file_path`.
- **R3 — Email attachments chain.** Phase 5 saved email attachments under `receipts/{task_id}/` and recorded their metadata (`filename`, `path`, `size`, `content_type`) in the email task's `raw_input` JSON, echoed into `parsed_result`, and flagged `has_receipt_attachment`. When an email task completes, each PDF/image attachment is enqueued as its own `receipt` task (+ `receipts` row) for the same user, moving/copying the file into the R2 layout. The email's own transaction (if any) is created first, so the receipt can match it.
- **R4 — PDF pipeline** (`receipt_processor.py`): `pdfplumber` text extraction; if encrypted, try candidates in order: `""`, DOB as `DDMMYYYY`, `DD-MM-YYYY`, `YYYYMMDD`, `DDMM`, lowercase first name, lowercase full name without spaces, first-name+`DDMM`, first-name+`YYYY`, first-four-letters-of-name (upper)+`DDMM` (the common Indian bank-statement pattern). Generate candidates only from fields that exist. Record `is_password_protected`, and `password_used` = the **pattern name** (e.g. `"dob_ddmmyyyy"`), not the literal password — stricter than the schema note, deliberate. All candidates fail → task `completed` with `unlinked_reason="pdf_locked"`, no transaction. No text after unlock → rasterise (`pdf2image`) → OCR provider. `pdfplumber` and `pypdf` (to build encrypted fixtures in tests) are added to `requirements.txt` / `requirements-dev.txt` respectively — these are deterministic, not AI, and must be tested for real.
- **R5 — LLM passes.** Pass 1 structure (`{store_name, date, total_amount, currency, items[{name, quantity, unit_price, total}], tax, discount}`), Pass 2 categorization (`categorizer.py`: user's **leaf** category paths as context; any returned path that is not one of the user's leaves → `expenses/miscellaneous/other`). Validate everything: amounts → `Decimal` or missing; never crash the task on malformed output.
- **R6 — Matching** (`transaction_matcher.py`, pure scoring function + one query): candidates = same user, `type='expense'`, status `confirmed` or `pending_review`, **not** already merged with a receipt (see R7), amount within ±5% of receipt total, date within ±3 days, same account if one is determinable. Score per the plan table (exact+same day 0.99, exact+±1 day 0.95, otherwise within window 0.85); "exact" = equal after 2dp quantisation. Best score wins; ties → no auto-merge (send to review). One SQL query, scoring in Python.
- **R7 — Merge bookkeeping (no schema change).** Merge must be reversible by Phase 7's unmerge, and there is no column for it. Therefore:
  - The receipt's `ai_tasks` row is the merge record: `matched_transaction_id` = target, and `parsed_result.merge = {"merged": true, "auto": bool, "merged_at": iso, "previous_components": [{category_id, amount, description}], "previous_status": "...", "added_component_ids": [...]}`.
  - Merge **replaces** the target's components with the receipt's categorized items. The target's `total_amount` (the bank amount) is authoritative and never changes: if items sum below it, add a balancing component (`description="Tax/fees/rounding"`, `expenses/miscellaneous/other`); if above, scale items down proportionally in `Decimal`, last item absorbing the rounding remainder, so components always sum exactly to `total_amount`.
  - **A target with any splits is never merged** (splits FK its components). It goes to review as a potential match instead; Phase 7's manual merge returns 409 for it.
  - Auto-merge (score ≥ 0.97) sets target status `confirmed`. Score 0.90–0.97: no merge; task completes with `matched_transaction_id` set and `parsed_result.merge.merged = false` (potential match for review), and **no** new transaction. Score < 0.90 or no candidate: create a new `pending_review` expense via `create_transaction` (R2 of Phase 5) with the categorized items as components; its account is the account matched by last four digits when the receipt text shows a card number (reuse Phase 5's matcher). Do **not** guess an account otherwise: complete with `unlinked_reason="no_account"` and no transaction. Phase 7's review queue lets the user pick the account.
  - Write a pure helper `merge_receipt_into(session, task, target)` and `unmerge_receipt(session, task)` (the latter used by Phase 7 but implemented and tested now, since it is the proof R7 is reversible).
- **R7b — Same queue rules as Phase 5.** Receipt processing uses the existing claim/complete/fail protocol and `commit=False` path so a task and its transaction or merge commit atomically.
- **R8 — Statuses.** Receipt task `failed` only on exceptions (bad file, OCR crash, DB error). Every business outcome is `completed` with either `linked_transaction_id`, `matched_transaction_id`, or an `unlinked_reason`.

## Action Items

### Backend
1. `POST /ai/receipt` (R2), `GET /ai/receipts/{task_id}/file` (stream the stored file to its owner only; 404 otherwise; used by Phase 7's viewer).
2. `app/ai/ocr/` (R1). 3. `receipt_processor.py` (R4). 4. `categorizer.py` (R5). 5. `transaction_matcher.py` (R6, R7). 6. Wire `receipt` into `service.process_task` (replace the Phase 5 `NotImplementedError`), plus the email→receipt chain (R3).
7. Config/env/compose: `OCR_BACKEND`, Dockerfile system deps.

### Frontend
8. `pages/Upload.jsx` (route `/upload`, repo naming convention) with `components/upload/{CameraCapture,FileUpload,UploadStatus}.jsx` + one `Upload.css`: camera via `getUserMedia` (with a graceful fallback to `<input type="file" accept="image/*" capture="environment">` when unavailable/denied), library picker, drag-and-drop file picker (PDF/images), upload progress via axios `onUploadProgress`, then a status card polling `GET /ai/tasks/{id}` every 2s until `completed`/`failed` (stop polling on unmount), showing outcome: merged into X / potential match / new pending transaction / unlinked reason / error.
9. Entry points: a floating action button in `AppShell` (hidden on `/upload`), and a link in `More.jsx`. BottomNav stays at five tabs.
10. API client `frontend/src/api/ai.js` on the existing axios instance. No new npm deps.

### Tests (mock OCR + mock LLM; no network, no model)
11. Upload: magic-byte detection (a `.jpg`-named PDF is a PDF; a renamed text file → 415), size cap, storage path layout, receipts+task rows, file removed when the DB insert fails, auth/404 scoping on the file endpoint.
12. PDF: plain text PDF extracts; encrypted fixtures (built with `pypdf` in the test) unlock with each candidate pattern and record the pattern name; unknown password → `pdf_locked`; text-less PDF falls through to the OCR provider (mock asserts it was called).
13. Matching: each score band; ±5% / ±3 day boundaries inclusive; ties → no auto-merge; already-merged transactions and other users' transactions never candidates; split-bearing target never merged.
14. Merge/unmerge: components replaced and sum exactly to `total_amount` in both under- and over-sum cases; category aggregation reflects the new components; `unmerge_receipt` restores the exact previous components and status, and aggregation returns to its prior values; balance unchanged throughout (total_amount untouched).
15. Email with a PDF attachment → email transaction + chained receipt task that matches it.
16. Every existing test still passes.

## Constraints

- No schema change/migration. No Redis/Celery. Invariants 1–4 hold.
- OCR/LLM only through injected providers; heavy libs imported lazily, never needed by tests or the dev venv.
- No float money. Async DB; blocking I/O in `asyncio.to_thread`.
- User scoping everywhere; foreign resources 404; files served only to their owner.
- No Phase 7 work beyond `unmerge_receipt` itself: no review endpoints, no review UI.
- Do not touch `PROJECT_SUMMARY.md`, `docs/plan/**`, `PROJECT_STATE.md`, `NEXT_TASK.md`, `.claude/`, `.opencode/`.

## Verification Before You Stage

1. `pytest` green; `npm run build` clean.
2. `python -c "import app.ai.worker_main"` in the dev venv without paddle/llama installed.
3. Self-review the diff against Rulings/Constraints.

## When Done

`git add -A` in `.worktrees/phase-6`. **Do not commit.**
