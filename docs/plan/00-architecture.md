# Architecture — Reference Doc

> Read this before working on any phase. It doesn't change per-phase; every phase doc assumes you already know this.

## Overview

A self-hosted, AI-powered expense tracker for a household (never more than ~50-100 users on one instance — the constraint here is maintainability, not scale):

- Double-entry-ish bookkeeping with multi-currency support
- Hierarchical category tree with cascading, computed-on-query totals and spending limits
- AI automation — SMS/email parsing, receipt OCR, auto-categorization, transaction matching
- Splits, budgets, tags, powerful filtering
- A "gamble your leisure budget" casino module (V2)
- Mobile-first PWA, dark mode

**Stack**: FastAPI · React (Vite) · PostgreSQL · Docker · llama-cpp-python (Qwen2.5-3B GGUF) · PaddleOCR

---

## Deployment Topology

One repo, one `docker-compose.yml`, five containers:

```
┌────────────────────────────────────────────────────────────────────┐
│                          Docker Compose                            │
│                                                                      │
│  ┌──────────┐  ┌──────────┐  ┌────────────────────────┐  ┌───────┐ │
│  │  React   │  │ FastAPI  │  │       AI Worker         │  │Postgr │ │
│  │  (Vite)  │◄►│ Backend  │  │  (same image, different │◄►│  es   │ │
│  │  :3000   │  │  :8000   │  │  command)               │  │ :5432 │ │
│  │          │  │          │  │  llama-cpp-python loads  │  │       │ │
│  └──────────┘  └────┬─────┘  │  GGUF model in-process  │  └───────┘ │
│                     │        └──────────┬──────────────┘            │
│                     └──────────────────┘                            │
│                    ai_tasks table = the queue, no HTTP between      │
│                    backend and worker. LLM runs in-process          │
│                    inside the worker — no separate LLM container.   │
│                                                                      │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │        Shared Volume: /data  (receipts, OCR cache, models/)   │  │
│  └──────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────┘
```

### Why a separate `ai-worker` container (and why it's not a "microservice")

The `backend` and `ai-worker` containers run the **exact same Docker image** — same code, same `requirements.txt`. Only the `command:` differs in `docker-compose.yml`:

```yaml
backend:
  build: ./backend
  command: uvicorn app.main:app --host 0.0.0.0 --port 8000
  ...

ai-worker:
  build: ./backend        # same build context/image as backend
  command: python -m app.ai.worker_main
  ...
```

- `POST /ai/sms`, `/ai/email`, `/ai/receipt` in the backend do nothing but validate input and `INSERT` a row into `ai_tasks` with `status='queued'`, then return immediately.
- `app/ai/worker_main.py` is a small loop: claim a queued row with `SELECT ... FOR UPDATE SKIP LOCKED` (safe even if you ever scale to 2 worker replicas), run the existing pipeline function (`sms_parser`, `receipt_processor`, etc. — unchanged), write status/result back.
- There is **no network call** between `backend` and `ai-worker`. The Postgres table is the queue; the shared `/data` volume carries receipt files. No new API contract to maintain, no service discovery, no distributed transactions.

This buys you: a slow OCR+LLM job can never block the API from serving a dashboard request, and the worker can crash/restart independently. It costs: one more `docker-compose` service block, and standard queue re-claim logic (if a worker dies mid-job, a timeout requeues the row).

### Why not full microservices, and why casino stays in the same app

At household scale, splitting further (e.g. a separate "categories service", a separate "casino service" with its own DB) adds real cost — network calls, duplicated data, eventual-consistency bugs — for zero benefit, since nothing here needs independent horizontal scaling. The two splits above exist for genuine reasons (GPU/ML dependency isolation, and blast-radius isolation for a background job), not because "more services = better architecture."

The casino module is *not* split out, on purpose: it reads live leisure-budget and savings-balance figures and must atomically debit/credit the Savings account when a bet resolves. That needs the same database and the same transaction boundary as `accounts`/`budgets`. It lives at `app/casino/`, structured like every other feature module, calling the existing accounts/budgets services in-process.

---

## LLM Abstraction Layer

All LLM calls go through an `LLMProvider` protocol — the inference backend is swappable via config:

```python
class LLMProvider(Protocol):
    async def generate(self, prompt: str, system: str = "") -> str: ...
    async def generate_json(self, prompt: str, system: str = "", schema: dict = None) -> dict: ...
    async def is_healthy(self) -> bool: ...
    def get_model_info(self) -> dict: ...
```

| Implementation        | When                        | How                                                                  |
| --------------------- | --------------------------- | ---------------------------------------------------------------------|
| `LlamaCppProvider`    | V1 (now, primary)           | `llama-cpp-python` loads GGUF model in-process inside the ai-worker |
| `OpenAICompatProvider`| V1.1 (external API option)  | Any OpenAI-compatible endpoint (OpenRouter, MiMo API, etc.)          |

