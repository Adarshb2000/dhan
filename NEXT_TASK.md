# NEXT_TASK.md — Phase 8.1: Local Model Stack, AI Pipeline Gaps, Walkthrough Fixes

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first (especially §3, §6a, and the updated §6b).

## Setup

Phases 1–8 are committed on `main`. Work in `.worktrees/phase-8-1` on branch `phase-8-1`, created from `main`. Create it with `git worktree add .worktrees/phase-8-1 -b phase-8-1 main` if it is missing.

- **Backend:** `cd backend && python3.12 -m venv .venv && .venv/bin/pip install -q -r requirements.txt -r requirements-dev.txt`, then `.venv/bin/pytest -q` against the standalone Postgres on `localhost:5432` (`paisa_test`).
- **Frontend:** `cd frontend && npm ci && npm run build`.
- **Docker:** do not start, stop or remove containers, and do not run `docker compose up`. `docker compose config` and `docker compose --profile llm config` are fine.
- **Dependencies:** no new Python or npm dependencies. Pillow is already present through pdfplumber; you may pin it in `requirements.txt` if you use it directly.

## Context

The architect ran the real stack with real models (≤3B) served by `llama-server`. Everything below comes from that run plus a Playwright walkthrough of the UI. Model output quality now matters, but the size cap is hard: **no model above ~3B, ever.**

## Rulings

### A — Local model stack (compose profile `llm`)

- **A1. Compose services.** Add two services to `docker-compose.yml`, both with `profiles: ["llm"]` and `restart: unless-stopped`:
  - Image: `ghcr.io/ggml-org/llama.cpp:server@sha256:fd349ea1bebb5b2eb1e31987260d955261d6c9f2d72bf7768d7922e76f0dcb1a` (pinned by digest).
  - `llm` command: `-hf ${LLM_HF_MODEL:-unsloth/Qwen3.5-2B-GGUF:Q4_K_M} --no-mmproj --jinja --chat-template-kwargs {"enable_thinking":false} -c 8192 --host 0.0.0.0 --port 8080`
  - `ocr` command: `-hf ${OCR_HF_MODEL:-ggml-org/GLM-OCR-GGUF:Q8_0} --jinja -c 8192 --host 0.0.0.0 --port 8080`
  - Environment: `HF_TOKEN: ${HUGGING_FACE_TOKEN:-}` and `LLAMA_CACHE: /models`. The token must never be written to any file.
  - Named volume `llama_cache:/models`, shared by both.
  - Healthcheck: `curl -fsS http://localhost:8080/health`. Curl exists in the image. Use a generous `start_period`, because the first start downloads about 2.5 GB.
  - **No host `ports:`.** The servers are internal to the compose network.
  - `ai-worker` gets `depends_on: {llm: {condition: service_healthy, required: false}, ocr: {condition: service_healthy, required: false}}`, so the default 4-service stack still starts.
  - **Verify:** `docker compose config --services` lists exactly 4 services, and `docker compose --profile llm config --services` lists 6.
- **A2. `vlm` OCR provider.** Add `app/ai/ocr/vlm_provider.py` and register `OCR_BACKEND=vlm` in the factory.
  - New settings: `OCR_VLM_BASE_URL` (default `http://ocr:8080/v1`), `OCR_VLM_MODEL` (default `glm-ocr`), `OCR_VLM_PROMPT` (default `Text Recognition:`), `OCR_VLM_TIMEOUT` (default 300 s).
  - `extract_text(image_path)` reads the file and sends one OpenAI-style `/chat/completions` request. The user message content is `[{"type":"image_url","image_url":{"url":"data:<mime>;base64,..."}}, {"type":"text","text":prompt}]`, with `temperature` 0 and `max_tokens` 2048.
  - Detect the MIME type from magic bytes (JPEG/PNG); reuse the existing detection helper if there is one.
  - Downscale images whose longest side exceeds 1600 px before encoding. Do it in `asyncio.to_thread`. This saves vision tokens on CPU.
  - Any HTTP, timeout or shape error raises `OCRError`. Return the stripped content.
  - Tests use `httpx.MockTransport`, injected through a constructor parameter, with no network. Cover: request shape, data URL, downscaling, error mapping, and empty content.
- **A3. Config surface.** In `docker-compose.yml`, pass the new `OCR_VLM_*` variables to `ai-worker`.
  - `.env.example` gains a documented "Local models (profile llm)" block: `LLM_BACKEND=openai_compat`, `OPENAI_COMPAT_BASE_URL=http://llm:8080/v1`, `OPENAI_COMPAT_MODEL=qwen3.5-2b`, `OCR_BACKEND=vlm`, `OCR_VLM_BASE_URL=http://ocr:8080/v1`, plus the run command `docker compose --profile llm up -d`.
  - Code defaults stay unchanged.
  - README (or the existing docs section on running): add one short section on the local model profile and the ≤3B rule.

### B — AI pipeline gaps found with real models

