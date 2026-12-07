# NEXT_TASK.md — Phase 5: AI Ingestion (SMS & Email) + Worker Loop

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first.

## FIX ROUND 2 (2026-12-07)

Fix-round items 1–10 are verified. One blocker remains, plus three nits.

1. **Blocker: the idle sweep steals in-flight tasks from other workers, which double-books.** With the default `AI_WORKER_SINGLE_INSTANCE=true`, every idle iteration requeues **all** `processing` tasks. In the reproduced case, worker A requeued and re-processed B's in-flight SMS, and that one SMS produced 2 transactions.
   **Ruling:**
   - Idle iterations use **per-id** recovery only (`single_instance=False` behaviour).
   - The requeue-everything sweep runs **once at startup** only.
   - `complete()`/`fail()` take `worker_id` and update `WHERE id=:id AND status='processing' AND claimed_by=:worker_id`. If 0 rows are updated, they raise and the session rolls back, so a stolen task can never commit a second transaction.
   - Tests:
     - Two worker ids, default true, task claimed by B: A's idle iteration does not requeue it.
     - B's task requeued and claimed by A: B's `complete()` raises and leaves no transaction behind. A completes normally, so the SMS has exactly 1 transaction.
2. **Nit:** replace the `BaseHTTPMiddleware` in `ai/limits.py` with a **pure ASGI** middleware. For `POST /ai/email` it rejects on an oversized `Content-Length` up front. It also wraps `receive`, counts body bytes, and returns 413 once over the limit, which covers chunked requests.
3. **Nit:** limit = `max_attachment_bytes * 1.5 + 4 MiB`. That leaves room for a max wrapped attachment plus a large JSON-escaped body.
4. **Nit:** re-apply the dot-only → `attachment` rule **after** truncation (`"."*160 + "x"*30` must not become 150 dots).

## FIX ROUND — Review Feedback (2026-12-07)

The reviewer **approved** (227 tests, no blockers) but listed small issues. Fix all of them, add a test for each backend item, re-stage, and do not commit.

1. **Long attachment filename leads to a 500 and an orphan directory** (`ai/service.py`). Truncate `safe_name` to 150 chars, keeping the extension. Move `to_thread(_write_files)` inside the same try/except that `rmtree`s the task directory. Map `OSError` to a clean error: 413 for ENOSPC is not right, so use 507 for ENOSPC and 422 for ENAMETOOLONG or any other per-file error. Test: a 300-char name gets saved truncated, and nothing is left behind when a write fails.
2. **No request-body cap** (`ai/schemas.py`). Add `max_length = 4*ceil(max_attachment_bytes/3)+4` on `content_base64`. Also add a `Content-Length` pre-check dependency on `POST /ai/email` that returns 413 above `max_attachment_bytes*1.4 + 64 KiB` before the body is parsed.
3. **Processing session idle-in-transaction during the LLM call** (`ai/queue.py`). `claim_next` must leave no open transaction. Drop the post-commit `refresh` (`expire_on_commit=False` already keeps attributes), or end the transaction after it. Test: `pg_stat_activity` (or `session.in_transaction()`) shows no open transaction after `claim_next` returns.
4. **A failure-path DB error leaves the task stuck in `processing`** (`worker_main.py`). Wrap the rollback in try/except. Run `recover_own_tasks` at the start of every idle iteration.
   **Architect addition (stale claims across container restarts):** new setting `AI_WORKER_SINGLE_INSTANCE` (default `true`, the compose topology runs one worker). When true, startup recovery requeues **all** `processing` tasks, not only this worker id's. When false, it keeps the per-id behaviour. Document it in `.env.example`. Test both modes.
5. **`greenlet` missing for macOS arm64 dev venvs.** Change the pin in `requirements.txt` to `sqlalchemy[asyncio]==2.0.36`.
6. **MIME line-wrapped base64 is rejected.** Strip `\r`/`\n` (only those) before `b64decode(validate=True)`. Test with `base64.encodebytes` output.
7. `tests/test_llm_factory.py` subprocess: use `cwd=Path(__file__).resolve().parents[1]`.
8. `openai_compat_provider`: wrap a non-dict JSON body in `LLMError`. `is_healthy` returns False on 401/403.
9. `llamacpp_provider`: download to `MODEL_PATH`'s directory **and** filename. Use `hf_hub_download(..., local_dir=parent)` and then move/rename if the names differ, or fail clearly at startup if `MODEL_PATH`'s filename differs from the repo file.
10. Make the tests runnable without a `.env`: have `conftest.py` `os.environ.setdefault("JWT_SECRET", "test-secret")` **before** importing the app. That is the only conftest change allowed.

