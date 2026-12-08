# NEXT_TASK.md — Phase 12.2: Inbox UI, connect email, setup.sh mail question, Cloudflare Worker, guides

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first (row 12). Phase 12.1 (`5326e80`) built the backend:
> - `backend/app/mail/` (`crypto.py` is the reference implementation of the format);
> - `backend/tests/fixtures/mail_crypto_vector.json`;
> - the `/mail` API (`router.py`, `schemas.py`) and `mail_key` in the login response;
> - `/auth/config.mail_enabled`;
> - the compose `mail` service;
> - the `setup.sh` TODO marker.
>
> Read those, plus `frontend/src/context/AuthContext.jsx`, `frontend/src/api/client.js`, `frontend/src/App.jsx`, `frontend/src/pages/More.jsx`, `setup.sh`, `docs/selfhost/README.md`, and `backend/tests/test_phase_11_1.py` (setup.sh test style).

## Setup

Work in `.worktrees/phase-12-2` on branch `phase-12-2`, created from `main` with `git worktree add .worktrees/phase-12-2 -b phase-12-2 main`.

- **Backend:** create the venv first: `cd backend && python3.12 -m venv .venv && .venv/bin/pip install -q -r requirements.txt -r requirements-dev.txt`. Then `.venv/bin/pytest -q` against `localhost:5432` (`paisa_test`). Before EVERY pytest invocation wait until `pgrep -f 'bin/[p]ytest'` is empty.
- **Frontend:** `npm ci && npm run build`. Node 22 is installed.
- **Docker:** only `docker compose config` with throwaway env files. No `up`/`build`/`pull`/`run`. Never touch the running `paisa-*` containers or the real `.env`.
- **Dependencies:** no new npm or Python runtime dependencies. Use WebCrypto (`crypto.subtle`) and `DecompressionStream('gzip')`, both built into browsers and Node 22.

## Owner decisions (from 12.1, unchanged)

- Mail is sealed to the user. The browser unwraps the private key with the login password and decrypts. The server never sees the unwrapped key on this path.
- An admin password reset makes old mail permanently unreadable: show it as locked, with a plain explanation. There is no recovery key.
- The Gmail forwarding confirmation is a highlighted card with its code and link.
- `setup.sh` asks whether to run the mail receiver here, use a Cloudflare Email Worker, or skip mail. Each answer points to a guide in `docs/selfhost/`.

## Rulings

- **W1. Crypto module** `frontend/src/crypto/mailCrypto.js`: plain ES module with no React. It runs in browsers and in Node 22 (`globalThis.crypto.subtle`). It implements exactly the M1 format from `backend/app/mail/crypto.py`.
  - **`unwrapPrivateKey({key_id, wrapped, salt, iterations}, password) -> CryptoKey`:**
    - Derive the KEK: PBKDF2-SHA256 over the password's UTF-8 bytes, with the given salt and iterations, producing a 256-bit key.
    - Decrypt the PKCS#8 bytes with AES-GCM: the nonce is the first 12 bytes of `wrapped`, and the AAD is the bytes of `paisa-key-v1|` followed by the 16 raw bytes of `key_id`.
    - Import the result as X25519 `pkcs8`, **non-extractable**, usage `deriveBits`.
    - A wrong password throws `WrongKeyPassword`.
  - **`openSealed(privateKey, publicKeyRaw, messageId, partName, sealed) -> Uint8Array`:**
    - Check the version byte is `0x01`.
    - Read `eph_pub` (32 bytes) and the nonce (12 bytes); the rest is ciphertext.
    - `deriveBits` X25519 with `eph_pub` gives the 32-byte shared secret.
    - HKDF-SHA256 over the shared secret: salt = `eph_pub || user_pub`, info = `paisa-mail-v1`, 256 bits.
    - AES-GCM decrypt with AAD = `paisa-mail-v1|` + message id bytes + `|` + `meta` or `raw`.
    - The user's public key is needed for the HKDF salt. If the API does not return it, add `public_key` (base64) to the `mail_key` bundle in the backend (login response and `GET /mail/key`), with a test. It is safe to expose.
  - **`gunzip(bytes)`** uses `DecompressionStream`.
  - **Vector test:** `frontend/scripts/test-mail-crypto.mjs`, run with `node frontend/scripts/test-mail-crypto.mjs`, plus an npm script `"test:crypto"`.
    - It opens `backend/tests/fixtures/mail_crypto_vector.json` with the module and asserts both plaintexts match.
    - It asserts a wrong password and a wrong message id both fail.
    - Also run it from the backend suite: a pytest that shells out to `node` when `node` is on PATH, and skips otherwise.
