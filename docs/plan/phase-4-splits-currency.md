# Phase 4: Splits, Multi-Currency & Transfers Polish

> Context needed: `00-architecture.md`, `01-database-schema.md`. Builds on Phases 2-3 (transactions, components, categories must exist).

**Goal**: Split tracking on transactions, multi-currency support, UI polish for transfers.

## Backend

1. **Splits** — `app/splits/`:
   - `POST /transactions/{id}/splits` — add split (person_name, amount, type, component_id optional)
   - `GET /splits/summary` — net balance per person across all unsettled splits
   - `POST /splits/{id}/settle` — mark as settled
   - `DELETE /splits/{id}` — remove split
   - Splits affect the Splits account balance (`owed_to_me` = credit, `i_owe` = debit) via the same compute-on-read balance function from Phase 2 — no separate balance-tracking logic needed here
   - **This module only manages split records.** It does not itself touch category/budget totals — that netting lives in the `component_net_amounts` view (Phase 3) and updates automatically whenever a split changes, since the view reads live from the `splits` table

2. **Currency** — `app/currency/`:
   - `GET /currency/rates?base=INR` — fetch from Frankfurter API (`https://api.frankfurter.app/latest?from=INR`)
   - Cache rates in `currency_rates` table
   - Service: convert amount between currencies using cached rates
   - Auto-fetch on first use per day, cache for 24h

3. **Transaction updates**:
   - Multi-currency display: show original amount + converted amount in user's default currency
   - Transfer validation: handle cross-currency transfers with exchange rate

## Frontend

4. **Split Editor** — `SplitEditor.jsx`:
   - Added to transaction form/detail
   - "Split this" button → add people + amounts
   - Show who owes what, and show both the gross amount (what you paid) and net amount (what actually counts toward your budget) so the distinction from Phase 3 is visible to the user, not just internal

5. **Splits Page** — `SplitsPage.jsx`:
   - Summary: list of people with net balance
   - Each person expandable to see individual splits
   - "Settle" button → records settlement transaction

6. **Currency UX**:
   - Currency selector on account creation
   - In transaction form: if account's currency ≠ default, show exchange rate field
   - All dashboard amounts in user's default currency

7. **UI Polish**:
   - Pull-to-refresh patterns
   - Swipe actions on list items (edit/delete)
   - Haptic feedback patterns (via Vibration API)
   - Smooth page transitions
   - Empty states with illustrations
   - Loading skeletons

## Deliverable

- Bill splitting with settlement tracking, and net-vs-gross made visible in the UI
- Multi-currency with auto-conversion
- Polished, production-quality mobile UX