## Setup

Phases 1–4 are committed on `main`. Work in the worktree `.worktrees/phase-5` on branch `phase-5`, created from `main` (the architect creates it; if it is missing: `git worktree add .worktrees/phase-5 -b phase-5 main`).

Backend tests: `cd backend && .venv/bin/pytest -q` against the standalone Postgres on `localhost:5432` (`paisa_test`). Do not start, stop or remove Docker containers.

## Current Goal

Build the whole ingestion pipeline around the LLM: enqueue endpoints, the `ai_tasks` worker loop, the regex SMS parser, the LLM fallback/email parser wiring, and the auto-transaction creator. **LLM output quality is explicitly out of scope** — the project owner will tune prompts and the model later. Everything around the model (queue semantics, validation, failure handling, transaction creation, provider abstraction) must be production-correct, assuming the model returns what it is asked for.

## Required Reading (in this order)

1. `PROJECT_STATE.md` (whole file — invariants, §6a contracts).
2. `docs/plan/phase-5-ai-sms-email.md` — the phase scope.
3. `docs/plan/00-architecture.md` § LLM Abstraction Layer, § Project Structure (the `app/ai/` tree).
4. `docs/plan/01-database-schema.md` § `ai_tasks`, § `transactions`.
5. Existing code: `backend/app/ai/worker_main.py` (Phase 1 stub), `backend/app/models.py` (`AITask`, `Transaction.ai_source/ai_confidence/ai_task_id`), `backend/app/transactions/service.py` (`create_transaction`), `backend/app/config.py`.

## Rulings (read before writing code — these resolve gaps in the plan)

- **R1 — Ingestion auth.** `POST /ai/sms`, `POST /ai/email` and `GET /ai/tasks` use the normal JWT bearer (`get_current_user`). The task's `user_id` is the caller. No API keys, no unauthenticated webhooks.
- **R2 — AI-created transactions go through `transactions.service.create_transaction`.** It gains keyword-only parameters `status="confirmed"`, `ai_source="manual"`, `ai_confidence=None`, `ai_task_id=None`. These are **not** added to `TransactionCreate` — the public API cannot set them. All leg, currency (R3/R4 from Phase 4), category and exchange-rate validation therefore applies to AI transactions exactly as to manual ones. No second insert path.
- **R3 — Confidence → status.** `>= 0.97` → `confirmed`; otherwise → `pending_review`. "Low confidence" (`< 0.90`) is **derived** from `transactions.ai_confidence` / `ai_tasks.confidence`; no flag column. No schema change, no migration in this phase.
- **R4 — Unresolvable outcomes complete the task without a transaction.** If no account's `last_four_digits` matches (or more than one does), or the parsed currency differs from the matched account's currency, or the parse lacks an amount: the task ends `completed` with `linked_transaction_id = NULL` and `parsed_result` carrying a machine-readable `"unlinked_reason"` (`"no_account_match"`, `"ambiguous_account_match"`, `"currency_mismatch"`, `"missing_amount"`). Phase 7's review queue will surface these. `failed` is reserved for exceptions (parser crash, LLM error, DB error).
- **R5 — Transaction shape.** Debit → `expense`, `source_account_id` = matched account, one component for the full amount on leaf `miscellaneous/other` (look it up by `path` for that user). Credit → `income`, `destination_account_id` = matched account, no components (follow whatever Phase 2 requires for income — read `_validate_legs`). `currency` = parsed currency or, if absent, the account's currency. `date` = parsed date or the SMS `received_at` date. `description` = merchant, else a short fallback (`"SMS: <sender>"`). `ai_task_id` set; task's `linked_transaction_id` set.
- **R6 — Worker claim protocol** (`app/ai/queue.py`):
  - `claim_next(session, worker_id) -> AITask | None`: `SELECT ... WHERE status='queued' ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1`, set `status='processing'`, `claimed_by=worker_id`, **commit** before any processing (a short claim transaction; processing must not hold the row lock across the LLM call).
  - `complete(session, task_id, parsed_result, confidence, linked_transaction_id)` and `fail(session, task_id, error_message)` each set `processed_at`.
  - Processing failure: roll back the processing session, then mark `failed` in a **fresh** session so a half-written transaction never commits.
  - On worker startup, tasks left `processing` with `claimed_by` equal to this worker's id are reset to `queued` (crash recovery). Worker id = `f"{hostname}-{pid}"`, stable for the process lifetime. Do not touch other workers' tasks.
  - Max one concurrent LLM call per process (`asyncio.Semaphore(1)` around provider calls).
