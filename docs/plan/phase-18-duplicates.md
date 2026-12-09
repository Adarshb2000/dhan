# Phase 18: Duplicate detection with exact rules

## Why

On 2026-12-09 the owner asked how paisa detects duplicates. Duplicates show up when:
- the same receipt arrives twice;
- the same mail arrives twice;
- a receipt is uploaded by hand and also mailed;
- a bank sends both an SMS and an alert mail for one purchase.

The owner's bar is that detection is used only if it is really good. Otherwise the user resolves duplicates.

A discovery study tested this before any design was chosen:
- a simulation of 54 scenarios plus a background month, 200 Monte-Carlo runs, with realistic extraction errors;
- 42 synthetic receipts read by the real GLM-OCR + Qwen3.5-2B pipeline.

Its findings decide this design:

- **SMS and mail are never compared today.** A user who feeds paisa both bank SMS and bank mail gets a duplicate on almost every transaction, about 60 a month in the simulation, and today 0% are caught.
- **The receipt matcher's ±5% / ±3-day window is dead code.** `SCORE_WINDOW` (0.85) is below the Review cut (0.90). The effective rule is "exact amount, within 1 day".
- **SMS and mail transactions lose their time.** They are stored at midnight UTC of the parsed date, which drops the exact time and can shift the day between 00:00 and 05:30 IST.
- **The 2B pipeline reads total, date and printed time reliably** (42/42, including 12-hour times). It is unreliable on long IDs:
  - it invented an RRN on 7 receipts that had none;
  - GSTIN was wrong on 11 of 28;
  - auth code was wrong on 4 of 14.
- **Full weighted scoring (Fellegi-Sunter) gained nothing over a small set of exact rules.** Auto-recall was 80.4% against 80.3%. It adds about 15 hand-set weights, and one failure mode (twin purchases with late evidence) cannot be fixed by weighting.

Decision: build the exact-rule set "R". Do not build weighted scoring, MinHash, merchant similarity, amount-frequency weighting, or any automatic merge on a merchant name or on an ID read by OCR.

## Rules

### Automatic actions

These are the only automatic actions. Each needs a near-zero chance of a wrong merge.

1. **Identical SMS.** Same user, same sender, same normalised body (whitespace collapsed), and `received_at` within 2 minutes. The second copy creates no transaction.
2. **Identical mail.**
   - Message-ID dedupe stays as it is.
   - Add a keyed hash (HMAC, keyed from `SECRETS_KEY` like `_dedupe_hash`) of the normalised alert text with forward headers stripped ("Fwd:", quoted "---------- Forwarded message" blocks). This catches hand-forwarded copies.
   - Sealed mail content is never stored in plain form.
3. **UPI key.** Same user, same 12-digit RRN, same amount, same direction (debit or credit), same account where both sides know it. The direction check stops a failed-UPI reversal, which reuses the RRN, from merging with the payment.
   - The RRN is parsed by regex from bank text only, never from OCR. Known shapes: HDFC "Ref", SBI "Refno", ICICI "UPI:", Axis "UPI/P2M/<rrn>/", Kotak "UPI Ref".
   - Applies across SMS, mail and statement rows.
4. **Card key.** Same account (by last four), same amount, same direction, and both bank texts carry a time to the second that is equal, within ±60 s for clock skew. HDFC card SMS and mail both carry the time.
5. **Statement matcher.** Unchanged.
6. **Receipt to bank transaction.** Today's rule (exact amount, unique candidate, no splits, same day) plus a time gate:
   - Auto only if the receipt has a printed time, the bank transaction has a minute-precision time, and the printed time is between 60 minutes before and 5 minutes after the bank time.
   - A gap beyond −3 h / +4 h vetoes the match.
   - No printed time means Review, never auto.
   - A receipt RRN, which only card slips print, may auto-merge when it equals the bank RRN exactly and the amount is equal. An RRN read by OCR is never used as evidence against a match.

### Review: "Possible duplicate"

Everything uncertain goes to Review with both items side by side:
- Bank to bank: same account, same amount, same direction, within 10 minutes, and no key decided it (no RRN or time on one side, or ICICI card SMS without a time).
- Receipt to bank: today's rule where the time gate did not decide.
- Receipt to receipt: same total and same date, or the same file SHA-256 (a re-upload of the same file).

## Data

- **Time of day.**
  - Transactions keep their real time in `date`, plus `time_precision` (`second` | `minute` | `day`) and `time_source` (`sms_body`, `sms_received`, `mail_body`, `mail_date`, `receipt_print`, `statement`, `manual`).
  - SMS and mail use the body's time when present; otherwise the SMS `received_at` or the mail Date header, at minute precision.
  - Receipts use the printed time when the model reads one.
  - Fix the IST/UTC day bug: dates are interpreted in IST (the users' timezone), never as UTC midnight.
- **Evidence.** One row per source document that fed a transaction, so the keys can be compared and an undo can split them again. Columns:
  - `kind`: sms | email | receipt | statement_row
  - `task_id` / `statement_import_id`
  - amount, currency, direction, `account_id`
  - `occurred_at`, precision
  - `rrn`: bank text only
  - `content_hash`: keyed HMAC
  - `file_sha256`: receipts
  
  The implementer may fold some of these into existing columns if that is cleaner. They must justify it.
- **Receipt prompt.** Also extract the printed time (24-hour) and the payment line (method, last four), and validate both. An RRN is read only from slip text by regex (12 digits after RRN/UPI Ref) and is used only for exact positive equality.

## Behaviour

- **A duplicate bank message creates no new transaction.** It links to the existing transaction as extra evidence. Processing shows "Same as <transaction>", with the matched keys in plain words ("same UPI ref 6324...033", or "same card, amount and time 14:02:31").
- **A possible duplicate creates its transaction as `pending_review`, and Review shows a "Possible duplicate" card.** The card has:
  - side-by-side: source, amount, date and time with precision and source, account or last four, raw merchant text, and ref;
  - a one-line reason, with differences called out ("bill ₹1234 vs charge ₹1318, +₹84");
  - buttons:
    - **Same**: removes this copy and keeps its evidence on the other transaction;
    - **Different**: remembered, so the pair is never flagged again;
    - **Not a purchase**: dismisses it.
- **Undo** of an automatic or manual duplicate merge restores the separate transaction. Use the snapshot approach from 17.3.
- **Twins are never merged automatically:** same amount, same account, minutes apart, with no key.
- **Order independence:** the rules apply whichever source arrives first. A late SMS checks against existing transactions, just as an early one does.

## Out of scope

- A "not a purchase" classifier for notices, holds, EMI conversions and collect requests.
- Forex markup.
- Tips and partial payments beyond the Review reason text.
- Backfilling times for old transactions whose input was erased.

## Tests

- Mocked tests for every rule, with positive and negative cases taken from the discovery scenarios:
  - forwarder retry;
  - SMS and mail with the same RRN;
  - reversal with the same RRN;
  - card twins 5 minutes apart;
  - add-on card twins;
  - receipt printed 40 minutes before payment;
  - a 12-hour misread;
  - no printed time;
  - a receipt photographed twice;
  - an e-bill PDF and a screenshot;
  - hand-forwarded mail;
  - an IST midnight purchase.
- Undo paths.
- Migration on a v1.5.1 database.
- Real-model check: the receipt prompt's time and payment-line extraction on the discovery images in `/private/tmp/claude-501/s/177101620523/scratchpad/dedupe/img/`.
