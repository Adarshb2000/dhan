# Phase 3: Category Tree, Budgets & Tags

> Context needed: `00-architecture.md`, `01-database-schema.md`. Builds on Phase 2 (transactions/components must exist).

**Goal**: Interactive category tree management, budget tracking, tag management. Side-by-side category spending visualization.

## Backend

1. **Categories CRUD** — `app/categories/`:
   - `GET /categories/tree` — full tree for user (hierarchical JSON response)
   - `POST /categories` — add node (name, parent_id, sort_order, spending_limit)
     - Auto-compute: path, level, is_leaf (parent's is_leaf becomes false)
   - `PUT /categories/{id}` — rename, change limit, reorder
   - `DELETE /categories/{id}` — only if no transactions reference it or its children
   - `POST /categories/{id}/move` — reparent node (update path for entire subtree)
   - `GET /categories/tree/aggregated?from=&to=` — tree with computed totals per node
     - **Reads from the `component_net_amounts` view, not `transaction_components` directly** — a split expense's `owed_to_me` portion is excluded from the total (see `00-architecture.md`)
     - For leaves: direct sum of `net_amount`
     - For parents: sum of all descendant leaves
     - Include spending_limit comparison

2. **Budgets CRUD** — `app/budgets/`:
   - `POST /budgets` — create with name, amount, period_type, start_date, category_ids (leaf nodes)
   - `GET /budgets` — list with current period spending computed (again, from `component_net_amounts`)
   - `GET /budgets/{id}` — detail with spending breakdown by category
   - `PUT /budgets/{id}` — update
   - `DELETE /budgets/{id}` — delete
   - Period computation: given start_date + period_type, compute current period's start/end, then sum matching net amounts

3. **Tags CRUD** — `app/tags/`:
   - `POST /tags` — create (name, color)
   - `GET /tags` — list all
   - `PUT /tags/{id}` — update
   - `DELETE /tags/{id}` — remove tag + unlink from transactions
   - `POST /transactions/{id}/tags` — add tags to transaction
   - `DELETE /transactions/{id}/tags/{tag_id}` — remove tag from transaction

## Frontend

4. **Categories Page** — `CategoriesPage.jsx`:
   - **Tree View** — interactive, collapsible tree
     - Each node shows: name, spent amount (net of splits, for selected period), spending limit bar
     - `CategoryProgress` — horizontal bar: green (<70%), yellow (70-100%), red (>100%)
     - Click to expand/collapse children
     - Swipe/long-press to edit/delete
     - "Add child" button on each node
     - Date range selector at the top to change aggregation period
   - **Category Form** — modal for add/edit with parent selector
   - Drag-and-drop reordering (within siblings)

5. **Budgets Page** — `BudgetsPage.jsx`:
   - List of budget cards
   - Each `BudgetCard` shows: name, progress ring/bar, spent/limit, period label
   - `BudgetForm` — create/edit with category leaf picker (multi-select tree)
   - `BudgetProgress` — animated circular progress or segmented bar

6. **Tags Page** — `TagsPage.jsx`:
   - Grid of tag badges with colors
   - Add/edit/delete
   - Tap tag to see all transactions with that tag (navigates to filtered transaction list)

## Deliverable

- Full category tree management with drag-and-drop
- Cascading spending totals (net of splits) with date range filtering
- Spending limit indicators (green/yellow/red)
- Budget tracking with period computation
- Tag management and transaction tagging

## Note for Phase 9 (Casino, V2)

The "leisure budget remaining" figure the casino module reads is exactly this phase's budget-progress computation, filtered to whichever budget/category the household designates as "leisure." No new aggregation logic needed later — just a read call into this module's service function.
