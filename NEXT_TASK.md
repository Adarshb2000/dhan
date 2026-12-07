# NEXT_TASK.md — Phase 7: AI Review Queue

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first.

## REJECTED — Round 1 Review Feedback (2026-12-07)

371 tests pass and the build is clean. Unstaged for one blocker. Fix everything below, test every backend item, and re-stage.

1. **Blocker: review discard ignores splits** (`review/service.py` `_change_status`).
   - **Repro A, settled split:** discard returns 200 while `DELETE` returns 409. The settlement transfer then stands against an expense that no longer counts.
   - **Repro B, unsettled split:** the Splits receivable survives for a discarded expense.
   - **Ruling:** discard returns 409 when the transaction has **any** split ("remove its splits before discarding"). This runs under the existing row lock. Tests cover both cases and assert that both balances are unchanged.
2. **Architect addition (a Phase 4 gap exposed by repro B): splits only count when their parent is confirmed.**
   - `accounts/service.py::_balance_stmt` split delta and `splits/service.py::summary()` join the parent transaction and count only `status = 'confirmed'`. A pending AI expense with a split must not move the Splits balance until it is approved, the same as the bank leg.
   - `POST /splits/{id}/settle` returns 409 when the parent transaction is not `confirmed`.
   - Tests: a split on a pending transaction gives Splits balance 0 and is excluded from the summary. After approval, the balance moves by the split amount. Settling a split on a pending parent returns 409. Existing Phase 4 tests must pass unchanged, since they use confirmed transactions.
3. **Should-fix: receipts whose matched transaction was deleted vanish** (`_classify`, `_potential_where`, `_unlinked_where`). Derive the state at read time:
   - **Condition:** a receipt task with `matched_transaction_id IS NULL`, no `unlinked_reason`, not linked, and a `parsed_result.merge` record present.
   - **Result:** it is `unlinked` with reason `target_deleted` ("The matched transaction was deleted."). Use the same predicate in count, pending and `_classify`, so create and dismiss accept it.
   - **Auto-merged tab:** entries whose target is gone show no Undo button.
   - Test this.
4. **Should-fix: review edit always re-sends components**, which breaks unmerge on a manually merged pending target.
   - **Frontend:** `ReviewEditForm` sends only changed fields, and omits `components` when they are unchanged.
   - **Backend:** `edit_transaction` also drops `components` when they equal the stored multiset of `(category_id, amount, description)`.
   - Test: manual merge, then a description-only edit with identical components, then unmerge returns 200.
5. **Nit:** optimistic rollback re-inserts only the failed item (functional update), not the whole snapshot.
6. **Nit:** the badge does not pulse on the first fetch, only on later increases.

## Setup

Phases 1–6 are committed on `main`. Work in `.worktrees/phase-7` on branch `phase-7` (from `main`). Backend: `cd backend && python3.12 -m venv .venv && .venv/bin/pip install -q -r requirements.txt -r requirements-dev.txt`, then `.venv/bin/pytest -q` against the standalone Postgres on `localhost:5432` (`paisa_test`). Do not start, stop or remove Docker containers. Frontend: `cd frontend && npm ci && npm run build`. No new Python or npm dependencies.

## Current Goal

Give the user one place to resolve everything the AI pipeline produced but did not finalise:
- approve, edit or discard pending transactions
- merge or dismiss potential receipt matches
- turn unlinked tasks into transactions
- undo auto-merges

This includes a receipt viewer and a pending-count badge. AI output quality is still out of scope. Every action here is plain, deterministic ledger code and must be exact.

## Required Reading

1. `PROJECT_STATE.md`, the whole file: the ledger rules for splits and settled-split locks, the AI pipeline contracts, and the Phase 6 merge contract.
2. `docs/plan/phase-7-ai-review.md`.
3. Existing `backend/app/ai/` (queue, service, transaction_matcher with `merge_receipt_into` / `unmerge_receipt` and the merge-record contract in `PROJECT_STATE.md` §6a, receipt file endpoint), plus `transactions/service.py`.

## Rulings

