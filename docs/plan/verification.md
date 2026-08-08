# Verification Plan

## Per-Phase Testing

| Phase | Verification                                                                                                      |
| ----- | -------------------------------------------------------------------------------------------------------------------|
| 1     | `docker compose up` → all 5 services healthy, including idle `ai-worker`. Register + login flow works. Default tree seeded. |
| 2     | CRUD all accounts and transactions. Verify balances via the compute-on-read query. All filters work.                |
| 3     | Tree operations (add/edit/delete/reorder). Aggregated totals correct **and net of any splits**. Budget period computation. |
| 4     | Splits create and settle correctly. Gross vs. net amounts both visible and correct. Currency conversion math.        |
| 5     | Send sample SMS/emails → `ai_tasks` rows queued → `ai-worker` picks them up (confirm via logs/`claimed_by`) → transactions auto-created. Regex patterns verified against 10+ bank formats. |
| 6     | Upload PDF/image receipts → worker extracts line items → auto-categorized → matched to existing transactions.       |
| 7     | Review queue shows pending items. Approve/edit/discard all work. Merge/unmerge correct, no balance drift since nothing is cached. |
| 8     | Dashboard data matches manual calculations (net of splits). PWA installs on iOS Safari. All interactions smooth.      |
| 9 (V2)| Casino session correctly reads leisure remaining and Savings-derived cap; win/loss transactions land in the ledger and are visible everywhere transactions normally are. |

## End-to-End Scenario (V1)

1. Register user → see default tree + tags
2. Add HDFC savings + ICICI credit card accounts
3. Manually add a grocery transaction (₹450) with 3 components
4. Send SMS: "Rs 450 debited from HDFC a/c XX1234..."
5. Backend enqueues → `ai-worker` regex-matches → auto-creates confirmed transaction
6. Upload grocery receipt (total ₹450) → worker OCRs + parses → matches existing transaction → auto-merge
7. Check review page → see auto-merged transaction with receipt attached
8. Dashboard → spending charts update, category tree shows ₹450 under groceries
9. Create budget "Monthly Groceries" → shows progress
10. Split a dinner transaction 4 ways → confirm category/budget/dashboard totals drop to the net (your-share) amount, while the transaction detail still shows the full amount you paid