- **B1. Categorise SMS and email transactions.** Today every SMS/email transaction gets `expenses/miscellaneous/other`; only receipts run `categorizer.py`. After a successful parse, before `create_transaction`, run one categorisation call with the merchant, the raw description and the transaction type:
  - debit → the user's **expense** leaf paths
  - credit → the user's **income** leaf paths. Check the seed. If there is an income fallback leaf (for example "other income"), use it; otherwise keep the current fallback.
  - Reuse `categorizer.py` (extend it to take the candidate leaf list and fallback). Any path not in the candidate list, or any LLM error, means the fallback. Categorisation failure never fails the task.
  - Regex-parsed SMS (no LLM in parsing) also gets categorised when a merchant is present.
  - The `mock` provider must keep the existing tests deterministic.
- **B2. Non-transaction emails.**
  - Add `"is_transaction"` (boolean: "true only if this message reports money that already moved; promotions, offers, OTPs, statements-ready notices and loan offers are false") to `LLM_FIELDS_PROMPT`.
  - When it is explicitly `false`, the task completes with `unlinked_reason="not_transaction"` and no transaction, and it is **auto-dismissed** (`parsed_result.dismissed = true` plus a timestamp, per the R5 JSONB rule). It never appears in `/review/pending` or `/review/count`.
  - Map `not_transaction` to a human sentence in the review UI anyway, for completeness.
  - A missing or non-boolean value means the current behaviour.
- **B3. Receipt item sanity.**
  - The 2B model misread item prices on one receipt: the items summed to 1530 against a 450 total. Merge and create then scale the items silently.
  - Rule: if the sum of the item totals is outside `[0.5 × total, 1.5 × total]`, discard the items. Use a single component for the full total, categorised as the most common item category; with no items, run the categoriser on the store name.
  - Record `parsed_result.items_discarded = true` with the original items kept for the review UI.
  - Within the band, the existing balance/scale logic applies unchanged. Test both sides of the band and the boundaries.
- **B4. Card digits on receipts.**
  - `find_last_four` must match the common Indian receipt forms: `XXXX5678`, `XXXX XXXX XXXX 5678`, `**5678`, `xx5678`, `Card ending 5678`, `A/c no. XXXXXX1234`.
  - It must not match bill numbers, GSTIN, phone numbers or amounts: require a mask or a card/account keyword.
  - Add a test table.

### C — UI walkthrough fixes

- **C1. The Splits account is never a user-chosen leg.**
  - Backend: `transactions.service` rejects a `type='splits'` account as `source_account_id` or `destination_account_id` with a 422 (`TransactionValidationError`).
    - On create, always.
    - On update, only when a leg **changes** to a splits account. Existing settlement transfers, which `splits.service.settle` builds directly and which carry the Splits leg, must keep their descriptive fields editable.
  - The same rule applies to review `create`/`edit`, which go through the same service. Add tests: create, update, review create, and editing a settlement transfer's description still works.
  - Frontend: exclude `type === 'splits'` accounts from every account picker. That covers the transaction form, review Create/Edit, and any other picker. Check the settle picker too.
  - Review Create must not preselect the Splits account. Preselect nothing, or the first eligible account.
- **C2. Currency API.**
  - `api.frankfurter.app` now answers 301 to `api.frankfurter.dev/v1`.
  - Change the default `CURRENCY_API_URL` to `https://api.frankfurter.dev/v1` in config, compose and `.env.example`. Keep the `from` query parameter; it was verified to work on v1, as does `base`.
  - Create the client with `follow_redirects=True`. Update any test that asserts the URL.
- **C3. FAB overlap.**
  - At a 390 px viewport, the page-level FABs ("Add account" on `/accounts`, "Add transaction" on `/transactions`) sit exactly under the global quick-actions toggle, which intercepts every tap.
  - Stack page FABs above the quick-actions toggle: a shared CSS offset token, so it works for every page FAB. Do not remove either control.
  - Respect safe-area insets and the bottom nav height.
- **C4. Paste-SMS toast.** "SMS queued. It will appear in Review once parsed." is wrong when the parse auto-confirms. Change it to "SMS sent for parsing." No polling.

## Tests

1. A2, B1–B4 and C1–C2 as specified above.
2. Every existing test passes. Fix only tests whose expectations these rulings deliberately change (fallback category, URL), and say which ones in your report.
3. `npm run build` is clean.

## Constraints

- No schema change or migration. Invariants 1–3 hold. Invariant 4 as amended in §6b: 4 default services plus the optional `llm` profile.
- Every model call goes through `LLMProvider` or `OCRProvider` classes. No HTTP to a model outside a provider.
- No float money. Async DB. Blocking work goes in `asyncio.to_thread`. User scoping everywhere.
- No casino.
- Do not touch `PROJECT_SUMMARY.md`, `docs/plan/**`, `PROJECT_STATE.md`, `NEXT_TASK.md`, `.claude/`, `.opencode/`, `opencode.json`.

## When Done

Run `git add -A` in `.worktrees/phase-8-1`. **Do not commit.** Report: the files changed, which tests changed and why, and the output of both `docker compose config --services` commands.
