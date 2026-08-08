# Database Schema — Reference Doc

> Read this alongside `00-architecture.md` before working on any phase that touches data.

## Entity Relationship Overview

```mermaid
erDiagram
    USERS ||--o{ ACCOUNTS : has
    USERS ||--o{ CATEGORIES : has
    USERS ||--o{ TAGS : has
    USERS ||--o{ BUDGETS : has
    USERS ||--o{ AI_TASKS : has
    USERS ||--o{ CASINO_SESSIONS : has

    ACCOUNTS ||--o{ TRANSACTIONS : "source"
    ACCOUNTS ||--o{ TRANSACTIONS : "destination"

    TRANSACTIONS ||--o{ TRANSACTION_COMPONENTS : contains
    TRANSACTIONS ||--o{ TRANSACTION_TAGS : tagged
    TRANSACTIONS ||--o{ SPLITS : split

    CATEGORIES ||--o{ TRANSACTION_COMPONENTS : categorizes
    CATEGORIES ||--o{ BUDGET_CATEGORIES : tracked_by
    CATEGORIES ||--o{ CATEGORIES : parent_of

    TAGS ||--o{ TRANSACTION_TAGS : applied
    BUDGETS ||--o{ BUDGET_CATEGORIES : tracks

    TRANSACTION_COMPONENTS ||--o{ SPLITS : split

    AI_TASKS ||--o| RECEIPTS : has_receipt
    AI_TASKS ||--o| TRANSACTIONS : creates

    CASINO_SESSIONS ||--o{ CASINO_BETS : contains
    CASINO_BETS ||--o| TRANSACTIONS : "settles into"
```

## Table Definitions

### `users`

| Column           | Type         | Notes                                                        |
| ---------------- | ------------ | -------------------------------------------------------------|
| id               | UUID         | PK                                                            |
| email            | VARCHAR(255) | Unique                                                        |
| password_hash    | VARCHAR(255) | bcrypt — the user's login password                            |
| name             | VARCHAR(100) | Also used to guess passwords on locked bank-statement PDFs     |
| date_of_birth    | DATE         | Also used to guess passwords on locked bank-statement PDFs     |
| default_currency | VARCHAR(3)   | e.g., INR, USD                                                 |
| created_at       | TIMESTAMP    |                                                                |

> Naming note: `name`/`date_of_birth` are used to *guess the password protecting an uploaded receipt PDF* (a common pattern for Indian bank e-statements), not to infer the user's own login password. Keep this distinction clear in code comments — the original plan's wording ("for AI password inference") was easy to misread.

### `accounts`

| Column           | Type          | Notes                                             |
| ---------------- | ------------- | -------------------------------------------------- |
| id               | UUID          | PK                                                  |
| user_id          | UUID          | FK → users                                          |
| name             | VARCHAR(100)  | e.g., "HDFC Savings"                                |
| type             | ENUM          | `bank`, `credit_card`, `wallet`, `cash`, `splits`   |
| currency         | VARCHAR(3)    | INR, USD, etc.                                      |
| last_four_digits | VARCHAR(4)    | For SMS/email matching                              |
| bank_name        | VARCHAR(100)  | Optional                                            |
| opening_balance  | DECIMAL(15,2) | Set on creation                                     |
| icon             | VARCHAR(50)   | Emoji or icon name                                  |
| is_active        | BOOLEAN       | Soft delete                                         |
| created_at       | TIMESTAMP     |                                                      |

> **No `current_balance` column.** Balance is always computed on read — see `00-architecture.md`, "Account balances are computed, never cached."
>
> Every user gets an auto-created **"Splits"** account (type=`splits`) on registration, tracking money owed to/from friends. It cannot be deleted.
>
> V2: a `savings` account (or a designation on an existing `bank` account as "the" savings account) is what the casino module reads/writes — finalize this designation in Phase 9.

### `categories`

| Column                | Type          | Notes                                          |
| --------------------- | ------------- | ------------------------------------------------ |
| id                    | UUID          | PK                                               |
| user_id               | UUID          | FK → users                                       |
| name                  | VARCHAR(100)  |                                                   |
| parent_id             | UUID          | FK → categories (nullable for root)               |
| path                  | VARCHAR(500)  | Materialized path: `expenses/essentials/groceries`|
| level                 | INT           | Depth in tree (0 = root)                          |
| sort_order            | INT           | Sibling ordering                                  |
| spending_limit        | DECIMAL(15,2) | Nullable — for color indicators                   |
| spending_limit_period | ENUM          | `monthly`, `weekly`, `yearly` (nullable)           |
| is_leaf               | BOOLEAN       | Can receive transaction components                |
| is_default            | BOOLEAN       | Part of default tree                              |
| created_at            | TIMESTAMP     |                                                    |

