# Phase 23: Public page, access requests, password requests

## Why (owner)

A visitor who is not signed in sees only a login form. They should first see what Paisa is, with a way to sign in and a
way to ask for access. Admins handle the request in the app with as close to one click as possible, and send the reply
from their own mail app. Forgotten passwords work the same way. Server-sent email comes later.

## 23.1 Public page

- New public route `/welcome`: what Paisa is, its main features and how it treats data (self-hosted, AI runs locally).
  State only what PROJECT_SUMMARY.md and the README support. No invented numbers, quotes or testimonials.
- Buttons: "Sign in" (to `/login`) and "Interested? Request access" (opens the form).
- Someone not signed in who opens `/` or any protected route goes to `/welcome`. `/login` and `/register` stay directly
  reachable. A session that expires while in use still goes to `/login`. A signed-in user opening `/welcome` goes to `/`.
- Existing theme tokens only, light and dark, 390 and 1280 wide, `check:tokens` passes.

## 23.2 Requests

- Migration 0026 (`down_revision = '0025'`): `access_requests` with `id`, `kind` (`access` | `password_reset`), `email`,
  `name`, `message`, `identifier` (what was typed for a reset), `user_id` (matched account, nullable, FK ON DELETE
  CASCADE), `status` (`pending` | `done` | `dismissed`), `created_at`, `handled_at`, `handled_by` (FK ON DELETE SET NULL).
- Public `POST /auth/access-requests`: email (required, validated), name (required), message (optional, short).
- Public `POST /auth/password-requests`: one field, username or email. Linked as "Forgot password?" on `/login`.
- Both always give the same 202 and the same text, whether or not the account or an earlier request exists, so they do
  not reveal who has an account. A reset for an unknown account is not stored.
- Abuse limits: a per-IP limit through the existing limiter helpers (with keys of their own, never locking out logins);
  at most one pending request per email or account; a cap on all pending requests, because the per-IP limit is skipped
  when the client IP is hidden behind the Docker gateway. Field lengths are capped. Content is always shown as text.

## 23.3 Admin handling

- "Notification" is in-app: every active admin sees a badge with the pending count in the navigation and a dashboard
  notice that links to the Users page. Non-admins never see it and never call the endpoint. No push, no server email.
- The Users page gets a "Requests" section listing pending requests. Admin-only endpoints under the admin router.
- **Create account** (one click): the server derives a free, valid username from the email, creates a non-admin user
  with a generated temporary password and `must_change_password`, and marks the request done, in one transaction. Reuse
  the existing admin create-user service. If an account already has this email, refuse with a clear message.
- **Reset password** (one click): the same, through the existing admin reset service, for the matched account.
- Two admins acting at once: the request row is locked, the first wins, the second gets 409 and no second account.
- Afterwards the browser opens a `mailto:` link with recipient, subject and body filled in (site address, username,
  temporary password, "you will choose a new password at first sign-in"). The page also shows the message with "Open
  mail app" and "Copy message", for browsers that block or lack a mail app. All parts are URL-encoded, with CRLF
  line breaks; an address cannot add headers or recipients.
- The reset mail goes only to the address stored on the account, never to one typed in the request. If the account has
  no address, say so and offer only Copy.
- The temporary password is returned once, never stored in clear and never logged.
- **Dismiss** closes a request without any action.

## Owner decisions (2026-12-19)

- At most 10 requests of each kind wait at a time. Every request is deleted one week after it was made, handled or not
  (hourly in the ai-worker).
- Temporary passwords do not expire.
- A reset permanently locks the mail stored in the Inbox. Say so on the "Forgot password" form, on the request, and on
  the Users page reset panel.

## Tests

- Public endpoints: same answer for known and unknown, one pending per person, both limits, validation, logins unaffected.
- Admin endpoints: 403 for non-admins; create (username derivation, collisions, existing email); reset; dismiss;
  concurrent create gives one account; the temporary password signs in and forces a change.
- The reset result carries the stored address, not the typed one. The migration goes up and down.
- Playwright at 390 and 1280: redirects, both forms, badge and notice for admins only, Create shows the message and a
  correct `mailto:` link, Copy works, no overflow.

## Later

Server-sent email (SMTP out).