- **R1: The review queue has three item kinds.** `GET /review/pending` returns one list, newest first, of:
  - `transaction`: a `pending_review` transaction of the user. Include `ai_source`, `ai_confidence`, `low_confidence` (derived, `< 0.90`), components, account, the originating task id, and for receipts the receipt task id, so the viewer can load the file.
  - `potential_match`: a `completed` receipt task with `matched_transaction_id` set and `parsed_result.merge.merged == false`, not dismissed. Include the parsed receipt and a summary of the matched transaction.
  - `unlinked`: a `completed` task with `parsed_result.unlinked_reason` (Phase 5–6 values: `no_account_match`, `ambiguous_account_match`, `currency_mismatch`, `missing_amount`, `missing_type`, `no_account`, `pdf_locked`, `no_text`; Phase 7 adds `unmerged`; show each as a human-readable sentence), no `linked_transaction_id`, not dismissed. Include the reason and the parsed fields.
  - `failed` tasks are **not** review items. They stay visible through `GET /ai/tasks`.
- **R2: Endpoint namespaces.** The plan's single `/review/{id}/…` is ambiguous between transaction ids and task ids. Use explicit namespaces:
  - `POST /review/transactions/{id}/approve`: status becomes `confirmed`. Only allowed from `pending_review` (409 otherwise).
  - `POST /review/transactions/{id}/edit`: body is a `TransactionUpdate`. Apply it through `transactions.service.update_transaction` (all validation, split locks and currency rules apply), then confirm, **in one DB transaction**. A validation failure leaves the transaction pending and unchanged.
  - `POST /review/transactions/{id}/discard`: status becomes `discarded`. Only allowed from `pending_review`. Discarded transactions are excluded from balances and aggregations by the existing `status='confirmed'` filters. Verify this with tests; do not add new filters.
  - `POST /review/tasks/{id}/merge`: manual merge of a `potential_match` through `merge_receipt_into` with `auto=false`. Returns 409 if the target now carries splits, is no longer `pending_review`/`confirmed`, or is already merged with another receipt.
  - `POST /review/tasks/{id}/create`: body `{account_id, overrides?}`. Builds a transaction from the task's parsed result plus overrides through `create_transaction` with `status='confirmed'`, `ai_source` = the task type and `ai_task_id`. Links the task, clears nothing else, and works for `unlinked` and `potential_match` items. Leg, currency and category validation all apply (a 422 surfaces to the UI).
  - `POST /review/tasks/{id}/dismiss`: sets `parsed_result.dismissed = true` with a timestamp. No status change and no deletion.
  - `POST /review/tasks/{id}/unmerge`: works for tasks whose `parsed_result.merge.merged == true`, auto or manual. Calls `unmerge_receipt`, which restores the target's exact prior components and status. The task becomes `unlinked` with `unlinked_reason="unmerged"`, so it reappears in the queue and the user can `create` or `dismiss` it. Returns 409 if the target has since gained splits (its components are pinned), was deleted, or **changed status since the merge**. Phase 6's `unmerge_receipt` already enforces this through `parsed_result.merge.status_after`. Any review action that changes a merged target's status (approve or discard of a pending target) must update `status_after` in the same transaction, so a deliberate status change made through review does not block a later unmerge. Example: a target discarded after the merge must not come back to life with its old status. The plan says "separate previously auto-merged transactions". This is that operation; there is no second transaction to "separate" back into.
  - `GET /review/auto-merged?days=30`: receipt tasks with `merge.merged == true and merge.auto == true` within the window, each with its target transaction summary.
  - `GET /review/count`: `{pending: n}`, the number of R1 items. **One query per kind at most**, no N+1.
- **R3: Atomicity and concurrency.** Every review action runs in one DB transaction and locks the rows it mutates (`with_for_update()` on the task and/or transaction). Double-clicking approve, or merging while a worker finishes, must not double-apply. The second request sees the new state and gets a 409.
- **R4: Scoping.** Everything is scoped to `current_user`. Another user's transaction or task is a 404. A `merge` whose target belongs to another user is impossible by construction; test it anyway.
- **R5: JSONB mutation.** Mutating `parsed_result` must be persisted. Assign a new dict, or use `flag_modified`; in-place mutation of a JSONB dict is not tracked. Test that it persists across sessions.
- **R6: Module shape.** Add `app/review/{router,schemas,service}.py`, mounted in `main.py`. Review service functions call the existing transactions and AI services. No duplicated ledger logic, and no second insert path.

