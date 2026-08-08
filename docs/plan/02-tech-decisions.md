# Technical Decisions Summary

| Decision                 | Choice                                               | Rationale                                                                                                                                          |
| ------------------------- | ----------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------|
| DB                        | PostgreSQL 16                                         | JSONB for AI results, materialized path queries, proven reliability                                                                                |
| ORM                       | SQLAlchemy 2.0 (async)                                | Type-safe, migration support via Alembic                                                                                                           |
| Auth                      | JWT (HS256, 7-day)                                    | Simple, stateless, no external dependency                                                                                                          |
| Frontend framework        | React 19 + Vite                                       | Fast, proven ecosystem, PWA support                                                                                                                 |
| Styling                   | Vanilla CSS                                           | Full control, no build dependency, custom design system                                                                                            |
| Charts                    | Recharts                                              | Lightweight, React-native, customizable                                                                                                            |
| OCR                       | PaddleOCR                                             | Lightweight CPU inference, good multilingual support                                                                                                |
| LLM runtime               | llama-cpp-python (V1, primary)                        | Loads GGUF model in-process in the ai-worker — no separate container, no HTTP hop. Same engine Ollama wraps, minus the wrapper.                     |
| LLM API fallback          | `OpenAICompatProvider` (V1.1)                         | Any OpenAI-compatible endpoint (OpenRouter, MiMo API, etc.) via one env var swap. Useful during dev or if you want a stronger model via API.         |
| Currency API              | Frankfurter                                           | Free, no API key, reliable                                                                                                                         |
| AI queue                  | DB-backed (`ai_tasks` table)                          | No Redis/Celery dependency; sufficient for single-user-at-a-time AI load                                                                            |
| **No Ollama**             | **llama-cpp-python in-process instead**               | **Ollama wraps llama.cpp and adds a container + HTTP hop with zero benefit here. `llama-cpp-python` is the same engine, loaded directly in the worker process.** |
| **AI process topology**   | **Separate `ai-worker` container, same image**        | **Isolates slow OCR/LLM jobs from the request/response path without adding network complexity — see `00-architecture.md`**                          |
| **Account balance**       | **Computed on read, never cached**                    | **Many mutation paths touch balance (create/edit/delete/discard/merge/unmerge/settle/casino); a stored column drifts. Compute-on-read removes the bug class entirely — see `00-architecture.md`** |
| **Splits vs. budgets**    | **Category/budget totals net `owed_to_me` splits**    | **A split expense isn't fully "your" spend; netting keeps budgets, dashboard, and the casino leisure-cap all consistent — see `00-architecture.md`** |
| **Casino topology**       | **Module in the same app/DB, not a separate service**  | **Needs atomic, live reads/writes against Savings and leisure-budget figures — a separate DB or API hop introduces drift and latency for no benefit** |
| Container orchestration   | Docker Compose                                        | Simple, self-hosted friendly                                                                                                                       |

## V2 Backlog (context for future phases)

| Feature                         | Notes                                                               |
| -------------------------------- | ---------------------------------------------------------------------|
| Casino (bet leisure budget)      | See `phases/phase-9-casino.md`                                       |
| AI-driven spending insights      | Requires larger model. V1 data export pipeline will feed into this.  |
| Recurring transaction detection  | Auto-tag transactions that pattern-match previous ones                |
| Income category tree             | Mirror the expense tree for income sources                            |
| People entity for splits         | Contact management, net balance tracking across time                  |
| Push notifications               | Budget alerts, spending anomalies                                     |
| Bank statement import (CSV/OFX)  | Bulk transaction import                                               |
| Data export pipeline             | Structured JSON/CSV export optimized for AI agent consumption          |
| Receipt email auto-forward       | IMAP poller or mailgun integration                                     |
