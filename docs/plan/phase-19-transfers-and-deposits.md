# Phase 19: Internal transfers, card bill payments and fixed deposits

## Why

Money that only moves between the user's own accounts is booked today as an expense on one side and an income on the other. That inflates both totals.

- **Credit card bill.** Paid from savings, it shows as a debit (expense) plus, when the card is fed, a credit (income).
- **Bank to bank.** Moving money from one bank to another does the same.
- **Fixed deposits.** These are the worst case.
  - The bank debit for an FD is an expense.
  - The FD advice PDF that comes by mail is read as a receipt. It books the *maturity* amount as a second expense. In one real example the advice shows ₹3,60,000 deposited and ₹3,96,283 at maturity.
  - An FD is savings, never spending.

Owner decisions (2026-12-10):
- **Card payments through CRED and similar apps** may cost a little less than the bill. Example: the bill is ₹10,000 and ₹9,985 leaves savings. Pairing must allow the payer side to be up to 1% lower than the card credit. The two sides post on the same day or within the card's posting lag.
- **Transfers between own accounts** auto-pair only when both sides carry the same reference (UPI RRN, IMPS/NEFT UTR). The same amount within a day with no shared reference goes to Review.
- **Each FD gets its own account**, with type `deposit`. The savings debit becomes a transfer into it. At maturity the principal transfers back and the interest is income.

The Phase 18 bar applies unchanged:
- A wrong automatic pairing is the worst outcome.
- Automatic actions use exact keys and fixed text rules, never a value the model invented.
- Anything uncertain goes to Review with a plain reason.
- Every automatic pairing can be undone.

## 19.1 Internal transfers and card bill payments

### Pairing model

A pair is one debit on account A and one credit on account B. A ≠ B, both accounts belong to the user, and the two transactions are either order of arrival. They are not already paired, not splits and not already a transfer.

Pairing turns the earlier transaction into one `transfer` A → B for the debit amount. The other transaction is absorbed as evidence of it, using Phase 18's `absorb` with a new link value `transfer_leg`. Its raw text, tasks and Sources stay visible.

Undo restores both original transactions from snapshots, as Phase 18 undo does.

Pairing runs under the per-user duplicate lock (`dup.lock_user`), taken first.

It runs whenever a debit or credit is created:
- from SMS, mail or a statement row;
- from manual entry, but only as a possible pair, never automatically.

### Rules

1. **Shared reference: automatic.**
   - Both sides have the same evidence `rrn` (12-digit UPI RRN, or a UTR captured by regex as in 18.1).
   - Equal amount and currency, opposite directions, different accounts, within 3 days.
   - The reference must come from regex, never from a model.
2. **Card bill payment: automatic when every condition holds.**
   - Debit on a `bank` or `wallet` account whose text matches a card-payment marker. Markers are a fixed list:
     - CRED, BillDesk, "credit card payment", "CC payment", "card bill", BBPS;
     - the card issuer's payment handles, such as `@cred`, `cred.club`, `hdfccardpayment`, ICICI "CCPAY";
     - the card's last four appearing in the narration.
   - Credit on a `credit_card` account whose text matches a payment-received marker. The fixed list: "payment received", "payment of Rs … received", "thank you for your payment", BBPS, CRED, or a statement-row description such as "PAYMENT RECEIVED", "BBPS PAYMENT", "NEFT … CREDIT CARD".
   - Amount: debit ≤ credit, and credit − debit ≤ 1% of credit.
   - Date: the credit is on the debit's IST day, or up to 2 days after it (`CARD_PAYMENT_DAYS`).
   - Exactly one candidate on each side. Two equal debits, or two equal credits, mean Review.
   - When credit > debit, the transfer carries the debit amount. The difference is booked as a small `income` transaction on the card account, category "Cashback and rewards", description "Card payment reward via …", linked to the pair so that undo removes it.
3. **Card payment with only the bank side fed.**
   - A debit with a card-payment marker whose narration names a card last four that matches exactly one active `credit_card` account becomes a transfer to that card, automatically.
   - A marker with no unique card goes to Review as "Looks like a card bill payment", with a card picker.
4. **Everything else that looks like a pair goes to Review, never automatic.**
   - Equal amount, opposite directions, two own accounts, within 1 day, no shared reference.
   - A card-payment pair within 1% where one side lacks its marker.
   - The Review card offers:
     - "Transfer between my accounts", which pairs them;
     - "Not a transfer", which is remembered so the pair is never asked about again;
     - for a card pair within 1%, the reward line.
5. **Never pair:**
   - across currencies;
   - a debit that is a cash withdrawal (Phase 16 rule);
   - two legs on the same account;
   - a leg already absorbed as a duplicate;
   - a casino or brokerage leg (brokerage keeps its own transfer rule).

### Changes

- `app/ai/transfers.py` (new): `find_pair(session, tx)` returns `Hit(kind="auto"|"possible", rule, other, reason)`, plus `pair` and `unpair`, which reuse 18.1's evidence and snapshot helpers.
- Hook in the same places Phase 18 calls `dup.find`:
  - after a transaction is created from SMS, mail or a statement row;
  - after a Review approve or edit that books a debit or credit;
  - after a manual create, possible pairs only.
- Statement import: the existing `by_payment` card-credit match against an existing transfer stays. It is extended so that a card statement credit can pair with a bank debit expense under rule 2.
- Review: a new `possible_transfer` card. Processing and transaction detail show "Paired as a transfer with …", with Undo.
- Dashboard, budgets and categories already exclude `transfer`. Verify this, and verify that the reward income counts as income.
- Migration 0011 adds:
  - the evidence link value `transfer_leg`;
  - a `pair_snapshot` column where needed;
  - the remembered "not a transfer" pairs, reusing 18.1's separated-pair table if it fits.

