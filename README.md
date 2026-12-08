# paisa

Self-hosted AI expense tracker. FastAPI + Postgres backend, React/Vite frontend, Docker Compose.

```
./setup.sh                    # creates .env with generated secrets
docker compose up -d --build  # postgres, backend, ai-worker, frontend (http://localhost:3000)
```

See [Self-hosting](#self-hosting) below.

The `backend` container runs `alembic upgrade head` before starting and exits if it fails; `ai-worker` never migrates.

## Self-hosting

1. Run `./setup.sh`. It creates `.env` from `.env.example` and fills in `JWT_SECRET`, `SECRETS_KEY` and a random database password. It asks for your public URL (used for CORS) and an optional admin password. It never prints secrets. Re-running it only fills empty secrets and leaves the database password alone.
2. Run `docker compose up -d --build`. The backend migrates the database, then creates the first account if no user exists.
3. Open the app and sign in as `admin`. If you gave no admin password, read the generated one with `docker compose logs backend | grep -A3 "paisa admin"`.
4. You must choose a new username and password before anything else works. This is the forced first-login change.
5. The admin creates the other users under More, Manage users (temporary password, which they must change at first login). The admin is also a normal user with their own data. Public sign-up is off; set `ALLOW_SIGNUP=true` in `.env` to open it.

Notes:

- `.env` holds `SECRETS_KEY`, which decrypts remembered document passwords. Keep `.env` out of database backups, and keep a separate copy of it.
- Login is rate limited (10 failed attempts per client IP and username in 15 minutes). The counter is in memory, per backend process, and resets on restart.
- Put HTTPS in front with a reverse proxy. With Caddy, a `Caddyfile` of
  ```
  paisa.example.com {
      reverse_proxy localhost:3000
  }
  ```
  is enough; set the same address as the public URL (`CORS_ORIGINS`) in `.env`, and set `PAISA_BIND=127.0.0.1` so the UI is reachable only through the proxy (by default port 3000 listens on all interfaces). Postgres and the backend port are not published in the default compose file. The client IP for login rate limiting is taken from `X-Forwarded-For`, trusted only from the paisa-network gateway (`172.28.0.1`), which is how a proxy on the host appears. For internet exposure, use `PAISA_BIND=127.0.0.1` behind a host proxy. Known limits when port 3000 is published directly: on Docker Desktop (macOS, Windows), and for IPv6 clients forwarded by docker-proxy on Linux, clients appear as the gateway, so they share one rate-limit bucket and can set their own IP.
- Development with hot reload (bind-mounts `backend/` and `frontend/`): `docker compose -f docker-compose.yml -f docker-compose.dev.yml up`. The default `docker-compose.yml` is the production file and uses the code baked into the image; the dev file also publishes Postgres (5432) and the backend API (8000) on the host.

## Local models (profile `llm`)

An optional compose profile runs two llama.cpp `llama-server` containers, `llm` (text) and `ocr` (receipt images), so SMS/email parsing and receipt OCR work with real models on a CPU-only machine:

```
docker compose --profile llm up -d
```

Then set, in `.env` (see the "Local models" block in `.env.example`): `LLM_BACKEND=openai_compat`, `OPENAI_COMPAT_BASE_URL=http://llm:8080/v1`, `OPENAI_COMPAT_MODEL=qwen3.5-2b`, `OCR_BACKEND=vlm`, `OCR_VLM_BASE_URL=http://ocr:8080/v1`.

- The models (`unsloth/Qwen3.5-2B-GGUF:Q4_K_M` and `ggml-org/GLM-OCR-GGUF:Q8_0`) are downloaded on first start, about 2.5 GB, into the `llama_cache` volume. Export `HUGGING_FACE_TOKEN` in your shell if the download needs one; it is never written to a file.
- **Size rule: every model must be at most about 3B parameters.** The target is cheap hardware with CPU inference. Do not point `LLM_HF_MODEL` or `OCR_HF_MODEL` at anything larger.
- A plain `docker compose up` still starts exactly four services; the model servers have no host ports.

## Investments

Each broker is its own account of type **Brokerage** (for example one for Zerodha, one for Groww). Its normal transactions are the cash you move in and out; the shares and funds it holds are tracked separately as a snapshot.

- **Import holdings:** open Portfolio, tap Import holdings, pick the brokerage account and upload the holdings file (`.xlsx` or `.csv`, up to 5 MB). Zerodha: Console, Portfolio, Holdings, Download. Groww: Holdings, download the report. Review the preview (added, changed, removed) and Apply. Applying replaces that account's holdings with the file. Re-import after trades. Files with formulas, macros or encryption are rejected.
- **Prices:** fetched daily after 20:00 IST by the `ai-worker` (and once at startup if recent prices are missing), only for ISINs you hold. Mutual funds come from AMFI `NAVAll.txt`, listed securities from the NSE daily CM bhavcopy. You can also tap Refresh prices (once per 10 minutes). Both URLs can be overridden with `AMFI_NAV_URL` and `NSE_BHAVCOPY_URL_TEMPLATE`.
- **Caveats:** prices are end of day from free public sources and may lag by a day or more (a price older than 5 days is flagged stale). Holdings are assumed to be in INR and totals are converted to your default currency.

### Document passwords, statements by email, broker transfers

- **Document passwords:** statements are often encrypted with your PAN in capitals. Settings, "Document passwords", lets you remember your PAN and other PDF passwords. They are stored Fernet-encrypted in the database and are never shown again. Set `SECRETS_KEY` in `.env` first (generation command in `.env.example`; several comma-separated keys are allowed for rotation, the first encrypts). Without it, remembering is disabled and you are asked each time instead. **Keep the key out of database backups.** If you lose it, stored passwords are unrecoverable and you must enter them again. Receipts and statements try your name and date of birth guesses first, then your stored PAN, then your stored PDF passwords.
- **Investment emails:** an email from a broker or depository domain (`INVESTMENT_SENDER_DOMAINS`, default Zerodha, Groww, CDSL, NSDL, CAMS, KFintech, Upstox, Angel One) with a PDF attachment and a subject mentioning statement, holding, CAS or consolidated account is read as a holdings statement. Contract notes are set aside (never turned into transactions). Other mail from those senders goes through the normal pipeline.
- **Statement review:** every parsed statement or CAS appears under "Statements to review" in Portfolio, one entry per demat account or folio, and is never applied automatically. Check the diff, pick the brokerage account if it was not matched (by last four digits, then by broker name), then Apply or Discard. A locked PDF shows a password field with an optional "Remember for future statements"; wrong passwords are limited to 10 per hour. The parser is deterministic (no AI) and based on common statement layouts, so check the warnings.
- **Broker transfers:** a bank debit to a broker (Zerodha, Groww, Upstox, Angel One, or a clearing corporation) becomes a pending transfer from the bank account to your brokerage account when exactly one brokerage account matches; a payout credit becomes a transfer the other way. Otherwise it stays an ordinary expense or income.
- **Dividends:** credits that look like dividends are categorised as Income, Dividends.
- **Attachment retention:** email attachments are stored on the data volume under `receipts/<task id>/` (not in the database). A statement PDF is deleted as soon as it has been parsed (at email time, or when you unlock it); the parsed rows stay in the database. A statement that is still locked keeps its file until you unlock or discard it. Unreadable statements and ordinary receipt attachments stay on disk; delete old `receipts/` folders if you want them gone. Encrypted receipt PDFs that need OCR are rendered in-process (page size capped at 25 megapixels), so their password never appears on a command line.