> **Why not Ollama:** Ollama is a wrapper around llama.cpp that adds a separate container, an HTTP hop per inference call, and a process boundary — with no benefit at this scale. `llama-cpp-python` is the same inference engine, loaded directly in the worker process. No network call, one fewer container, same GGUF models.

Swapping is one env var: `LLM_BACKEND=llamacpp` (default) or `LLM_BACKEND=openai_compat` (point at any OpenAI-compatible API). Downstream code (`sms_parser`, `email_parser`, `receipt_processor`, `categorizer`) receives an `LLMProvider` instance via dependency injection and never imports a specific backend directly.

```
app/ai/llm/
├── __init__.py              # Factory: returns provider based on LLM_BACKEND env var
├── base.py                  # LLMProvider Protocol
├── llamacpp_provider.py     # llama-cpp-python in-process loader (V1 primary)
└── openai_compat_provider.py # Any OpenAI-compatible HTTP endpoint (V1.1)
```

### Model setup for `LlamaCppProvider`

The GGUF model file lives in the shared `/data/models/` volume. On first startup the worker checks for it and downloads it from HuggingFace if absent:

```python
# app/ai/llm/llamacpp_provider.py (startup logic)
MODEL_REPO = "Qwen/Qwen2.5-3B-Instruct-GGUF"
MODEL_FILE = "qwen2.5-3b-instruct-q4_k_m.gguf"
MODEL_PATH = Path("/data/models") / MODEL_FILE

if not MODEL_PATH.exists():
    from huggingface_hub import hf_hub_download
    hf_hub_download(repo_id=MODEL_REPO, filename=MODEL_FILE, local_dir="/data/models")
```

GPU acceleration is opt-in via the `N_GPU_LAYERS` env var (default: 0 = CPU-only):

```python
llm = Llama(
    model_path=str(MODEL_PATH),
    n_gpu_layers=int(os.getenv("N_GPU_LAYERS", 0)),
    n_ctx=4096,
    verbose=False,
)
```

Set `N_GPU_LAYERS=-1` to offload all layers to GPU. The model loads once at worker startup and stays in memory — no reload per request.

---

## Two Fixed Design Decisions (read this — these override anything that looks ambiguous in an individual phase doc)

### 1. Account balances are computed, never cached

There is **no `current_balance` column** on `accounts`. Every read goes through one function/view:

```sql
-- conceptual — implement as a SQLAlchemy service function or a Postgres view
SELECT
  a.id,
  a.opening_balance
    + COALESCE(SUM(CASE WHEN t.destination_account_id = a.id THEN t.total_amount END), 0)
    - COALESCE(SUM(CASE WHEN t.source_account_id      = a.id THEN t.total_amount END), 0)
    AS balance
FROM accounts a
LEFT JOIN transactions t
  ON (t.destination_account_id = a.id OR t.source_account_id = a.id)
  AND t.status = 'confirmed'
GROUP BY a.id;
```

Reasoning: this app has many mutation paths that touch balance (create, edit, delete, discard, merge, unmerge, settle-split, casino bet resolution). A cached column means every one of those paths must remember to update it correctly, forever — one missed spot and balances silently drift. At this scale (thousands of transactions per account, not millions), computing on read is fast enough and removes the entire bug class. If a dashboard query ever needs to be faster, add a Postgres materialized view refreshed on a schedule — but treat it as a cache of the query above, not a second source of truth.

### 2. Category/budget/dashboard totals are net of splits

When a transaction is split (e.g. dinner paid in full by you, split 4 ways), the amount that counts against your categories, budgets, and dashboard spending is **not** the full `transaction_components.amount` — it's that amount minus whatever is `owed_to_me` on that component. You didn't really spend the portion your friends owe you back.

Implement as a view all aggregation queries read from instead of `transaction_components` directly:

```sql
CREATE VIEW component_net_amounts AS
SELECT
  tc.id AS component_id,
  tc.transaction_id,
  tc.category_id,
  tc.amount - COALESCE(s.owed_sum, 0) AS net_amount,
  tc.amount AS gross_amount
FROM transaction_components tc
LEFT JOIN (
  SELECT component_id, SUM(amount) AS owed_sum
  FROM splits
  WHERE type = 'owed_to_me'
  GROUP BY component_id
) s ON s.component_id = tc.id;
```

- Category tree aggregation (Phase 3), budget progress (Phase 3), and dashboard spending totals (Phase 8) all sum `net_amount` from this view.
- The transaction detail view still shows `gross_amount` (what you actually paid) — netting only applies where "how much did I really spend" is the question.
- This matters doubly once the casino module ships: the leisure-budget figure that caps gambling is read from this same net calculation, so a split dinner doesn't wrongly shrink (or inflate) what you're allowed to bet.
- `i_owe`-type splits are not netted into spend calculations in V1 — they're tracked only in the Splits account balance. Revisit if a concrete case shows up where that's wrong.