### Tests (mocked providers)

1. Two UPI legs share an RRN, savings → other bank: auto, in both arrival orders.
2. The same amount on the same day without a ref goes to Review. Then:
   - "Not a transfer" means it is never asked again;
   - "Transfer" pairs them.
3. CRED example: a ₹9,985 savings debit to CRED and a ₹10,000 card "payment received" on the next day.
   - The result is a transfer of 9,985 plus a reward income of 15.
   - Undo restores both.
4. The same with 1.5% difference goes to Review.
5. Two equal card credits on the same day go to Review.
6. A bank-only CRED debit naming card XX1234 with one matching card account: auto transfer.
7. A friend pays ₹500 into account B on the same day you pay ₹500 from account A to a shop, with no refs: Review, never auto.
8. A cash withdrawal is never paired.
9. Different currencies are never paired.
10. Pairing then a Phase 18 duplicate copy of one leg: the copy is absorbed into the transfer and nothing breaks.
11. Dashboard totals before and after pairing: expense and income both drop by the paired amount, and the reward counts as income.

## 19.2 Fixed deposits

### Recognising an FD advice

`app/ai/deposit_advice.py` (new) runs on the OCR text of a receipt or PDF attachment, and on mail bodies. It runs before the receipt prompt.

**Detection is a fixed text rule.** Three or more of these labels must be present: "Deposit Amount", "Maturity Date", "Maturity Amount", "Rate of Interest", "Period of Deposit", "Fixed Deposit", "Term Deposit", "FD Number"/"Deposit Number"/"Account No" near "Deposit".

A detected advice never takes the receipt or expense path.

**Extraction.** Use regex first: tables arrive as label rows followed by value rows, or as markdown tables from GLM-OCR. If the regex cannot place the values, use a dedicated FD prompt to the text model. Fields:
- principal;
- start date;
- maturity date;
- maturity amount;
- rate;
- period;
- deposit number last four, if printed;
- bank name;
- payout and maturity instruction.

**Validation, all required for automatic action:**
- the principal appears verbatim in the OCR text;
- if an amount in words is printed, it must equal the principal (an Indian-words parser for lakh and crore). In the example, THREE LAKH SIXTY THOUSAND gives 3,60,000;
- maturity amount > principal;
- start date < maturity date;
- rate between 0 and 15.

When any check fails, the advice goes to Review as "Fixed deposit advice, check the amounts", with the fields editable. It is never booked as an expense.

### Booking

- **The account.** Find or create one `deposit` account per FD.
  - Name: "<Bank> FD ••1234", or "<Bank> FD <start date>" with no number.
  - A new table `fixed_deposits` (account_id FK, principal, start_date, maturity_date, maturity_amount, rate, period_text, number_last4, maturity_instruction) holds the details.
  - The account's opening balance stays 0. Its balance comes from transfers.
- **The funding transfer**, bank → deposit, for the principal on the start date.
  - Look for the bank debit: exact principal, the start date ±1 IST day, a `bank` account of the same bank name when known. It must be unique and not already paired.
  - Found: that debit (an expense today) is converted into this transfer and the advice is attached as evidence. It is automatic when the advice passed validation.
  - Not found yet: the transfer is created with source "unknown bank" only if exactly one active bank account has that bank name. Otherwise it goes to Review with an account picker.
  - When the debit arrives later, reverse linking applies the same rule: exact principal, ±1 day, the FD awaiting a source.
  - Narration markers ("FD", "TD", "TERM DEPOSIT", "deposit booking") are recorded but not required when the advice validated. Without a validated advice they are required, and the pair goes to Review.
- **Maturity.**
  - A credit to a bank account of exactly the maturity amount within ±3 days of the maturity date becomes:
    - a transfer deposit → bank for the principal;
    - plus income for the interest (maturity − principal), category "Interest".
  - With "RENEW" in the maturity instruction, nothing is expected. The deposit stays open, and the user can close or renew it from the account page.
  - A premature closure (a different amount, or another date) goes to Review.
- **Accounts page.** Deposits show principal, rate and maturity date and amount, with a small "Matures in N days" line. Net worth includes deposit balances. Expense totals never include them.

### Existing data

FD advices already booked as receipts can be fixed through "Process again" (Phase 17.4). This should now produce the deposit. Document it in the release notes. There is no automatic backfill.

### Tests

1. The real example (OCR text of the advice in the owner's screenshot):
   - detected;
   - principal 3,60,000 cross-checked with the words;
   - maturity 3,96,283 on 04 Apr 2028;
   - rate 6.45;
   - 18 months.
2. Advice then debit, and debit then advice: one transfer bank → deposit and no expense, in both orders.
3. A model that reads the maturity amount as the principal fails validation and goes to Review, never booked.
4. No amount in words, but the principal appears verbatim: auto.
5. A receipt that mentions "deposit" (security deposit at a hotel) is not an FD. Fewer than 3 labels means it stays a receipt.
6. A maturity credit on the date gives a transfer of the principal plus interest income. "Renew" means nothing is expected.
7. Undo of the funding pair restores the original expense.
8. Dashboard: the month with the FD shows no ₹3.6 lakh expense.

## Release

Ship as v1.7.0 once 19.1 and 19.2 are approved. The owner has not pre-approved this tag. Ask first.
