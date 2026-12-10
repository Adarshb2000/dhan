# Phase 20: Sync data page, reset account, richer defaults

## Why

The owner made three requests on 2026-12-10:

- **Sync data page.** The Upload page mixes receipts with bank statements behind a mode switch, and it looks bad. All of the following should sit together on one page called **Sync data**, which is where old data is brought in:
  - bank and card statements
  - old mail (.mbox/.eml)
  - the connected mail address
  - investment holdings statements
- **Reset account.** A way to clear data and start over.
- **More defaults.** More default categories and tags, plus starter budgets.

Owner decisions:

- **Reset scope.** Reset clears *data only*: transactions, receipts, Review and Processing items, imports, holdings and budgets. It keeps:
  - the login
  - accounts
  - categories and tags
  - the mail address and mail settings
  - saved PDF passwords and other settings
- **Who gets the new defaults.** New users get them at signup. Existing users get the missing ones once, when they update. Anything a user renamed or deleted is never touched or re-added.
- **Starter budgets.** Monthly budgets come from the user's own spending: the average of the last 3 full months for each main group, rounded. A group with no spending gets no budget.
- **Where the page lives.**
  - Sync data is listed in More, next to Processing.
  - Upload keeps only receipts, plus one line: "Bank statements, old mail and holdings: Sync data".
  - The Portfolio page keeps its own import button, which opens the same flow.

## 20.1 Sync data page

- **Route.** `/sync`, with a "Sync data" entry in More and an icon.
- **Sections**, each with a short plain-words line on what it brings in and how far back it goes:
  1. **Bank and card statements.** This is the existing `StatementUpload` and its flow: account picker, CSV/Excel/PDF, password prompt, and preview to Review. The statement-mode branch moves out of `Upload.jsx`.
  2. **Old mail.** This is the existing ImportMail flow (.mbox/.eml). Either embed it here, or keep the page and link to it. Prefer embedding when the component is reusable. `ImportMail.jsx` stays reachable at its old route, which redirects to `/sync#mail`.
  3. **Mail forwarding.** Shows the user's paisa mail address with copy, plus the connect status from ConnectEmail. This is a short card that links to the full ConnectEmail page.
  4. **Holdings.** This is the existing investments `ImportModal` (holdings statement). Here it is a section, or a button that opens the modal. The Portfolio page keeps its button.
  5. **Recent imports.** The last 10 statement imports, mail imports and holdings imports, each with status, linked to the item (Processing, Review or Portfolio). Read from the endpoints that already exist; add a small aggregate endpoint only if the frontend would otherwise need more than 3 calls.
- **Upload.jsx** keeps only receipts (camera and file). The statement mode, its toggle and the statement CSS imports leave it.
- **Design.** Follow the app's existing components, tokens and spacing: cards, section titles, 44 px minimum targets. At 390 px there is no horizontal overflow. Each section is a card with a title, a one-line explanation and its primary action. Long flows such as the statement preview may open full width inside the card. Check dark mode if the app has it.

## 20.2 Reset account

- **Settings, "Danger zone": "Reset data".**
  - A modal lists exactly what goes and what stays.
  - The user must type their password, then type RESET.
  - The button is disabled until both are given.
- **Endpoint.** `POST /auth/reset-data` with `{password}`.
  - The password is checked the same way as on the change-credentials route.
  - It is rate-limited the same way as login.
  - It takes the per-user duplicate lock (`dup.lock_user`) first.
  - Everything is deleted in one DB transaction.
