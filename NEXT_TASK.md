# NEXT_TASK.md — Phase 8.2: Income Categories

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first.

## Setup

Work in `.worktrees/phase-8-2` on branch `phase-8-2`, created from `main` with `git worktree add .worktrees/phase-8-2 -b phase-8-2 main`.

- **Backend:** venv as in earlier phases; `.venv/bin/pytest -q` against the standalone Postgres on `localhost:5432` (`paisa_test`). Other pytest runs may share that DB, so before every pytest invocation wait until `pgrep -f pytest` shows no other process.
- **Frontend:** `npm ci && npm run build`.
- **Docker:** do not touch Docker. No new dependencies.

## Problem

Income has no categories, so a salary credit is booked under `expenses/miscellaneous/other`.

**No schema change is needed.** A category's kind is its path root, `expenses` or `income`, and the UI already allows extra roots. Every spend figure is already expense-only (`_net_spend_stmt` filters `Transaction.type == "expense"`).

Three things are actually broken:
1. The seed creates only the `expenses` tree.
2. Nothing ties a component's category root to the transaction type.
3. The pickers offer every category regardless of type.

## Rulings

- **K1. Seed.**
  - New users get a second root `Income` (path `income`) with leaves `Salary`, `Interest`, `Refunds & Cashback`, `Other Income` (slugs `salary`, `interest`, `refunds-and-cashback`, `other-income`).
  - The seed stays idempotent, and `is_default` marks it the same way the expense tree is marked.
  - Update `test_categories_tags.py`: the count goes from 49 to 54 (1 root plus 4 leaves).
- **K2. Data migration for existing users.** An Alembic revision with data only, no DDL:
  - For every user, create the income root and any missing leaves. Skip any that already exist by path, because a user may have created an `Income` root themselves.
  - Re-point existing **income** transactions' components that sit on that user's `expenses/miscellaneous/other` to `income/other-income`. Income is never in spend aggregation, so no figure changes.
  - The downgrade reverses the re-pointing for exactly those components and deletes the seeded income categories only when they are unreferenced. Implement it, or document why it is a safe no-op.
  - Test the migration logic: either call the migration's data function against the test DB, or factor it into a service function that both the migration and a test use.
- **K3. Kind guard.**
  - Define `category_kind(path) = "income" if path == "income" or path.startswith("income/") else "expense"`. Other user-created roots count as expense.
  - In `transactions.service`, an `expense` transaction's components must all be of kind expense, and an `income` transaction's components must all be of kind income. A violation returns 422 (`TransactionValidationError`).
  - The guard applies on create, and on update whenever `type` or components change. Review `edit` and `create` go through it automatically.
  - Budgets: `category_ids` must all be expense kind (422 otherwise).
  - Category CRUD: moving a category across kinds (re-parenting from the `income` tree to the `expenses` tree or back) is 422 if any transaction references it or its subtree. Otherwise it is allowed.
  - The two roots cannot be deleted (existing rule).
- **K4. AI.**
  - Credits categorise among the `income/*` leaves; the `categorize_message` support for this already exists.
  - Debits categorise among expense leaves only. History, rules and two-stage groups must never return an income path for a debit, and vice versa.
  - The income fallback is `income/other-income`. If the user deleted it, use any income leaf. If the user has no income leaf at all, do not create a transaction and never bypass the K3 guard: complete the task as `unlinked` with the reason `no_income_category`, and add that reason's text to the review service and the UI.
  - Add simple rules for credits: `salary|sal cr|payroll` → `income/salary`; `interest|int\.? cr|int pd` → `income/interest`; `refund|cashback|reversal` → `income/refunds-and-cashback`. Use token boundaries, linear patterns, and the existing rule machinery.
- **K5. Frontend.**
  - Every category picker filters by the transaction type: the transaction form, review edit, review create, and anything else that assigns a category to a component. Switching Expense/Income in the form clears components whose category no longer fits.
  - The budget form shows only the expense tree.
  - The Categories page shows both trees as they are. Spend figures on the income tree can stay 0; label the income root's figures "income, not counted as spend" or hide them, whichever is simpler and clear.

## Tests

- K1: the seed counts.
- K2: migration creation is idempotent and an existing user `Income` root is respected; re-pointing touches only income transactions on the fallback; spend aggregates are unchanged before and after.
- K3: each guard direction on create, update and review edit; budgets; cross-kind moves.
- K4: a salary SMS/email goes to `income/salary` via a rule; a debit never gets an income path, and a credit never gets an expense path, with the mock LLM answering an out-of-kind path; `no_income_category`.
- The full suite passes; `npm run build` is clean.

## Constraints

- No DDL. Invariants 1–3 hold. No float money. User scoping everywhere.
- Do not touch `PROJECT_SUMMARY.md`, `docs/plan/**`, `PROJECT_STATE.md`, `NEXT_TASK.md`, `.claude/`, `.opencode/`, `opencode.json`.

## When Done

Run `git add -A` in the worktree. Do not commit. Report the files changed, the tests changed and why, and the summary lines.
