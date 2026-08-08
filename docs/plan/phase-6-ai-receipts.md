# Phase 6: AI Service — Receipt Processing

> Context needed: `00-architecture.md`, `01-database-schema.md`. Builds on Phase 5 (worker loop, LLM provider already exist).

**Goal**: Upload receipts (camera/gallery/file), OCR extraction, LLM parsing into line items, auto-categorization, transaction matching.

## Backend — `backend` container (enqueue side)

1. **Receipt Upload** — `app/ai/router.py`:
   - `POST /ai/receipt` — multipart file upload
   - Accept: PDF, JPEG, PNG, HEIC (convert HEIC → JPEG)
   - Save to `/data/receipts/{user_id}/{uuid}.{ext}` (shared volume — the worker reads from the same path)
   - Create `ai_task` + `receipt` record, `status='queued'`. Returns immediately.

## Backend — `ai-worker` container (processing side)

2. **OCR Pipeline** — `app/ai/receipt_processor.py`:
   - **PDF handling**:
     - Try `pdfplumber` first (text-based PDFs)
     - If no text extracted or password-protected:
       - Try common passwords: empty, user's DOB (DDMMYYYY, DD-MM-YYYY, YYYYMMDD), user's name lowercase, name+DOB combinations
       - If unlocked: extract text with `pdfplumber`; store which pattern worked in `receipts.password_used` (plaintext — see note in `01-database-schema.md`)
       - If still no text: convert pages to images, run OCR
     - For image-based PDFs: `pdf2image` → PaddleOCR
   - **Image handling**: PaddleOCR directly
   - Output: raw text stored in `receipts.ocr_text`

3. **Receipt Parsing (LLM)** — multi-pass:
   - **Pass 1 — Structure Extraction**: extract `{store_name, date, total_amount, currency, items: [{name, quantity, unit_price, total}], tax, discount}`
   - **Pass 2 — Categorization**: given the user's leaf categories as context, map each item to a category path
   - Parsed data stored in `ai_tasks.parsed_result` as JSONB

4. **Transaction Matching** — `app/ai/transaction_matcher.py`:
   - When a receipt is parsed, search for existing transactions:
     - Same user
     - Amount within ±5% of receipt total
     - Date within ±3 days
     - Same account (if determinable)
   - Confidence scoring:
     - Exact amount + same date = 0.99
     - Exact amount + ±1 day = 0.95
     - ±5% amount + ±3 days = 0.85
   - If confidence ≥ 0.97: auto-merge (add components to existing transaction, update status)
   - 0.90–0.97: mark as potential match, add to review queue
   - < 0.90: create as new pending_review transaction

5. **Auto-categorization** — `app/ai/categorizer.py`:
   - For each receipt line item, match to user's category tree via LLM with categories as context
   - Fallback: "Miscellaneous > Other"

## Frontend

6. **Upload UI** — `UploadPage.jsx`:
   - Three options: Camera, Photo Library, File Upload
   - `CameraCapture.jsx` — uses `getUserMedia` API, capture button, preview
   - `FileUpload.jsx` — drag & drop or file picker (accept PDF, images)
   - Upload progress indicator
   - After upload: show a "Processing..." status card that updates (poll `GET /ai/tasks` or the task's own status)

7. **Upload Modal** — accessible from any page via floating action button or bottom nav "More" menu

## Deliverable

- Receipt upload from camera, gallery, or file
- OCR extraction (PDF text + image OCR via PaddleOCR)
- Password-protected PDF handling with smart password guessing
- LLM-based receipt parsing into structured line items
- Auto-categorization against user's category tree
- Transaction matching with confidence scoring
- Auto-merge for high-confidence matches