- **Deleted:**
  - transactions and their components and splits
  - transaction evidence
  - transfer suggestions and remembered pairs
  - duplicate pairs
  - receipts, with their stored files removed from disk after the commit (best effort; failures are logged)
  - AI tasks
  - Review items
  - statement imports and their stored files
  - mail import jobs and Inbox messages (the encrypted message bodies)
  - holdings snapshots and investment statements
  - budgets
  - fixed-deposit details (Phase 19.2's `fixed_deposits`) and the deposit accounts created from them, if 19.2 has landed when this merges
  - account balances reset: opening balances stay as the user entered them
- **Kept:**
  - the user, sessions and credentials
  - accounts (a user-created deposit account is kept)
  - categories, tags and merchant rules the user taught
  - the mail address, mail keys and settings
  - user secrets (PDF passwords, PAN)
  - the Splits system account
- **Worker safety.** Tasks that are queued or processing for the user are deleted. A worker that holds one must not crash, and must not write rows that point at deleted data. The worker re-checks that the task row exists under the lock before it writes. Test this.
- **Splits.** Splits shared with other users are a cross-user concern. Settled history that belongs to other people is not deleted. Delete the user's own split rows. Before deleting anything, list which tables involve other users.
- **After reset.** The UI returns to the Dashboard with a toast. The Dashboard shows the empty state.

## 20.3 More defaults

### Categories

New leaves under the existing groups, plus one new group. Keep the list modest: every leaf is offered to the 2B categorizer model, so its prompt grows with each one.

| Group | New leaves |
|---|---|
| Essentials | Fuel; Mobile & Internet; Household Help; Society Maintenance |
| Food & Dining | Cafes & Coffee; Office Meals |
| Lifestyle | Online Shopping; Salon & Spa |
| Travel | Cabs & Auto; Parking & Tolls |
| Financial | Credit Card Fees; Interest Paid |
| Family (new group) | Kids & School; Parents; Gifts for Family |

Notes:

- **Order In / Delivery** already exists under Food & Dining. Keep it.
- **Healthcare.** Check whether it is a leaf. If so, leave it alone; adding a "Health" group would need a move. Decide, and record the decision.

Keyword rules (`app/ai/merchant_rules.py` and the categorizer's known merchants) must map common merchants to the new leaves:

| Merchants | Leaf |
|---|---|
| Uber, Ola, Rapido, Namma Yatri | Cabs & Auto (move them from Transportation if they map there today) |
| Starbucks, Third Wave, Blue Tokai, Chaayos, CCD | Cafes & Coffee |
| HP / Indian Oil / Bharat Petroleum / Shell pumps | Fuel |
| Jio, Airtel, Vi, ACT, BSNL | Mobile & Internet |
| FASTag | Parking & Tolls |

Existing transactions are not re-categorised.

### Tags

New tags: family, friends, office, festival, medical, online, cash, trip, subscription, weekend. Skip any tag name a user already has, case-insensitively.

### Existing users

- A one-time data migration (0013 or the next free number) adds the missing default categories and tags to every user.
- A category is "missing" when no category with that path exists for the user, AND the user never had it.
- To know a deleted default, record which default paths were seeded: a `user_defaults_applied` table or a per-user marker of the defaults version. With no record, assume the user had every default category that existed in Phase 1–19, and add only the new Phase 20 ones. A renamed category keeps its path, so it is not re-added. A deleted Phase 20 category is never re-added, because the version marker is set once.

### Starter budgets

- **Service.** `budgets.suggest(user)` returns, for each level-1 expense group with spending, the monthly average over the last 3 full IST months, rounded up to the nearest ₹500.
  - Confirmed transactions only.
  - Excludes transfers, casino and splits that others owe.
- **Budgets page.** A "Set budgets from my spending" button shows the suggestions with checkboxes and creates the ones the user picks. A group that already has a budget is shown and unchecked.
- **Existing users.** On first open of the Budgets page after the update, budgets are created automatically for groups that have no budget, only if the user has no budgets at all. Use a one-time per-user marker. This follows the owner's choice. A toast says "Budgets set from your last 3 months. Edit any of them."
- **New users** have no spending, so no budgets are created. The Budgets page shows the button. It is disabled until there is at least one month of data.

## Tests

- **Sync data.**
  - The route renders all sections.
  - Upload has no statement mode.
  - Old routes redirect.
  - Playwright at 390 px, using the mocked API, for both Upload and Sync data.
- **Reset.**
  - A wrong password returns 403 and deletes nothing.
  - The right password deletes every listed table for this user only. Another user's data is untouched.
  - The files are gone from disk.
  - A task claimed by a worker during the reset does not crash and writes nothing.
  - Kept items are still there.
  - The second reset is a no-op.
- **Defaults.**
  - Signup creates the new leaves and tags.
  - The migration adds them to existing users.
  - A user who deleted "Fuel" after the migration does not get it back on re-run.
  - A user's own tag "Family" blocks the default "family".
  - The keyword rules map Uber, Starbucks, Jio and FASTag.
- **Budgets.**
  - The suggestion math is checked on fixed data: rounding, the 3 full months, the exclusions.
  - Auto-creation happens once.
  - It never happens for a user with any budget.
  - It never overwrites an existing budget.

## Release

Phase 20 is not part of v1.7.0. That tag covers Phase 19 only and has been approved. Ask the owner before tagging Phase 20, as v1.8.0.