> Materialized path enables efficient ancestor/descendant queries via `path LIKE 'expenses/essentials/%'`. Cascading totals are computed on query (never stored), and — per the fix in `00-architecture.md` — computed from the `component_net_amounts` view, not raw `transaction_components`.

### `transactions`

| Column                 | Type          | Notes                                                |
| ---------------------- | ------------- | ------------------------------------------------------|
| id                     | UUID          | PK                                                     |
| user_id                | UUID          | FK → users                                             |
| date                   | TIMESTAMP     | When the transaction occurred                          |
| description            | VARCHAR(500)  |                                                        |
| total_amount           | DECIMAL(15,2) | Always positive                                        |
| currency               | VARCHAR(3)    |                                                        |
| exchange_rate          | DECIMAL(12,6) | To user's default currency (1.0 if same)                |
| type                   | ENUM          | `expense`, `income`, `transfer`, `casino_bet` (V2)      |
| source_account_id      | UUID          | FK → accounts (money leaves)                            |
| destination_account_id | UUID          | FK → accounts (money enters, nullable for expenses)      |
| status                 | ENUM          | `confirmed`, `pending_review`, `discarded`               |
| ai_source              | ENUM          | `manual`, `sms`, `email`, `receipt`, `casino` (V2)       |
| ai_confidence          | DECIMAL(3,2)  | 0.00–1.00, nullable                                     |
| ai_task_id             | UUID          | FK → ai_tasks, nullable                                 |
| notes                  | TEXT          |                                                        |
| created_at             | TIMESTAMP     |                                                        |
| updated_at             | TIMESTAMP     |                                                        |

> **Double-entry, simplified**:
> - **Expense**: `source_account_id` = bank account, `destination_account_id` = NULL. Components map to categories.
> - **Income**: `source_account_id` = NULL, `destination_account_id` = bank account.
> - **Transfer**: Both accounts set. No components needed.
> - Balance = `opening_balance + SUM(incoming, confirmed) - SUM(outgoing, confirmed)`, computed on read (see architecture doc).

### `transaction_components`

| Column         | Type          | Notes                       |
| -------------- | ------------- | ----------------------------|
| id             | UUID          | PK                           |
| transaction_id | UUID          | FK → transactions            |
| category_id    | UUID          | FK → categories (leaf node)  |
| amount         | DECIMAL(15,2) | Gross amount                 |
| description    | VARCHAR(255)  | e.g., "Rice 5kg"              |

> SUM of all component amounts for a transaction must equal `total_amount` (enforced at API level). If not broken down, a single component covers the full amount. For spend aggregation, read `component_net_amounts` (below), not this table directly.

### `component_net_amounts` (view, not a table)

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

Used by: category tree aggregation, budget progress, dashboard spending totals, casino leisure-budget cap (V2).

### `tags`

| Column     | Type        | Notes                        |
| ---------- | ----------- | ----------------------------- |
| id         | UUID        | PK                            |
| user_id    | UUID        | FK → users                    |
| name       | VARCHAR(50) | e.g., "vacation", "birthday"   |
| color      | VARCHAR(7)  | Hex color, e.g., "#FF6B6B"     |
| created_at | TIMESTAMP   |                               |

### `transaction_tags`

| Column         | Type | Notes             |
| -------------- | ---- | ------------------ |
| transaction_id | UUID | FK → transactions   |
| tag_id         | UUID | FK → tags           |
|                |      | Composite PK        |

### `budgets`

| Column      | Type          | Notes                                                                          |
| ----------- | ------------- | --------------------------------------------------------------------------------|
| id          | UUID          | PK                                                                              |
| user_id     | UUID          | FK → users                                                                       |
| name        | VARCHAR(100)  | e.g., "All Food Spending"                                                        |
| amount      | DECIMAL(15,2) | Budget limit                                                                    |
| period_type | ENUM          | `daily`, `weekly`, `biweekly`, `monthly`, `quarterly`, `half_yearly`, `yearly`     |
| start_date  | DATE          | Anchor date for period calculation                                                |
| is_active   | BOOLEAN       |                                                                                  |
| created_at  | TIMESTAMP     |                                                                                  |

### `budget_categories`

| Column      | Type | Notes                        |
| ----------- | ---- | -----------------------------|
| budget_id   | UUID | FK → budgets                  |
| category_id | UUID | FK → categories (leaf nodes)  |
|             |      | Composite PK                  |

### `splits`