- **W2. Key handling in the app.**
  - On login, after the server answers, unwrap `mail_key` with the password the user just typed. That password is in memory at that moment only; never store it.
  - Store the resulting non-extractable `CryptoKey` in IndexedDB, in database `paisa-keys`, store `keys`, keyed by `user.id` + `key_id`.
  - On logout, delete the key store, alongside the existing `paisa-*` cache cleanup.
  - Unwrapping must never block login. On failure, log nothing sensitive and let the Inbox show the unlock prompt.
  - **After a password change** (`/auth/change-credentials`): the server re-wraps the key with the same `key_id`, so the stored `CryptoKey` stays valid. Re-unwrap the new bundle only if `key_id` changed or no key is stored.
  - **Unlock prompt** (Inbox) when no stored key matches the current `key_id`, e.g. a new browser where IndexedDB was cleared: ask for the password, fetch `GET /mail/key`, unwrap and store.
  - **`key_missing: true` from `/mail/address`** (an old session from before 12.1): show "Log out and log in again to finish setting up your inbox", with a button that does it.
- **W3. Inbox page** `pages/Inbox.jsx` at `/inbox`.
  - **Navigation:** linked from More (and from the dashboard empty state if one exists). Do not add a 6th bottom-nav tab, which breaks at 360px. Show an unread-style count only if trivial; it is not required.
  - **List:** pages through `GET /mail/messages` with `next_cursor` ("Load more"). Each row shows decrypted `meta` (from, subject, received time) and the server `summary` as a small status chip.
    - Link the chip to the transaction (`/transactions/:id`), the Portfolio import, or Review, depending on `outcome`.
    - **Locked rows** show "Locked: your password was reset, so this message can no longer be opened" and keep the delete action.
  - **Gmail confirmation card**, pinned at the top while one is present and less than 7 days old, showing:
    - the code in large text, with a Copy button;
    - "Open confirmation link" as a normal link (`target="_blank" rel="noopener noreferrer"`), shown only when `special.gmail_confirmation.link` is present (the backend already restricts it to Gmail URLs);
    - one line of explanation.
  - **Message view** (`/inbox/:id`): fetch the raw part, decrypt, gunzip, then parse the MIME in the browser.
    - Write a small parser in `frontend/src/mail/mime.js` covering multipart, base64 and quoted-printable transfer encodings, charset via `TextDecoder`, and RFC 2047 encoded-word headers. Unit-test it in the Node test script with 3 samples: plain text, multipart/alternative with HTML, and one with a PDF attachment.
    - Show headers (From, To, Subject, Date) and the text body, preferring text/plain.
    - **HTML**, when it is the only body or when the user picks "Show formatted": render it in `<iframe sandbox="" srcdoc=…>` (no `allow-scripts`, no `allow-same-origin`), with a CSP meta tag injected into the srcdoc of `default-src 'none'; img-src data:; style-src 'unsafe-inline'`. That blocks remote images and tracking pixels. Add a note: "Remote images are blocked."
    - **Attachments** are listed with name and size. Downloading creates a Blob URL with `download=`, never inline display.
    - Also offer delete.
  - **Delete all:** a type-to-confirm box ("delete all"); no `window.confirm`.
  - Vanilla CSS with existing tokens. Must work at 360px. Empty state: point to Connect email.
- **W4. Connect email page** `pages/ConnectEmail.jsx` at `/inbox/connect`, linked from the Inbox header and More.
  - Shows the address with a Copy button and "Get a new address", which calls `POST /mail/address/rotate` after an inline confirm explaining that the old address stops working.
  - When `mail_enabled` is false: explain that the server admin has not set up mail, and link the self-hosting mail guide.
  - **Gmail steps:**
    1. Settings → Forwarding and POP/IMAP → Add a forwarding address → paste the address.
    2. Gmail sends a confirmation: it appears in your paisa Inbox; open the card and click the link or copy the code.
    3. Create a filter that forwards only financial mail. Show a ready-made "From" query for the filter, built from bank, card, broker, wallet and receipt sender domains. Keep that domain list in one JS module, seeded from the backend `INVESTMENT_SENDER_DOMAINS` plus common Indian bank, card and UPI domains, so it is easy to edit. Offer a Copy button for the query.
    - Explain that forwarding everything is possible but not recommended (password resets and OTPs).
  - **Outlook steps:** Settings → Mail → Rules → add a rule with "Forward to", with the same sender-list advice. No confirmation mail.
