# Phase 9: Casino Module (V2)

> Context needed: `00-architecture.md`, `01-database-schema.md`, and Phase 3 (budget progress) + Phase 2 (account balance). This phase is **not fully specified yet** — a few product decisions need your sign-off before an agent should start building. They're called out below rather than guessed at.

**Goal**: Let a user gamble against their leisure budget. Winning pulls extra money from Savings; losing sends the stake to Savings. A monthly cap bounds how much can be won, and a floor bounds how much can be lost, so the household can't accidentally drain Savings or let one session spiral.

## Concept, restated precisely

1. A user starts a session. The stake for any bet comes out of **this period's remaining leisure budget** (whichever budget/category the household designates — see open question 1).
2. On a **win**: payout is added to the user's spendable leisure amount, funded by a debit from the **Savings account** (see open question 2).
3. On a **loss**: the stake is moved *into* the Savings account (it doesn't just vanish — losing "saves" the money).
4. A **monthly winnings cap** limits total payout across the month, computed from Savings (e.g., a percentage of this month's savings balance or inflow — see open question 3).
5. A **loss floor** ensures a single session can't wipe out more than what's available in the leisure budget — you can't bet what you don't have, so going broke *from this feature specifically* isn't possible. (Spending elsewhere pushing leisure negative is a separate, expected, unblocked behavior — the app doesn't try to stop that.)

## Open questions to resolve before implementation

1. **Which budget is "leisure"?** Is this a fixed category (e.g. `Entertainment`) or does the user designate any one active budget as "the gambling budget" in settings? Recommend the latter — a `leisure_budget_id` field on the user or a settings flag, since households may name it differently.
2. **Which account is "Savings"?** A new dedicated `type='savings'` account value, or a user-designated existing `bank` account? Recommend adding `savings` as a new `accounts.type` enum value, seeded optionally at registration, so it's unambiguous.
3. **Exact cap formula.** Candidates: a flat monthly winnings cap set by the user in settings; a percentage of current Savings balance; a percentage of this month's net inflow to Savings. Any of these works with the schema below — pick one and it becomes a pure config value.
4. **Does the stake come only from unspent leisure budget, or can a user set aside a separate "gambling allowance"?** Simplest V2 scope: stake ≤ remaining leisure budget for the current period, full stop.

## Backend (once the above is settled)

- `app/casino/` — new module, same structural pattern as `app/splits/`:
  - `router.py` — `POST /casino/sessions` (start a session, snapshot the current leisure-budget remaining and computed winnings cap), `POST /casino/sessions/{id}/bets` (place + resolve a bet, synchronously — no AI/LLM involved, this is deterministic game logic), `GET /casino/sessions/{id}` (session summary)
  - `service.py`:
    - Calls `budgets.service.get_budget_progress(...)` (Phase 3) to read leisure remaining — in-process function call, not an HTTP request
    - Calls `accounts.service.get_account_balance(savings_account_id)` (Phase 2) to compute the cap
    - On bet resolution: creates one `transactions` row (`type='casino_bet'`, `ai_source='casino'`, `status='confirmed'`) moving money to/from Savings, within the same DB transaction as the `casino_bets` row insert — this is why casino needs to live in the same database as everything else (see `00-architecture.md`)
  - `schemas.py` — request/response models for sessions and bets
  - Game logic (`blackjack.py`, `roulette.py`) — plain deterministic Python, no ML involved; this is standard game-outcome code, not "AI"

## Frontend

- `CasinoPage.jsx` — session start screen showing available stake (leisure remaining) and the cap
- `components/casino/` — `BlackjackTable.jsx`, `RouletteWheel.jsx`, `SessionSummary.jsx`
- Clear, persistent display of: stake available, winnings cap remaining this month, running session total — this is a "keep it visibly bounded" feature, not a slot-machine-style occlusion of numbers

## Deliverable

- A session-based betting flow where every bet is a real, auditable transaction against Savings
- A hard, visible cap on monthly winnings and a hard floor preventing loss beyond available leisure budget
- Zero changes required to Phases 1-8 beyond the two in-process service calls above