| Column         | Type          | Notes                                  |
| -------------- | ------------- | ------------------------------------------|
| id             | UUID          | PK                                        |
| transaction_id | UUID          | FK → transactions                          |
| component_id   | UUID          | FK → transaction_components (nullable)     |
| person_name    | VARCHAR(100)  | Who owes / is owed                         |
| amount         | DECIMAL(15,2) |                                            |
| type           | ENUM          | `owed_to_me`, `i_owe`                       |
| is_settled     | BOOLEAN       |                                            |
| settled_date   | DATE          | Nullable                                   |
| notes          | VARCHAR(255)  |                                            |

> `owed_to_me` splits net against category/budget/dashboard totals via `component_net_amounts` regardless of settlement status (see architecture doc). `i_owe` splits only affect the Splits account balance in V1.

### `ai_tasks`

| Column                 | Type         | Notes                                              |
| ---------------------- | ------------ | -----------------------------------------------------|
| id                     | UUID         | PK                                                    |
| user_id                | UUID         | FK → users                                            |
| type                   | ENUM         | `sms`, `email`, `receipt`                              |
| raw_input              | TEXT         | SMS body / email body                                  |
| parsed_result          | JSONB        | Structured extraction result                            |
| status                 | ENUM         | `queued`, `processing`, `completed`, `failed`            |
| confidence             | DECIMAL(3,2) | Overall confidence                                       |
| linked_transaction_id  | UUID         | FK → transactions (nullable)                            |
| matched_transaction_id | UUID         | FK → transactions (nullable, for receipt matching)        |
| error_message          | TEXT         |                                                        |
| claimed_by             | VARCHAR(100) | Worker instance id, for `FOR UPDATE SKIP LOCKED` safety   |
| created_at             | TIMESTAMP    |                                                        |
| processed_at           | TIMESTAMP    |                                                        |

> This table **is** the queue between `backend` and `ai-worker` — see architecture doc.

### `receipts`

| Column                | Type         | Notes                 |
| --------------------- | ------------ | ------------------------|
| id                    | UUID         | PK                      |
| ai_task_id            | UUID         | FK → ai_tasks            |
| file_path             | VARCHAR(500) | Path in shared volume    |
| file_type             | ENUM         | `pdf`, `image`            |
| original_filename     | VARCHAR(255) |                         |
| ocr_text              | TEXT         | Raw OCR output           |
| is_password_protected | BOOLEAN      |                         |
| password_used         | VARCHAR(100) | Nullable — see note      |

> `password_used` is stored in plaintext. Low sensitivity since it's derived from the user's own name/DOB rather than a real secret, but flagged here so it's a deliberate choice, not an oversight.

### `currency_rates`

| Column          | Type          | Notes                          |
| --------------- | ------------- | --------------------------------|
| id              | SERIAL        | PK                              |
| base_currency   | VARCHAR(3)    |                                 |
| target_currency | VARCHAR(3)    |                                 |
| rate            | DECIMAL(12,6) |                                 |
| fetched_at      | TIMESTAMP     |                                 |
|                 |               | Unique on (base, target, date)  |

---

## V2 Tables (Casino — see `phases/phase-9-casino.md`)

### `casino_sessions`

| Column       | Type      | Notes                                    |
| ------------ | --------- | -------------------------------------------|
| id           | UUID      | PK                                         |
| user_id      | UUID      | FK → users                                  |
| month        | DATE      | First-of-month anchor for the cap/floor      |
| leisure_cap_snapshot | DECIMAL(15,2) | Leisure budget remaining at session start |
| winnings_cap | DECIMAL(15,2) | Max this session/month can win, computed from savings cap rule |
| total_wagered | DECIMAL(15,2) | Running total this month                    |
| total_won_lost | DECIMAL(15,2) | Net running total this month                |
| created_at   | TIMESTAMP |                                             |

### `casino_bets`

| Column       | Type          | Notes                                    |
| ------------ | ------------- | -------------------------------------------|
| id           | UUID          | PK                                          |
| session_id   | UUID          | FK → casino_sessions                         |
| game         | ENUM          | `blackjack`, `roulette`                       |
| stake        | DECIMAL(15,2) | Drawn from leisure budget                     |
| outcome      | ENUM          | `win`, `loss`, `push`                          |
| payout       | DECIMAL(15,2) | Amount won (0 if loss)                          |
| settled_transaction_id | UUID | FK → transactions (the resulting savings debit/credit) |
| created_at   | TIMESTAMP     |                                             |

> Every settled bet creates exactly one `transactions` row (`type='casino_bet'`) moving money into or out of the Savings account, so it shows up in the ledger like anything else. Details in Phase 9.
