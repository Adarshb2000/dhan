# Phase 7: AI Review & Confirmation

> Context needed: `00-architecture.md`, `01-database-schema.md`. Builds on Phases 5-6 (ai_tasks, pending_review transactions, auto-merge must exist).

**Goal**: Review queue where users see AI-generated transactions, approve/edit/discard them. Receipt side-by-side view. Merge management.

## Backend

1. **Review Endpoints** — `app/review/`:
   - `GET /review/pending` — all `pending_review` transactions for user, ordered by date
     - Include: AI source, confidence, matched transaction (if any), receipt image path
   - `POST /review/{id}/approve` — confirm transaction (status → confirmed)
   - `POST /review/{id}/edit` — update transaction details + approve
   - `POST /review/{id}/discard` — status → discarded
   - `POST /review/{id}/merge` — merge with matched transaction
     - Takes the pending transaction's components and adds them to the matched transaction
     - Deletes the pending transaction
   - `POST /review/{id}/unmerge` — separate previously auto-merged transactions
   - `GET /review/auto-merged` — list of auto-merged transactions (confidence ≥ 0.97) for user awareness

   > Note: since balance and category/budget totals are computed on read (not cached), none of these actions need to "undo a cached update" — approve/discard/merge/unmerge just change transaction/component rows and the next read reflects reality automatically.

## Frontend

2. **Review Page** — `ReviewPage.jsx`:
   - Two tabs: "Pending Review" and "Auto-Merged"
   - **Pending Review tab**:
     - Stack of `ReviewCard` components
     - Each card shows:
       - Source badge (SMS/Email/Receipt)
       - Confidence score with color indicator
       - Parsed transaction: amount, date, merchant, account
       - Category assignments
       - If receipt: "View Receipt" button
       - If matched to existing: "This may match an existing transaction" with details
       - Actions: Approve ✓, Edit ✏️, Discard ✗, Merge (if matched)

3. **Review Card Edit Mode**:
   - Inline edit all fields: amount, date, description, account
   - Reassign categories for components
   - Add/remove components
   - Add tags
   - Save → approve with edits

4. **Receipt Viewer** — `ReceiptViewer.jsx`:
   - Side-by-side (desktop) or top-bottom (mobile) view
   - Left/top: receipt image/PDF viewer (with zoom/pan)
   - Right/bottom: parsed data with editable fields
   - Highlight discrepancies (amount mismatch, uncertain categorizations)

5. **Auto-Merged Tab**:
   - List of recently auto-merged transactions
   - Each shows: original transaction + receipt that was merged
   - "Undo Merge" button → unmerge

6. **Notification Badge**:
   - Bottom nav and Review tab show count of pending items
   - Subtle animation on new items

## Deliverable

- Full review queue with approve/edit/discard/merge workflow
- Receipt viewer with side-by-side comparison
- Auto-merge awareness with 1-click undo
- Pending count badge in navigation