- **W5. `setup.sh` mail question** (at the TODO marker, after the LLM question). Asked once; re-runs keep the answer like the others.
  - **"Receive mail on this server (needs port 25 open and an MX record)":**
    - add the `mail` profile to `COMPOSE_PROFILES`;
    - ask for `MAIL_DOMAIN`, defaulting to the host of the public URL, validated like the domain check;
    - ask for the SMTP port, default 25, as `MAIL_SMTP_PORT`;
    - print the MX record to create (`MAIL_DOMAIN. MX 10 <public host>.`);
    - guide: `docs/selfhost/mail-local.md`.
  - **"Use a Cloudflare Email Worker":**
    - ask for `MAIL_DOMAIN`, the domain whose Email Routing sends to the worker;
    - generate `MAIL_INBOUND_TOKEN` (random 32 bytes, hex);
    - print the worker variables to set: `PAISA_INBOUND_URL=<public URL>/api/mail/inbound`, plus the token as a secret, which is never echoed. Print the command that reads it from `.env` instead;
    - guide: `docs/selfhost/mail-cloudflare.md`.
  - **"No mail for now":** leave the mail keys empty.
  - **Remind** that mail needs `SECRETS_KEY`, which setup always generates. Verify it is set.
  - **Tests**, in non-interactive mode with `PAISA_MAIL=local|cloudflare|none` plus answers: the expected `.env` keys and profiles; a re-run keeps the token; the token never appears in output.
- **W6. Cloudflare Worker** `deploy/cloudflare-email-worker/` (`worker.js`, `wrangler.toml.example`, `README.md` pointing to the guide).
  - The `email(message, env, ctx)` handler reads `message.raw` with a size check against `env.MAX_BYTES`, default 26214400. It POSTs to `env.PAISA_INBOUND_URL` with headers `X-Paisa-Inbound-Token: env.PAISA_INBOUND_TOKEN`, `Content-Type: message/rfc822`, and `rcpt` = `message.to` as a query parameter.
  - On 404 it calls `message.setReject("No such user")`. On 413 it rejects as too large. On other non-2xx responses it throws, so Cloudflare retries or bounces. On 2xx it accepts.
  - No third-party imports.
- **W7. Guides** in `docs/selfhost/`; add each to `README.md`.
  - **`mail-local.md`:**
    - MX record, A record, port 25 (many home ISPs and some clouds block it; how to check with `nc -vz <host> 25` from outside);
    - optional real TLS cert via `MAIL_TLS_CERT`/`MAIL_TLS_KEY` under `/data`;
    - how to test with `swaks` or Python `smtplib`;
    - privacy notes: mail is sealed on arrival, the server reads it in memory to process it, and a reset locks old mail.
  - **`mail-cloudflare.md`:** Email Routing setup, catch-all to the Worker, deploy with `wrangler` or by pasting into the dashboard, setting the vars and secret, and testing. Note that Cloudflare sees mail in transit.
  - **`mail-forwarding.md`:** the Gmail and Outlook steps from W4 for users. The Connect page links here too.
- **W8. Tests and checks.**
  - Backend: tests for any API addition (e.g. `public_key` in the bundle).
  - The node crypto and MIME test script passes, and the pytest wrapper runs it.
  - `setup.sh` tests per W5.
  - `sh -n` and `dash -n` on `setup.sh`.
  - `docker compose config` with the mail profile.
  - `npm run build` is clean.
  - The full suite stays green.

## Out of scope

- Push notifications for new mail, search, threading, and replying or sending.
- Retention or expiry jobs.
- DKIM checks.
- Retrying failed mail tasks.

## Done when

- All W-rulings are implemented and tested, and the vector decrypts in Node with the JS module.
- `pytest -q` is green and the build is clean.
- Report the files changed, the test summary lines, and deviations with reasons.