---

## Project Structure

```
expense-tracker-v3/
├── docker-compose.yml            # backend, ai-worker, frontend, postgres (4 containers, no LLM server)
├── .env.example
├── .env
├── nginx.conf
│
├── backend/                      # single image, two entry points
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── alembic.ini
│   ├── alembic/{env.py,versions/}
│   └── app/
│       ├── main.py                # FastAPI app (uvicorn entry point)
│       ├── config.py               # Pydantic settings
│       ├── database.py             # Async SQLAlchemy engine + session
│       ├── models.py                # All SQLAlchemy models
│       ├── dependencies.py
│       │
│       ├── auth/            {router,schemas,service,seed}.py
│       ├── accounts/        {router,schemas,service}.py   # balance view lives here
│       ├── transactions/    {router,schemas,service,filters}.py
│       ├── categories/      {router,schemas,service}.py   # net-amount aggregation
│       ├── tags/            {router,schemas,service}.py
│       ├── budgets/         {router,schemas,service}.py   # net-amount aggregation
│       ├── splits/          {router,schemas,service}.py
│       ├── currency/        {router,service}.py
│       ├── casino/          {router,schemas,service}.py   # V2 — see phase-9
│       ├── review/          {router,schemas,service}.py
│       ├── dashboard/       {router,schemas,service}.py
│       │
│       └── ai/
│           ├── worker_main.py          # ai-worker entry point (polling loop)
│           ├── router.py               # POST /ai/sms|email|receipt — enqueue only
│           ├── schemas.py
│           ├── service.py              # orchestrator, called by worker_main
│           ├── queue.py                # claim/complete/fail helpers over ai_tasks
│           ├── sms_parser.py
│           ├── email_parser.py
│           ├── receipt_processor.py
│           ├── categorizer.py
│           ├── transaction_matcher.py
│           └── llm/
│               ├── __init__.py         # factory: reads LLM_BACKEND env var
│               ├── base.py             # LLMProvider Protocol
│               ├── llamacpp_provider.py  # in-process GGUF loader (V1 primary)
│               ├── openai_compat_provider.py  # any OpenAI-compatible API (V1.1)
│               └── mock_provider.py    # deterministic fixture responses for tests
│
├── frontend/                      # React + Vite (unchanged structure — see below)
│   ├── Dockerfile
│   ├── package.json / vite.config.js / index.html
│   ├── public/{manifest.json,sw.js,icons/}
│   └── src/
│       ├── main.jsx / App.jsx / index.css
│       ├── api/          # one client module per backend module
│       ├── context/       {AuthContext,ThemeContext}.jsx
│       ├── hooks/
│       ├── components/    {layout,ui,accounts,transactions,categories,budgets,
│       │                    tags,splits,review,dashboard,upload,casino}/
│       └── pages/          # one page per major route
│
└── data/                    # Docker volume mount
    ├── receipts/
    └── ocr_outputs/
```

---

## Default Category Tree & Tags

Seeded on user registration (unchanged from the original master plan):

```
Expenses (root)
├── Essentials
│   ├── Groceries
│   ├── Rent / Housing
│   ├── Utilities (Electricity, Water, Gas, Internet & Phone)
│   ├── Transportation (Fuel, Public Transit, Maintenance)
│   └── Healthcare (Medicine, Doctor Visits, Insurance Premiums)
├── Food & Dining (Dining Out, Order In / Delivery, Snacks & Beverages, Alcohol)
├── Lifestyle (Clothing & Accessories, Personal Care, Fitness & Sports, Subscriptions)
├── Entertainment (Movies & Shows, Gaming, Books & Media, Events & Concerts)
├── Education (Courses & Certifications, Books & Materials, Tuition)
├── Financial (Taxes, Insurance, EMI / Loan Payments, Bank Charges & Fees)
├── Investments (Stocks & Mutual Funds, Fixed Deposits, Crypto, Retirement / Pension)
├── Gifts & Donations (Gifts Given, Charity / Donations)
├── Travel (Flights, Hotels & Stay, Local Transport, Activities & Sightseeing)
└── Miscellaneous (Home Improvement, Electronics & Gadgets, Pet Care, Other)
```

Default tags: `#vacation (#4ECDC4)`, `#work (#45B7D1)`, `#birthday (#F7DC6F)`, `#emergency (#E74C3C)`, `#recurring (#9B59B6)`, `#reimbursable (#2ECC71)`, `#impulse (#E67E22)`.

---

## Design System (for any frontend phase)

- Dark theme: deep backgrounds (#0A0A0F, #12121A, #1A1A2E), cyan-to-purple accent gradient
- Typography: Inter (Google Fonts)
- Glassmorphism utility classes, CSS custom properties for spacing/radius/shadow tokens
- Animations: fade-in, slide-up, scale-in; page transitions slide left/right by nav direction
- Charts: Recharts
- Styling: vanilla CSS, no build-time CSS framework