- **R7 — LLM provider layer** (`app/ai/llm/`), per `00-architecture.md`:
  - `base.py` `LLMProvider` Protocol: `generate`, `generate_json`, `is_healthy`, `get_model_info`, all as specified there (async except `get_model_info`).
  - `llamacpp_provider.py`: full implementation as the plan describes (download via `huggingface_hub.hf_hub_download` if the GGUF is absent, `Llama(model_path, n_gpu_layers=settings.n_gpu_layers, n_ctx=4096)`, JSON-only system message, one retry on invalid JSON). Blocking inference runs in `asyncio.to_thread`. **`llama_cpp` and `huggingface_hub` are imported lazily inside the class**, so the backend container, the test suite and the dev venv never need them installed.
  - `openai_compat_provider.py`: `httpx.AsyncClient` against `settings.openai_compat_base_url` / `openai_compat_api_key` / `openai_compat_model` (new settings, placeholders in `.env.example`), `/chat/completions`, JSON mode, same one-retry rule.
  - `mock_provider.py`: deterministic; returns a canned dict keyed off the prompt content; never does inference or I/O. Tests can inject custom responses.
  - `__init__.py`: `get_llm_provider(settings) -> LLMProvider` reading `LLM_BACKEND` (`llamacpp` | `openai_compat` | `mock`); unknown value raises at startup.
  - The worker builds the provider **once** at startup and passes it down (DI). Parsers take `llm: LLMProvider` as a parameter; nothing under `app/ai/` except the factory imports a concrete provider.
- **R8 — Dependencies.** Add `llama-cpp-python` and `huggingface_hub` (pinned) in a new `backend/requirements-ai.txt`. The `Dockerfile` installs it after `requirements.txt` (add `g++`/`cmake` build deps as needed). `requirements.txt` and the dev venv stay unchanged, apart from anything genuinely needed by non-AI code (there should be nothing). `PROJECT_STATE.md` §6a currently says `fetch_latest_rates` is the only outbound HTTP call; the architect amends it to also allow LLM provider classes — you do not edit `PROJECT_STATE.md`.
- **R9 — Email attachments.** Decode base64 and save under `{settings.data_dir}/receipts/{task_id}/{safe_name}`, where `safe_name` is the basename with anything outside `[A-Za-z0-9._-]` replaced and an empty/dot-only result replaced by `attachment`. **No path traversal** (`../`, absolute paths, NUL) can escape that directory — test it. Reject a request whose decoded attachments exceed `settings.max_attachment_bytes` (default 10 MiB total) with 413, and invalid base64 with 422. Write files with blocking I/O inside `asyncio.to_thread`. The saved paths go into the task's `parsed_result.attachments` at enqueue time (or into `raw_input` JSON — pick one and document it). Creating `receipts` rows and OCR are **Phase 6**; Phase 5 only records `has_receipt_attachment` (true when any attachment is a PDF or image by extension/MIME sniff).
- **R10 — `raw_input`** is the JSON-serialized request body (minus attachment content) so the worker can reprocess it.

## Action Items

