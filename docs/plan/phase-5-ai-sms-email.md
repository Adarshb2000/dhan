# Phase 5: AI Service — SMS & Email Parsing

> Context needed: `00-architecture.md` (especially the `ai-worker` topology), `01-database-schema.md`. Builds on Phase 1 (worker container skeleton exists) and Phase 2 (accounts/transactions).

**Goal**: API endpoints for SMS/email ingestion that enqueue work; the `ai-worker` container picks it up, runs regex + LLM extraction, auto-creates pending transactions.

## Backend — `backend` container (enqueue side)

1. **API Endpoints** — `app/ai/router.py`:
   - `POST /ai/sms` — body: `{sender, body, received_at}`. Validates input, inserts a row into `ai_tasks` with `status='queued'`, returns immediately. No processing happens here.
   - `POST /ai/email` — body: `{from, subject, body, attachments: [{filename, content_base64}]}`. Same enqueue-only behavior; attachments are saved to `/data` before enqueueing so the worker can find them by path.
   - `GET /ai/tasks` — list tasks with status, for polling from the frontend if needed

## Backend — `ai-worker` container (processing side)

2. **LLM Provider Setup** — `app/ai/llm/`:
   - `base.py`: `LLMProvider` protocol with `generate()`, `generate_json()`, `is_healthy()`
   - `llamacpp_provider.py`: **V1 primary — not a stub.** Full implementation:
     - On `__init__`: check for GGUF file at `/data/models/qwen2.5-3b-instruct-q4_k_m.gguf`. If absent, download from HuggingFace via `huggingface_hub.hf_hub_download`. This runs once at worker startup.
     - Load `Llama(model_path=..., n_gpu_layers=N_GPU_LAYERS, n_ctx=4096)` — model stays in memory for the process lifetime.
     - `generate_json()`: prompt the model with a JSON-only system message, parse response, retry once if output isn't valid JSON.
     - `N_GPU_LAYERS` env var: `0` = CPU-only (default), `-1` = full GPU offload.
   - `openai_compat_provider.py`: HTTP client for any OpenAI-compatible endpoint (OpenRouter, MiMo API, etc.) — used when `LLM_BACKEND=openai_compat`. Useful in dev if you want to skip the local model download.
   - `mock_provider.py`: deterministic fixture responses, used in all tests — never makes real inference calls.
   - `__init__.py`: factory `get_llm_provider(config) -> LLMProvider` reads `LLM_BACKEND` env var (`llamacpp` default, `openai_compat`, `mock`).
   - All downstream code receives an `LLMProvider` instance via dependency injection — never imports a specific backend directly.

3. **Worker Loop** — `app/ai/worker_main.py` (replaces the Phase 1 no-op stub):
   - Poll loop: `SELECT * FROM ai_tasks WHERE status='queued' ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1`
   - On claim: set `status='processing'`, `claimed_by=<worker instance id>`
   - Dispatch to the right processor based on `type` (sms/email/receipt — receipt arrives in Phase 6)
   - On success: write `parsed_result`, `status='completed'`, `processed_at`
   - On failure: write `error_message`, `status='failed'` (or requeue with a retry count if you want that resilience later)
   - Rate limiting: max 1 concurrent LLM call (single GPU) — a simple in-process semaphore is enough at this scale

4. **SMS Parser** — `app/ai/sms_parser.py`:
   - **Regex layer**: patterns for major Indian banks (HDFC, SBI, ICICI, Axis, Kotak, etc.)
     - Extract: amount, type (debit/credit), last 4 digits, balance, merchant, date
     - Confidence: 0.99 for known patterns
   - **LLM fallback**: if no regex matches, call `llm_provider.generate_json()` with a prompt asking for `{amount, type, last_four_digits, merchant, date, currency, balance_after}`
   - Confidence: based on completeness of LLM response

5. **Email Parser** — `app/ai/email_parser.py`:
   - LLM-based: send email subject + body (plaintext stripped) through the `LLMProvider`
   - Prompt designed to extract: amount, merchant, date, card last 4, type
   - Detect if email contains a receipt attachment (for chaining with the receipt processor in Phase 6)

6. **Auto-Transaction Creator** — `app/ai/service.py`:
   - Match `last_four_digits` to user's accounts
   - If match found: create transaction with status based on confidence:
     - ≥ 0.97: `confirmed` (auto-created, shown in the auto-merged feed once Phase 7 exists)
     - 0.90–0.97: `pending_review`
     - < 0.90: still create as `pending_review` but flagged as low-confidence
   - Default category: "Miscellaneous > Other" (user recategorizes later)

## Frontend

7. **No UI changes yet** — tasks are processed in the background. Results appear in the Review queue (Phase 7).

## Deliverable

- SMS webhook endpoint that enqueues and (via the worker) auto-creates transactions
- Email webhook endpoint, same flow
- Regex patterns covering major banks for high-accuracy parsing
- LLM fallback for unrecognized formats
- Working `ai-worker` container actually doing something for the first time
