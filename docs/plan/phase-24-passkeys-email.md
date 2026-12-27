# Phase 24: server email and passkeys

Two parts, built in order: 24.1 then 24.2. Both touch sign-in, so they are never built in parallel.

## Owner decisions (2026-12-27)

- Paisa sends three kinds of email: access approved, password reset, new sign-in alert. Admins are not emailed about new requests: the in-app notice stays the only one.
- No password, temporary or not, ever goes in an email. The relay hands every message to Resend, which can read it. Email carries a link instead.
- A set-password link works once, for 24 hours. When it lapses, the admin sends a new one.
- Passkeys belong to the domain set in `WEBAUTHN_RP_ID`. On the owner's server that is `232774.xyz`, so one passkey works on every subdomain. The default is the host of `PUBLIC_URL`, so other installs work without setting it.
- A passkey signs in and also unlocks the Inbox where the authenticator supports the WebAuthn PRF extension. The password stays as the fallback and for recovery.
- The notch fix shipped alone as v1.10.19.

## Settings (both parts)

New fields in `backend/app/config.py`, documented in `.env.example` and `docs/selfhost/README.md`:

| Variable | Default | Meaning |
|---|---|---|
| `PUBLIC_URL` | `""` | The address users open, e.g. `https://paisa.232774.xyz`. No trailing slash. Needed for links in email and for passkeys. |
| `SMTP_HOST` | `""` | Empty means email is off. Everything then behaves as today. |
| `SMTP_PORT` | `587` | |
| `SMTP_USER`, `SMTP_PASSWORD` | `""` | Login. Empty user means no login. |
| `SMTP_FROM` | `""` | e.g. `Paisa <paisa@232774.xyz>`. Required when `SMTP_HOST` is set. |
| `SMTP_SECURITY` | `starttls` | `none`, `starttls` or `tls`. |
| `SMTP_VERIFY_CERT` | `true` | `false` for a relay with a self-signed certificate on the same machine (the owner's `mail-relay`). |
| `WEBAUTHN_RP_ID` | host of `PUBLIC_URL` | Must be that host or a parent domain of it. |

- `GET /auth/config` gains `email_enabled` (SMTP_HOST and SMTP_FROM and PUBLIC_URL all set) and `passkeys_enabled` (PUBLIC_URL set and starts with `https://`, or is `http://localhost...` for development).
- Never log or return `SMTP_PASSWORD`. `setup.sh` gains optional prompts for these, skipped by default. `install.sh` passes them through to the backend and worker like the other settings.
- Compose: nothing owner-specific goes in the repo. Joining the `mail-relay` network is done on the owner's server in a `docker-compose.override.yml`, after release.

## 24.1 Server email

### Sending

- New module `backend/app/email/` (`sender.py`, `templates.py`). Use stdlib `smtplib` inside `asyncio.to_thread`, a 20-second timeout, `email.message.EmailMessage` with a plain-text part and a simple HTML part. No new dependency.
- `send(to, subject, text, html) -> None` raises `EmailFailed` (message without server secrets). Callers decide what a failure means.
- Each message gets a `Message-ID` on `SMTP_FROM`'s domain and `Auto-Submitted: auto-generated`.
- Email text names no amounts, accounts, transactions or mail content: only the user's name, the app link and what happened.

### Set-password links

- New table `password_links` (migration 0027, down_revision `0026`): `id`, `user_id` (FK, cascade), `token_hash` (SHA-256 of a 32-byte random token, unique), `purpose` (`welcome` or `reset`), `created_by` (admin id, nullable), `created_at`, `expires_at` (created + 24 h), `used_at`.
- Creating a link deletes the user's earlier unused links. Only the hash is stored. The URL is `{PUBLIC_URL}/set-password#{token}`: in the fragment, so it is not sent to the server in the request line or kept in proxy logs.
- `POST /auth/password-links/check {token}` gives `{purpose, username, name}` or 410 "This link has expired or was already used". Rate-limited like login.
- `POST /auth/password-links/use {token, new_password}`: checks the token and the password rules, then calls the one password-setting function (`set_password` in auth/service.py) without `old_password`, so a **new** mail key is made. For `reset` that locks the stored mail, as a reset does today; for `welcome` there is no mail yet. Sets `must_change_password=false`, marks the link used, returns a token like `/auth/login` so the person is signed in.
- Old links: the hourly worker job that deletes old requests also deletes links used or expired more than 7 days ago.

### Approvals with email on

- `create-account` and `reset-password` on a request, and the admin reset on a user, take `{"send_email": bool}`. When email is enabled and the account has an email address, the admin UI defaults to sending.
  - Sending: the account gets an unusable random password (as now, never shown), `must_change_password=true`, and a link is created and emailed. The response says `emailed: true` and gives no password.
  - If sending fails, nothing about the account rolls back. The response says `emailed: false` with the reason, and the admin sees "The email could not be sent" with two choices: Try again (new link, sends again) or Copy the link (and the existing open-mail-app handoff, with the link instead of a password).
  - Not sending: today's temporary-password flow, unchanged.
- The admin row for a pending link shows "Link sent, works until <time>" and a Send again button. Send again creates a new link, which cancels the old one.
- Email text, welcome: who invited them (the admin's name), the link, "works once, for 24 hours", and their username. Reset: the link, the same limits, and the warning that a reset permanently locks the mail already stored in their Inbox.
- The set-password page (`/set-password`, public route): reads the token from the fragment, calls check, shows name and username, the two password fields with the usual rules, and for `reset` the existing stored-mail warning. An expired link shows "Ask your admin for a new link" and a link to the public page's password request.

### New sign-in alert

- Each browser keeps a random device id in localStorage (`paisa-device`), sent as `device_id` with every sign-in (password, passkey, set-password link).
- New table `known_devices` (same migration): `user_id`, `device_hash` (SHA-256 of user id and device id), `first_seen`, `last_seen`, `user_agent` (trimmed to 200 characters). Unique on (user_id, device_hash).
- A sign-in from a device the user has not used before, by a user with an email address, when email is on, sends "New sign-in to Paisa": time in IST, the browser and system read from the user agent (e.g. "Safari on iPhone"), and "If this was not you, change your password in Settings and ask your admin to sign out every device." No IP address. Never for a user's very first device, and never on the set-password link sign-in (the user just asked for it).
- The alert is sent after the response, in the background. A failure is logged at warning level with no address or secrets, never shown to the user.
- At most one alert per user per 10 minutes, so a burst of new devices sends one.

### Tests (24.1)

- A fake SMTP server in the tests (`aiosmtpd` is not wanted: use a small `smtpd`-free stub that patches `smtplib.SMTP`), covering: email off means no change in behaviour; approval with send gives no password and one message with a working link; a link works once; an expired link gives 410; send failure keeps the account and returns `emailed: false`; Send again cancels the earlier link; the reset link makes a new mail key; the message text contains no password and no amounts.
- New-device alert: first device never alerts, second device alerts, the same device again does not, the 10-minute limit.
- One Playwright script `frontend/scripts/e2e-email-links.py`: admin approves with email on (fake SMTP), the link from the captured message opens `/set-password`, the person sets a password and lands signed in, and the used link then shows the expired page.

## 24.2 Passkeys

### Sign-in

- Server library: `webauthn` (py_webauthn, Duo Labs), pinned. Browser: the native `navigator.credentials` API with small base64url helpers. No browser library.
- New table `passkeys` (migration 0028, down_revision `0027`): `id`, `user_id` (FK, cascade), `credential_id` (bytes, unique), `public_key` (bytes), `sign_count`, `transports`, `name` (user-editable, default from the user agent, e.g. "iPhone"), `created_at`, `last_used_at`, `prf_salt` (32 random bytes, or null), `mail_key_id` and `mail_key_wrapped` (the user's mail private key wrapped by this passkey's PRF output, or null).
- Challenges: kept server-side for 5 minutes, single use, in a small table or the existing rate-limit store (implementer's choice, must survive across the two workers).
- Endpoints:
  - `POST /auth/passkeys/register/options` and `/register/verify`: signed in, and the user re-enters their password first (the password is needed anyway to unwrap the mail key for PRF). Resident key required, user verification required.
  - `POST /auth/passkeys/login/options` (no username: discoverable credentials) and `/login/verify`: returns the same token as `/auth/login`, plus `must_change_password` and the passkey's `prf_salt`, `mail_key_id` and `mail_key_wrapped`. Rate-limited like login. A disabled user cannot sign in, as with the password.
  - `GET /auth/passkeys`, `PATCH /auth/passkeys/{id}` (rename), `DELETE /auth/passkeys/{id}` (needs the password).
- Sign count: refuse an assertion whose count went backwards while non-zero (a cloned authenticator).
- Login page: a "Sign in with a passkey" button above the password form when `passkeys_enabled`, and conditional UI (autofill) on the username field where the browser supports it.
- An admin reset and a set-password link sign-in delete nothing: passkeys keep signing in. Changing the password keeps them too.
- Adding a passkey sends the new-sign-in-style email "A passkey was added to your Paisa account" when email is on.

### Inbox unlock with PRF

- Enrolment, in the browser: after the user re-enters their password, the browser unwraps the mail private key as extractable PKCS#8, this one time only, and requests PRF with the passkey's `prf_salt` during registration (or in an immediate assertion when the authenticator gives no PRF result at creation). From the 32-byte PRF output it derives `KEK = HKDF-SHA256(prf, salt=prf_salt, info="paisa-passkey-mail-v1")`, encrypts the PKCS#8 with AES-GCM (AAD = the passkey key prefix plus the key id, as the password wrap does), and sends `mail_key_wrapped` with `mail_key_id`. The extractable copy is dropped immediately. The server never sees the PRF output or the private key.
- The format is defined once in `frontend/src/crypto/mailCrypto.js` and described in the module docstring of `backend/app/mail/crypto.py`. The server only stores and returns the bytes.
- Passkey sign-in: the browser asks for PRF in the same assertion, unwraps the mail key from `mail_key_wrapped` as **non-extractable** and stores it through `keyStore.js` exactly as the password path does.
- When it cannot unlock: no PRF support, or `mail_key_id` no longer matches the user's key (after an admin reset made a new key). The user is signed in; the Inbox asks for the password once, as `MailKeyGate` does now. After that password unlock, if the user signed in with a passkey that supports PRF, the browser re-wraps for that passkey silently on the next passkey sign-in, which is when the PRF output is available. A stale wrap is replaced or cleared, never used.
- Settings, Security section: list of passkeys (name, created, last used, "Opens your Inbox" or "Sign-in only"), Add a passkey, Rename, Remove.

### Tests (24.2)

- Backend with a software authenticator (generate EC2 P-256 keys in the test and build attestation and assertion objects; py_webauthn's own test helpers where they fit): register, sign in, the counter rule, a disabled user, an expired or reused challenge, the wrong RP ID or origin, rename and delete, delete needs the password, the stored wrap is returned at sign-in and cleared when the user's mail key changes.
- Browser: Playwright's Chromium with a CDP virtual authenticator (`WebAuthn.addVirtualAuthenticator`, ctap2, resident key, user verification, and PRF where this Chromium supports it). Add a passkey in Settings, sign out, sign in with it, and open a stored mail without typing the password. If the virtual authenticator has no PRF, test the "Sign-in only" path and say so in the report.

## Owner's server after release (architect, with the owner's approval)

1. `ssh hls '~/docker-containers/mail-relay/add-app.sh paisa'`.
2. A `docker-compose.override.yml` beside Paisa's compose file that puts the backend and worker on the `mail-relay` network (keeping `default`) and loads `~/docker-containers/mail-relay/apps/paisa.env`, with the variables renamed where needed. `SMTP_SECURITY=starttls`, `SMTP_VERIFY_CERT=false`, `SMTP_FROM=Paisa <paisa@232774.xyz>`.
3. `PUBLIC_URL` and `WEBAUTHN_RP_ID=232774.xyz` in Paisa's `.env`.
4. Test with `delivered@resend.dev`, and read `status=sent` in the relay's log.
