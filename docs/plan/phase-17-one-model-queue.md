# Phase 17 — One model at a time, and order-independent linking

## Why

A GTX 1650 (4 GB) crash-looped in production. The `llm` and `ocr` containers each forced every layer onto the GPU (`LLAMA_ARG_N_GPU_LAYERS=999`). When `llm` woke from sleep while `ocr` still held its model, `cudaMalloc` failed and llama-server aborted ("failed to reload model after sleeping").

The owner's request (2026-12-09):
- Process AI work as a queue.
- Keep one model in memory at a time.
- While the text model is loaded, process text work. While the OCR model is loaded, process OCR work.
- Work is asynchronous, so arrival order must not matter. A receipt processed before its bank SMS or mail must still be linked to it later.

## Current state (verified 2026-12-09)

- **Two model servers.** `docker-compose.yml` runs two llama-server containers:
  - `llm`: Qwen3.5-2B Q4_K_M.
  - `ocr`: GLM-OCR Q8_0.
  - Each sleeps after `LLM_IDLE_SECONDS`.
  - `docker-compose.gpu.yml` sets `LLAMA_ARG_N_GPU_LAYERS: "999"` for both. That disables llama.cpp's `--fit`, which would otherwise place only what fits on the GPU.
- **One worker, priority order.** One ai-worker claims tasks by `(priority, created_at, id)`.
- **A receipt task uses both models.** `receipt_processor.process_receipt` calls `ocr.extract_text` and then `llm.generate_json`.
- **Receipt arriving second: linked.** A receipt that arrives after its transaction is matched by `transaction_matcher.find_candidates`/`decide`. It is auto-merged, or flagged as a potential match.
- **Receipt arriving first: not linked.** The receipt creates its own `pending_review` transaction (`ai_source='receipt'`), or ends unlinked (`no_account`, `currency_mismatch`). When the SMS or mail arrives later, `_process_message` creates a second transaction and never looks at the receipt. The result is a duplicate.
- **Router mode is available.** The pinned llama.cpp build (b13043) supports `--models-preset`, `--models-max`, `--fit` and `--sleep-idle-seconds`.

## 17.1 One model server

- **One router service.** Replace the `llm` and `ocr` services with one service `llm` (container `paisa-llm`). It runs llama-server in router mode:
  - A presets INI with two models: `text` (Qwen, `--no-mmproj`, `enable_thinking:false`, ctx 8192) and `ocr` (GLM-OCR with its mmproj, ctx 8192).
  - `--models-max 1`, so the router unloads one model before it loads the other.
  - Keep `LLM_HF_MODEL` / `OCR_HF_MODEL` as the overrides.
  - Ship the INI in the deploy bundle, or generate it in the entrypoint from env. Choose whichever keeps the overrides working.
- **Idle unload.** Keep `LLM_IDLE_SECONDS`, and keep `0` meaning "never". First verify whether router mode honours `--sleep-idle-seconds`. If it does not, the worker unloads the loaded model through the router's unload endpoint after `LLM_IDLE_SECONDS` without work.
- **GPU override.** Drop `LLAMA_ARG_N_GPU_LAYERS` from `docker-compose.gpu.yml`, so `--fit` places what fits on the GPU and the rest on the CPU.
- **Config and setup.**
  - `OCR_VLM_BASE_URL` default becomes `http://llm:8080/v1`. Model names must match the preset names.
  - setup.sh (local choice), `.env.example`, `wake_retry.LOCAL_HOSTS`, the health/benign-container checks in setup.sh, `/ai/status` probes, and docs (`llm-gpu.md`, `docs/selfhost/README.md`, anything naming the `ocr` service) are updated.
  - An existing install that re-runs `./setup.sh` must end up on the new layout. Per the standing rule there are no compatibility shims: setup rewrites the values.
  - Remove the orphaned `paisa-ocr` container. Use `--remove-orphans`, or what setup already does.
- **Verify with the real CPU image.**
  - Router start.
  - Both models answer by name.
  - Only one child is loaded after alternating requests.
  - Idle unload.
  - `/health` for the healthcheck.
  - Use the HF token from the environment only, never written to a file.

## 17.2 Model-aware queue

- **Column.** Add `ai_tasks.model` (`'text' | 'ocr'`, not null). It records which model the task needs next.
  - SMS, email and statement_page tasks are `text`.
  - Receipt tasks start as `ocr`.
- **Split receipts into two stages.**
  - **OCR stage.** Produce the text: the PDF text layer if present (no model call), else OCR.
  - Store the text on the task in a new nullable column. Treat it as private content, like mail: never logged, never in error columns.
  - Set `model='text'` and requeue the task with `status='queued'`, keeping `priority` and `created_at`.
  - **Text stage.** Structure the text, then match and create as today. Clear the stored text when the task completes or fails.
  - Locked PDFs and other early exits behave as today.
- **Claim order.** The worker remembers the model of its last claim, then picks:
  1. A live task (priority 0) for the current model.
  2. Else a live task for the other model.
  3. Else any task for the current model.
  4. Else any task for the other model.
  - Within a model, keep `(priority, created_at, id)`.
  - If the oldest queued task for the other model has waited more than 10 minutes, switch anyway.
  - Live receipts are never starved by an import, and switches are rare.
