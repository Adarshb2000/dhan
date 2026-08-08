# Phase 2: Accounts & Transactions

> Context needed: `00-architecture.md`, `01-database-schema.md`. Builds on Phase 1 (auth, models, app shell must exist).

**Goal**: Full CRUD for accounts and transactions. Can add money, track balances, filter transactions.

## Backend

1. **Accounts CRUD** — `app/accounts/`:
   - `POST /accounts` — create account (name, type, currency, last_four, bank_name, opening_balance, icon)
   - `GET /accounts` — list all accounts, each with balance from the compute-on-read query (see `00-architecture.md`)
   - `GET /accounts/{id}` — account detail with recent transactions
   - `PUT /accounts/{id}` — update account
   - `DELETE /accounts/{id}` — soft delete (`is_active=false`)
   - `service.py` exposes `get_account_balance(account_id)` — the single source of truth every other module (dashboard, budgets, casino in V2) calls instead of re-deriving balance itself

2. **Transactions CRUD** — `app/transactions/`:
   - `POST /transactions` — create transaction with components
     - Validate: components sum = total_amount
     - Validate: category_ids are leaf nodes belonging to user
     - No balance write needed — it's computed on read
   - `GET /transactions` — list with filtering
   - `GET /transactions/{id}` — detail with components (gross amounts), tags, splits
   - `PUT /transactions/{id}` — update
   - `DELETE /transactions/{id}` — delete

3. **Filters** — `app/transactions/filters.py`:
   - `date_from`, `date_to` — date range
   - `amount_min`, `amount_max` — amount range
   - `account_id` — specific account
   - `category_id` — specific category (includes children via `path LIKE`)
   - `type` — expense/income/transfer
   - `status` — confirmed/pending_review
   - `search` — free text on description + notes (PostgreSQL `ILIKE`)
   - `tag_ids` — filter by tags
   - Pagination: `page`, `per_page`, sortable by date/amount

4. **Transfers** — within transactions CRUD:
   - type=transfer: `source_account_id` and `destination_account_id` both required
   - No components needed

## Frontend

5. **Accounts Page** — `AccountsPage.jsx`:
   - Grid of `AccountCard` components showing name, type icon, balance, last 4 digits
   - Floating "+" button to add account
   - `AccountForm` modal — all fields with currency selector
   - Color-coded by account type

6. **Account Detail Page** — `AccountDetailPage.jsx`:
   - Account summary header (balance, type, bank)
   - Transaction list filtered to this account
   - Edit account button

7. **Transactions Page** — `TransactionsPage.jsx`:
   - `TransactionList` — grouped by date, each showing amount, description, category badge, account
   - `TransactionFilters` — expandable filter panel (basic: date range, advanced: everything else)
   - `SearchBar` at the top — free text filter with debounce
   - Floating "+" button

8. **Transaction Form** — `TransactionForm.jsx`:
   - Step 1: Amount, description, date, account, type (expense/income/transfer)
   - Step 2: Break into components (optional — default is single component)
   - `ComponentEditor` — add/remove line items, each with amount + category picker + description
   - Category picker: tree-based selector showing the hierarchy
   - Step 3: Tags (optional), Notes (optional)
   - If transfer: show destination account picker instead of categories

9. **Transaction Detail Page** — `TransactionDetailPage.jsx`:
   - Full details, components breakdown (gross amounts), tags, split info
   - Edit/delete actions

## Deliverable

- Full account management with balances always computed correctly (no cache to drift)
- Create/edit/delete transactions with components
- Advanced filtering and search
- Transfers between accounts