## Frontend

- `pages/Review.jsx` (route `/review`, repo naming convention) with two tabs, "Pending" and "Auto-merged". Components go in `components/review/{ReviewCard,ReviewEditForm,ReceiptViewer}.jsx` + `Review.css`.
- **ReviewCard** by kind:
  - all kinds: source badge (SMS/Email/Receipt), confidence with a colour band (≥0.97 green, 0.90–0.97 amber, <0.90 red and labelled "low confidence"), amount, date, merchant/description, account, categories
  - `transaction`: Approve, Edit, Discard
  - `potential_match`: "This may match an existing transaction" with the target's details; Merge, Create as new (account picker), Dismiss
  - `unlinked`: a human-readable reason; Create (account picker, prefilled fields), Dismiss
  - receipts: "View receipt"
- **ReviewEditForm**: inline edit of amount, date, description and account, component category reassignment, add/remove components, tags. Reuse the existing transaction form pieces and pickers; do not fork `TransactionForm`. Save calls `/edit`. Server 409/422 messages show inline.
- **ReceiptViewer**: side-by-side on desktop (≥768px), stacked on mobile.
  - Load the file through the existing axios client as a blob (the file endpoint needs the auth header) into an object URL. Revoke the URL on unmount.
  - Images: hand-rolled zoom (buttons + wheel/pinch via pointer events) and pan.
  - PDFs: `<iframe>`/`<object>` on the blob URL.
  - Parsed fields beside it; highlight a discrepancy when the receipt total ≠ the transaction total.
- **Auto-merged tab**: list with target and receipt summary, "Undo merge" calls `/unmerge` with a confirm step. Confirm with an in-app dialog, never `window.confirm`.
- **Badge**: `GET /review/count` on app load, after every review action and on window focus. Show it on the BottomNav **More** tab and on a new "Review" link in `More.jsx`. BottomNav stays at five tabs. The subtle pulse animation when the count increases respects `prefers-reduced-motion`.
- Skeleton and EmptyState on both tabs (Phase 4 components). Haptics on approve/merge success only. Optimistic removal is allowed only with rollback on error.
- API client: `frontend/src/api/review.js` on the existing `client.js`.

## Tests (backend)

1. Each item kind appears in `/review/pending` with the right fields. Dismissed and failed tasks don't appear. `/review/count` matches, and its query count is bounded (use `before_cursor_execute` counting, like `test_budgets.py`).
2. Approve: a pending AI expense moves the account balance and category aggregation only after approval. A second approve returns 409. Discard keeps balance and aggregation unchanged, and a later approve returns 409.
3. Edit: valid edit plus confirm is atomic. An invalid edit (category not a leaf, currency mismatch) returns 422 and the transaction stays pending and untouched.
4. Merge: the potential match merges, components sum to the target total, and aggregation reflects the receipt items. Merging a split-bearing target returns 409. A target already merged with another receipt returns 409.
5. Create from unlinked: the transaction is created confirmed and linked. A foreign `account_id` returns 404. A currency-mismatched account returns 422.
6. Unmerge, auto and manual: exact prior components and status are restored, the aggregation returns to its prior values, and the balance never changes. The task reappears as `unlinked`/`unmerged`. Unmerge after the target gained a split returns 409.
7. Concurrency: two concurrent approves or merges on the same item. Exactly one succeeds and the other returns 409 (two sessions, as in Phase 5's SKIP LOCKED tests).
8. Cross-user: every endpoint returns 404 for another user's ids.
9. Dismiss persists across sessions (R5).
10. All existing tests pass unchanged.

## Constraints

- No schema change or migration, and no new dependencies. Invariants 1–4 hold.
- No float money. Async DB only. User scoping everywhere.
- Review code calls the existing transaction and AI services. No raw component or transaction inserts outside `transactions.service` and the Phase 6 merge helpers.
- No Phase 8+ work (no dashboard charts, no PWA, no service worker).
- Do not touch `PROJECT_SUMMARY.md`, `docs/plan/**`, `PROJECT_STATE.md`, `NEXT_TASK.md`, `.claude/` or `.opencode/`.

## When Done

Run `git add -A` in `.worktrees/phase-7`. **Do not commit.**