- **Applies everywhere.** The ordering applies whatever the backends are. It is harmless for remote APIs and Paddle.
- **Status and retry.**
  - The Processing page shows the stage of a queued receipt ("Waiting to read the receipt" / "Reading done, waiting for the text model"), using the existing outcome plumbing.
  - Retry resets a receipt to `model='ocr'` and clears the stored text.
- **Unchanged.** The mail import backpressure (50 tasks) and keep-alive stay as they are.

## 17.3 Link in either order

When an SMS, email or statement row creates a transaction, look for a receipt that arrived first:

- **Candidates.**
  - Receipt-created transactions (`ai_source='receipt'`, `status='pending_review'`, not merged).
  - Receipt tasks that completed unlinked with a known total (`no_account`, `currency_mismatch`). These have no transaction.
  - Use the same scorer as the forward path (`transaction_matcher.score_match`/`decide`: amount, date window, currency, and account when the receipt has one).
- **`auto_merge`.**
  - Merge the receipt into the new bank transaction with the same semantics as `merge_receipt_into`: items become components, and the receipt link and undo work as today.
  - Remove the receipt's own pending transaction in the same DB transaction.
  - The bank transaction is the one kept.
- **`potential` or tie.** Set the receipt task's `matched_transaction_id`, so Review shows the existing "possible match" card for the receipt.
- **Confirmed receipt transactions.** If the user already approved a receipt transaction, never auto-merge it. Flag it as a potential match only.
- **Scope.**
  - The statement import's own duplicate matcher stays as it is. A statement row that is already a duplicate is skipped before this runs.
  - Run the reverse lookup once, in the same DB transaction that creates the bank transaction, so concurrent completions do not double-merge. Lock the candidate receipt row.

## Out of scope

- Multiple workers.
- More than two models.
- Changing the models themselves.

## Tests

- **Mocked tests:**
  - Claim order, including the live-first and 10-minute rules.
  - Receipt two-stage flow, retry, and stored-text clearing.
  - Reverse linking: auto_merge, potential, tie, confirmed receipt, no_account receipt, and no candidate.
  - Compose config for the router service.
- **Real-model E2E (CPU image):**
  - Receipt first, then its SMS: one transaction, with receipt items.
  - SMS first, then receipt: unchanged.
  - The router never holds two models.

## 17.4 Why a message was dismissed, and overriding it (owner request 2026-12-09)

Trigger: an ICICI credit-card spend SMS ("Rs 25,219.00 spent on ICICI Bank Card XX30..") was dismissed automatically. The Processing page said "Dismissed in Review", the same text it uses when the user dismissed something. Three causes:
- No regex covers ICICI card spends, so the SMS went to the model.
- The 2B model said "not a transaction".
- No account had those last four digits, so the fail-safe treated it as "nothing to book" and dismissed it.

The owner had not added that card.

- **Regex.** Add ICICI credit-card patterns: "spent on/using ICICI Bank Card XXnnnn", amount with Rs/INR, merchant after "at"/"on", and the date. Check other major Indian bank card-spend shapes the parser misses (HDFC, SBI Card, Axis, Kotak) only where the existing test corpus shows the gap. Do not guess formats.
- **Fail-safe.**
  - Never dismiss automatically when the text has a currency amount AND a money-moved word (`_AMOUNT` and `_MONEY_MOVED` in ai/service.py) AND the parse found a card or account last four. Architect decision after review: without the last-four condition, bank promos ("Rs 500 cashback credited…") flooded Review. A doubted spend with no card or account digits is still dismissed, but it now shows its reason and can be sent to Review.
  - Such a message goes to Review as unlinked with its real reason (`no_account_match` / `ambiguous_account_match` / `missing_type`).
  - The model's doubt is recorded (`model_said_not_transaction`).
  - OTP and amount-free messages are still dismissed.
- **Who dismissed.** Record who dismissed: `dismissed_by` = `auto` (with `dismiss_reason`: `otp`, `not_transaction`) or `user`. Existing rows without it show as before.
- **Processing details.** Each completed item expands to show what was read:
  - amount, type, last four, merchant, date, source (rule/model), confidence;
  - the outcome reason in plain words ("No account ends in 3005", "The model judged it not a transaction", "Dismissed by you", "OTP message").
  - Mail-origin content stays sealed: show parsed fields only, never the body.
- **Overrides on Processing:**
  - **Send to Review.** For dismissed, or completed with no transaction. It clears `dismissed`, so the item appears in Review as unlinked, where create-from-task lets the user pick the account.
  - **Process again.** For completed items with no transaction. Same endpoint family and rate limit as retry. It re-runs from the stored input. Refuse if the raw input was already erased.
  - **Add account ending NNNN.** Shown when the reason is no account match. It links to account creation with the last four prefilled.
- **Recheck on account change.** When an account is created, or its last four digits change, requeue the user's completed SMS/email tasks from the last 90 days that have no transaction and whose reason is `no_account_match` with that last four, including auto-dismissed ones. The requeue is idempotent, bounded (cap 200), and keeps a priority below live work.