### A. Enqueue side — `app/ai/{router,schemas,service}.py`
1. `POST /ai/sms` `{sender, body, received_at}` → insert `ai_tasks(type='sms', status='queued')`, return `202` with the task. No parsing in the request.
2. `POST /ai/email` `{from, subject, body, attachments:[{filename, content_base64}]}` (alias `from` in Pydantic) → save attachments (R9), enqueue `type='email'`, `202`.
3. `GET /ai/tasks?status=&type=&limit=&offset=` → user-scoped list, newest first, plus `GET /ai/tasks/{id}` (404 for another user's task).
4. Mount the router in `main.py`.

### B. Worker side
5. `app/ai/llm/` per R7.
6. `app/ai/queue.py` per R6.
7. `app/ai/sms_parser.py` — `parse_sms(sender, body, received_at, llm) -> ParsedTxn` (a small dataclass/Pydantic model: amount `Decimal`, type `debit|credit`, last_four, merchant, date, currency, balance_after, confidence, source `regex|llm`). Regex layer for HDFC, SBI, ICICI, Axis, Kotak (debit and credit each, at least), `Decimal` amounts with Indian grouping (`1,23,456.78`), `Rs`/`Rs.`/`INR`/`₹` prefixes, confidence 0.99. LLM fallback otherwise; confidence = fraction of required fields (`amount`, `type`, `last_four`, `date`) present, scaled so a complete LLM parse lands at 0.95 (i.e. `pending_review`, never auto-confirmed). LLM output is validated (bad amount/date → treated as missing, never an exception that crashes the task).
8. `app/ai/email_parser.py` — `parse_email(subject, body, attachments, llm) -> ParsedTxn`; strip HTML to text with the stdlib (`html.parser`), no new dep; same confidence rule as the LLM fallback; sets `has_receipt_attachment`.
9. `app/ai/service.py` — `process_task(session, task, llm) -> (parsed_result, confidence, linked_transaction_id)`: dispatch on `type` (`receipt` → raise `NotImplementedError("Phase 6")` so it is marked failed with a clear message), account matching by `last_four_digits` scoped to `task.user_id` among non-`splits` accounts, then R4/R5.
10. `app/ai/worker_main.py` — replace the stub: build provider once, crash-recover (R6), loop `claim_next` → `process_task` → `complete`/`fail`, sleep `POLL_INTERVAL` only when the queue is empty, graceful SIGTERM/SIGINT shutdown (finish the current task, then exit). Keep it importable without side effects (main guarded).

### C. Config
11. `config.py` + `.env.example`: `n_gpu_layers`, `openai_compat_base_url`, `openai_compat_api_key`, `openai_compat_model`, `max_attachment_bytes`. `docker-compose.yml`: pass the new vars to `ai-worker`.

### D. Tests — `backend/tests/` (all with `LLM_BACKEND=mock` / injected mock; zero network, zero model)
12. `test_ai_enqueue.py`: SMS/email enqueue returns 202 + queued row, no parsing happened; auth required (401); `GET /ai/tasks` scoping (other user → 404 / absent); attachment save path, traversal attempts (`../../etc/passwd`, `/abs`, `..`, empty) stay inside `receipts/{task_id}/`; oversize → 413; bad base64 → 422. Use `tmp_path` for `data_dir`.
13. `test_sms_parser.py`: one realistic debit + credit sample per bank → regex hit, 0.99, exact `Decimal` amount, last four, type; Indian grouping; unknown format → LLM fallback via mock (confidence ≤ 0.95); garbage LLM output → missing fields, no exception.
14. `test_ai_worker.py`: `claim_next` sets processing + claimed_by and commits; two concurrent sessions claim two different tasks (SKIP LOCKED) and never the same one; end-to-end `process_task` for a regex SMS on a matching account → **confirmed** expense on `miscellaneous/other`, account balance drops; LLM-fallback SMS → `pending_review`, balance **unchanged** (pending is not confirmed); credit → income; no match / ambiguous / currency mismatch / missing amount → completed, no transaction, correct `unlinked_reason`; exception mid-processing → `failed` with message and **no** transaction row left behind; crash recovery requeues only this worker's `processing` tasks; `receipt` task → failed "Phase 6"; another user's account with the same last four is never matched.
15. `test_llm_factory.py`: factory returns each provider class for its env value (constructing `LlamaCppProvider` must not be required — assert class selection without loading a model, e.g. factory returns the class or constructs lazily); unknown backend raises; importing `app.ai.llm` does not import `llama_cpp`.
16. Every existing test still passes unchanged.

## Constraints (violating any = rejection)

- No schema change, no migration, no new column.
- No Redis/Celery/threads-as-queue: the `ai_tasks` table is the queue.
- Invariant 3: no `Llama(...)` or model HTTP outside a provider class; parsers receive the provider by injection.
- No float money: amounts are `Decimal` from regex capture through to the transaction.
- All DB access async; blocking work (inference, file writes) in `asyncio.to_thread`.
- Every query scoped by user; foreign resources are 404.
- Module shape: router/schemas/service; routers hold no logic; services import no FastAPI types.
- No Phase 6+ work: no `receipts` rows, no OCR, no matching engine, no review endpoints, no frontend changes.
- Do not touch `PROJECT_SUMMARY.md`, `docs/plan/**`, `PROJECT_STATE.md`, `NEXT_TASK.md`, `.claude/`, `.opencode/`.

## Verification Before You Stage

1. Full `pytest` green.
2. `python -c "import app.ai.worker_main"` works in the dev venv (no `llama_cpp` installed).
3. With `LLM_BACKEND=mock`, run the worker locally against a dev DB (or a test that drives one loop iteration) and show a queued SMS becoming a confirmed transaction.
4. `grep -rn "llama_cpp\|huggingface_hub" backend/app` → only inside `llamacpp_provider.py`, inside function/method bodies.
5. Self-review the full diff against Rulings and Constraints.

## When Done

`git add -A` in `.worktrees/phase-5`. **Do not commit.**
