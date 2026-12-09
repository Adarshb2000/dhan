"""Receipt pipeline (worker side): file -> text -> LLM structure -> categories -> match.

Heavy dependencies (pillow-heif, PaddleOCR) are only reached through
lazy imports / the injected OCR provider. ``process_receipt`` never commits: a
created transaction or a merge is flushed, and ``queue.complete()`` commits it
atomically with the task row.
"""

import asyncio
import logging
import os
import re
import shutil
import tempfile
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date as Date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import transaction_matcher as matcher
from app.ai.categorizer import DEFAULT_CATEGORY_PATH, categorize_items, load_leaf_paths, store_default_category
from app.ai.llm.base import LLMInvalidJSON, LLMProvider
from app.ai.ocr.base import OCRProvider
from app.ai.parsing import PROMPT_BODY_LIMIT, clean_currency, clean_text, parse_amount, parse_iso_date
from app.models import AITask, Receipt, Transaction, User
from app.secrets import service as secrets_service
from app.transactions import service as tx_service
from app.transactions.schemas import ComponentCreate, TransactionCreate

logger = logging.getLogger(__name__)

TWO_DP = Decimal("0.01")
MAX_ITEMS = 200
MAX_RENDER_PIXELS = 25_000_000  # one rendered page: width x height
MAX_PDF_PAGES = 10  # text extraction and OCR rasterisation cap
OCR_TEXT_LIMIT = 200_000
LLM_CONFIDENCE_CAP = Decimal("0.95")

_HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}


# ------------------------------------------------------------------ file types


def detect_file_type(head: bytes) -> tuple[str, str] | None:
    """(extension, receipts.file_type) from MAGIC BYTES only, or None if unsupported."""
    if head.startswith(b"%PDF-"):
        return "pdf", "pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg", "image"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image"
    if head[4:8] == b"ftyp" and head[8:12].lower() in _HEIC_BRANDS:
        return "heic", "image"
    return None


# ------------------------------------------------------------------ PDF passwords


def password_candidates(
    name: str | None, dob: Date | None, stored: list[tuple[str, str]] | None = None
) -> list[tuple[str, str]]:
    """Ordered (pattern_name, password) guesses, built only from fields that exist. The user's
    stored secrets (PAN first, then PDF passwords; already decrypted by the caller) come AFTER
    every name/DOB guess. Pattern names never contain a password."""
    candidates: list[tuple[str, str]] = [("empty", "")]
    parts = (name or "").split()
    first = parts[0].lower() if parts else ""
    full = "".join(parts).lower()
    letters = re.sub(r"[^a-z]", "", full)
    if dob:
        dd, mm, yyyy = f"{dob.day:02d}", f"{dob.month:02d}", f"{dob.year:04d}"
        candidates += [
            ("dob_ddmmyyyy", dd + mm + yyyy),
            ("dob_dd_mm_yyyy", f"{dd}-{mm}-{yyyy}"),
            ("dob_yyyymmdd", yyyy + mm + dd),
            ("dob_ddmm", dd + mm),
        ]
    if first:
        candidates.append(("name_first_lower", first))
    if full:
        candidates.append(("name_full_lower", full))
    if first and dob:
        candidates += [("name_first_ddmm", first + dd + mm), ("name_first_yyyy", first + yyyy)]
    if len(letters) >= 4 and dob:
        candidates.append(("name_first4_upper_ddmm", letters[:4].upper() + dd + mm))
    candidates += list(stored or [])
    seen: set[str] = set()
    unique = []
    for pattern, password in candidates:
        if password not in seen:
            seen.add(password)
            unique.append((pattern, password))
    return unique


@dataclass
class PdfExtraction:
    text: str = ""
    is_protected: bool = False
    pattern: str | None = None
    password: str | None = None
    locked: bool = False


def extract_pdf_text(path: str, candidates: list[tuple[str, str]]) -> PdfExtraction:
    """Blocking (run via asyncio.to_thread). pdfplumber text; tries ``candidates`` in
    order when the PDF is encrypted. A corrupt file raises (the task fails)."""
    import pdfplumber
    from pdfminer.pdfdocument import PDFPasswordIncorrect

    protected = False
    for pattern, password in candidates:
        try:
            pdf = pdfplumber.open(path, password=password)
        except PDFPasswordIncorrect:
            protected = True
            continue
        with pdf:
            protected = protected or getattr(pdf.doc, "encryption", None) is not None
            pages = pdf.pages[:MAX_PDF_PAGES]
            text = "\n".join((page.extract_text() or "") for page in pages)
        return PdfExtraction(
            text=text,
            is_protected=protected,
            pattern=pattern if protected else None,
            password=password if protected else None,
        )
    return PdfExtraction(is_protected=True, locked=True)


Rasterizer = Callable[[str, str | None, str], list[str]]


def rasterize_pdf(pdf_path: str, password: str | None, out_dir: str) -> list[str]:
    """Blocking. PDF pages -> PNG files in ``out_dir``, rendered in-process with pypdfium2 (a
    pdfplumber dependency): no subprocess, so a password never reaches a command line, and each
    page is capped at MAX_RENDER_PIXELS."""
    import pypdfium2  # noqa: PLC0415

    paths = []
    doc = pypdfium2.PdfDocument(pdf_path, password=password or None)
    try:
        for i in range(min(len(doc), MAX_PDF_PAGES)):
            p = os.path.join(out_dir, f"page-{i + 1}.png")
            page = doc[i]
            try:
                width, height = page.get_size()  # points
                scale = min(200 / 72, (MAX_RENDER_PIXELS / max(width * height, 1.0)) ** 0.5)
                bitmap = page.render(scale=scale)
                try:
                    bitmap.to_pil().save(p, "PNG")
                finally:
                    bitmap.close()
            finally:
                page.close()
            paths.append(p)
    finally:
        doc.close()
    return paths


def convert_heic_to_jpeg(src: str, dst: str) -> None:
    """Blocking. HEIC -> JPEG (pillow-heif, lazy)."""
    import pillow_heif  # noqa: PLC0415
    from PIL import Image

    pillow_heif.register_heif_opener()
    with Image.open(src) as image:
        image.convert("RGB").save(dst, "JPEG", quality=90)


@dataclass
class ReceiptText:
    text: str = ""
    is_protected: bool = False
    pattern: str | None = None
    locked: bool = False
    used_ocr: bool = False
    secret_id: uuid.UUID | None = None  # the stored secret that opened the file, if any


async def read_pdf(
    path: str,
    name: str | None,
    dob: Date | None,
    ocr: OCRProvider,
    rasterizer: Rasterizer | None = None,
    stored: list[tuple[str, str, uuid.UUID]] | None = None,
) -> ReceiptText:
    """``stored``: decrypted (pattern_name, password, secret_id) from ``secrets.service.stored_candidates``."""
    candidates = password_candidates(name, dob, [(pattern, pw) for pattern, pw, _ in stored or []])
    extraction = await asyncio.to_thread(extract_pdf_text, path, candidates)
    out = ReceiptText(
        text=extraction.text, is_protected=extraction.is_protected, pattern=extraction.pattern, locked=extraction.locked
    )
    if extraction.is_protected and extraction.password:
        out.secret_id = next((sid for _, pw, sid in stored or [] if pw == extraction.password), None)
    if out.locked or out.text.strip():
        return out
    # No text layer (scanned PDF): rasterise and OCR.
    rasterizer = rasterizer or rasterize_pdf
    tmp = await asyncio.to_thread(tempfile.mkdtemp, prefix="paisa-pdf-")
    try:
        pages = await asyncio.to_thread(rasterizer, path, extraction.password, tmp)
        texts = [await ocr.extract_text(p) for p in pages]
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp, True)
    out.text = "\n".join(t for t in texts if t)
    out.used_ocr = True
    return out


# ------------------------------------------------------------------ LLM pass 1


@dataclass
class ReceiptItem:
    name: str
    total: Decimal


@dataclass
class ReceiptData:
    store_name: str | None = None
    date: Date | None = None
    total: Decimal | None = None
    currency: str | None = None
    items: list[ReceiptItem] = field(default_factory=list)
    tax: Decimal | None = None
    discount: Decimal | None = None

    def confidence(self) -> Decimal:
        present = sum(1 for v in (self.store_name, self.date, self.total, self.items or None) if v is not None)
        return (Decimal(present) / 4 * LLM_CONFIDENCE_CAP).quantize(TWO_DP)


_STRUCTURE_SYSTEM = "You extract structured data from shopping receipts."
_STRUCTURE_PROMPT = (
    "Extract the receipt as JSON with exactly these keys: "
    '"store_name" (string), "date" (YYYY-MM-DD), "total_amount" (number), "currency" (ISO 4217 code), '
    '"items" (list of {"name", "quantity", "unit_price", "total"}), "tax" (number), "discount" (number). '
    "Use null for anything not present. Do not invent values."
)


def _item_total(raw: dict) -> Decimal | None:
    total = parse_amount(raw.get("total"))
    if total is not None:
        return total
    qty, unit = parse_amount(raw.get("quantity")), parse_amount(raw.get("unit_price"))
    if qty is not None and unit is not None:
        return (qty * unit).quantize(TWO_DP, ROUND_HALF_UP) or None
    return None


def validate_structure(raw) -> ReceiptData:
    """LLM output is untrusted: bad values become missing, never an exception."""
    if not isinstance(raw, dict):
        raw = {}
    items: list[ReceiptItem] = []
    raw_items = raw.get("items")
    for entry in (raw_items if isinstance(raw_items, list) else [])[:MAX_ITEMS]:
        if not isinstance(entry, dict):
            continue
        total = _item_total(entry)
        if total is not None:
            items.append(ReceiptItem(name=clean_text(entry.get("name"), 255) or "Item", total=total))
    total = parse_amount(raw.get("total_amount"))
    if total is None and items:
        total = sum((i.total for i in items), Decimal("0"))
    return ReceiptData(
        store_name=clean_text(raw.get("store_name")),
        date=parse_iso_date(raw.get("date")),
        total=total.quantize(TWO_DP, ROUND_HALF_UP) if total is not None else None,
        currency=clean_currency(raw.get("currency")),
        items=items,
        tax=parse_amount(raw.get("tax")),
        discount=parse_amount(raw.get("discount")),
    )


async def extract_structure(llm: LLMProvider, text: str) -> ReceiptData:
    try:
        raw = await llm.generate_json(f"{_STRUCTURE_PROMPT}\n\nReceipt text:\n{text[:PROMPT_BODY_LIMIT]}", system=_STRUCTURE_SYSTEM)
    except LLMInvalidJSON:
        raw = None
    return validate_structure(raw)


ITEM_SUM_LOW = Decimal("0.5")
ITEM_SUM_HIGH = Decimal("1.5")


def items_plausible(items: list[ReceiptItem], total: Decimal) -> bool:
    """Item totals must add up to within [0.5, 1.5] x the receipt total (inclusive)."""
    items_sum = sum((i.total for i in items), Decimal("0"))
    return total * ITEM_SUM_LOW <= items_sum <= total * ITEM_SUM_HIGH


# ------------------------------------------------------------------ account hint

# A mask (XXXX5678, XXXX XXXX XXXX 5678, **5678, xx5678) or a card/account keyword
# followed by an ending/number marker (Card ending 5678, Card No: 4111 1111 1111 1234,
# A/c no. 1234). A bare 4-digit run (bill no., amount, year, part of a phone or GSTIN)
# never matches. Separators are horizontal only (never a newline), and the digits must
# not continue as an amount, a date or a longer number.
#
# No nested quantifier may be ambiguous (receipts carry long ****** rules): mask runs and
# digit groups are separated by NON-EMPTY separators made of characters that are not part
# of a run, so every input has exactly one way to match, and a mask run can only start
# where the previous character is not a mask character.
_NOT_CONTINUED = r"(?![\d/-]|[.,]\d)"
_MASKCH = "[xX*\u2022]"
_SEP = r"[ \t-]"
_CARD_RE = re.compile(
    rf"(?<![A-Za-z0-9xX*\u2022])((?:{_MASKCH}{{2,}}{_SEP}+){{0,4}}{_MASKCH}{{2,}})({_SEP}*)(\d{{4}}){_NOT_CONTINUED}"
    r"|\b(?:card|a/c|acct|account)[ \t]*"
    r"(?:no\.?|number|#|ending(?:[ \t]+(?:in|with))?|last[ \t]*(?:4|four)(?:[ \t]*digits)?)"
    rf"(?:[ \t]*[:\-])?[ \t]*((?:\d{{4}}{_SEP}+){{0,4}}\d{{4}}){_NOT_CONTINUED}",
    re.IGNORECASE,
)
_PHONE_CONTEXT = re.compile(r"(?:mob(?:ile)?|ph(?:one)?|tel|contact)\W*$", re.IGNORECASE)
_CARD_KEYWORD = re.compile(r"\b(?:card|a/c|acct|account)\b", re.IGNORECASE)
_MASK_RUN = re.compile(_MASKCH + "{2,}")


MAX_LINE = 2000  # a card line is short; anything longer is a rule or noise


def find_last_four(text: str) -> str | None:
    # Per line (the patterns never cross a newline) and bounded, so work stays linear.
    for line in text[:OCR_TEXT_LIMIT].split("\n"):
        line = line[:MAX_LINE]
        for match in _CARD_RE.finditer(line):
            if _PHONE_CONTEXT.search(line[: match.start()]):
                continue  # a phone number, not a card
            if match.group(4) is None:  # mask branch
                last_run = _MASK_RUN.findall(match.group(1))[-1]
                # "XX 2024" is a year; whitespace after the mask needs a 4+ char mask or a card keyword
                if match.group(2) and len(last_run) < 4 and not _CARD_KEYWORD.search(line):
                    continue
                return match.group(3)
            return re.sub(r"\D", "", match.group(4))[-4:]
    return None


# ------------------------------------------------------------------ orchestration


def _midnight(day: Date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


async def _prepare_image(session: AsyncSession, receipt: Receipt) -> str:
    """HEIC -> JPEG in the worker; the JPEG replaces ``file_path`` (committed
    before the original is removed, so a crash never loses the only copy)."""
    path = receipt.file_path
    if Path(path).suffix.lower() != ".heic":
        return path
    dst = str(Path(path).with_suffix(".jpg"))
    await asyncio.to_thread(convert_heic_to_jpeg, path, dst)
    try:
        receipt.file_path = dst
        await session.commit()  # nothing but this row is pending yet
    except BaseException:
        await asyncio.to_thread(Path(dst).unlink, True)
        raise
    await asyncio.to_thread(Path(path).unlink, True)
    return dst


@dataclass
class StageDone:
    """The OCR stage finished: the task goes back to the queue for ``model`` with ``values`` set on its row."""

    model: str
    values: dict


async def process_receipt(
    session: AsyncSession,
    task: AITask,
    llm: LLMProvider,
    ocr: OCRProvider | None,
    rasterizer: Rasterizer | None = None,
) -> tuple[dict, float, uuid.UUID | None] | StageDone:
    """Two stages, one per model. A task that needs the OCR model reads the receipt (the PDF's text layer
    needs no model) and, when it found text, returns StageDone for the text model with the text stored on the
    task. A task that needs the text model structures the stored text, matches and creates. Early exits
    (locked PDF, no text) complete the task in the OCR stage, as before."""
    # Imported here: service imports this module lazily too (no import cycle).
    from app.ai.service import _default_category_id, _match_account

    if ocr is None and task.model == "ocr":
        raise RuntimeError("No OCR provider configured for the worker")
    receipt = (await session.execute(select(Receipt).where(Receipt.ai_task_id == task.id))).scalar_one_or_none()
    if receipt is None:
        raise ValueError(f"Receipt row missing for task {task.id}")
    user = (await session.execute(select(User).where(User.id == task.user_id))).scalar_one()

    result: dict = {"filename": receipt.original_filename}

    def done(reason: str | None, confidence: float = 0.0, linked: uuid.UUID | None = None):
        if reason:
            result["unlinked_reason"] = reason
        return result, confidence, linked

    stored_text = (await session.execute(select(AITask.ocr_text).where(AITask.id == task.id))).scalar_one()
    if task.model == "text" and stored_text is not None:
        text = stored_text
        if receipt.file_type == "pdf":
            result["is_password_protected"] = receipt.is_password_protected
            result["password_pattern"] = receipt.password_used
    else:  # ---- OCR stage (also a text-model task whose text is missing: read it again)
        if ocr is None:
            raise RuntimeError("No OCR provider configured for the worker")
        if receipt.file_type == "pdf":
            stored = await secrets_service.stored_candidates(session, task.user_id)
            read = await read_pdf(receipt.file_path, user.name, user.date_of_birth, ocr, rasterizer, stored)
            if read.secret_id is not None:
                await secrets_service.touch_used(session, task.user_id, read.secret_id)
            # An unlocked copy (typed password) reads as unprotected now; keep what the unlock recorded.
            receipt.is_password_protected = read.is_protected or receipt.is_password_protected
            receipt.password_used = read.pattern or receipt.password_used
            result["is_password_protected"] = receipt.is_password_protected
            result["password_pattern"] = receipt.password_used
            if read.locked:
                receipt.needs_password = True
                return done("pdf_locked")
            text = read.text
        else:
            image_path = await _prepare_image(session, receipt)
            text = await ocr.extract_text(image_path)
        text = text.replace("\x00", "")
        receipt.ocr_text = text[:OCR_TEXT_LIMIT]
        if not text.strip():
            return done("no_text")
        return StageDone("text", {"ocr_text": text})

    # ---- LLM pass 1 + 2
    data = await extract_structure(llm, text)
    confidence = float(data.confidence())
    result.update(
        store_name=data.store_name,
        date=None if data.date is None else data.date.isoformat(),
        total_amount=None if data.total is None else str(data.total),
        currency=data.currency,
        tax=None if data.tax is None else str(data.tax),
        discount=None if data.discount is None else str(data.discount),
        confidence=confidence,
    )
    if data.total is None:
        return done("missing_amount", confidence)

    leaf_paths = await load_leaf_paths(session, task.user_id, "expense")  # receipts are expenses (K3)
    fallback_id = leaf_paths.get(DEFAULT_CATEGORY_PATH)
    if fallback_id is None:
        fallback_id = await _default_category_id(session, task.user_id)  # raises: user lost the fallback leaf
    whole = ReceiptItem(name=data.store_name or "Receipt purchase", total=data.total)
    items = data.items or [whole]
    context = " | ".join(
        part for part in (f"Store: {data.store_name}" if data.store_name else "", " ".join(text.split())[:150]) if part
    )
    # The store's own history, then keyword rules, is a hint for the model and the answer
    # for any item the model could not place (it mapped to the fallback).
    store_default = await store_default_category(session, task.user_id, leaf_paths, data.store_name)
    paths = await categorize_items(
        llm, [i.name for i in items], leaf_paths, context=context or None, default_path=store_default
    )
    if store_default:
        paths = [store_default if p == DEFAULT_CATEGORY_PATH else p for p in paths]
    if data.items and not items_plausible(data.items, data.total):
        # Misread prices (the small model's usual failure): one component for the full
        # total, in the most common item category. The original items stay for review.
        result["items_discarded"] = True
        result["items_original"] = [{"description": i.name, "amount": str(i.total)} for i in data.items]
        items, paths = [whole], [Counter(paths).most_common(1)[0][0]]
    result["items"] = [
        {
            "description": i.name,
            "category_path": p,
            "category_id": str(leaf_paths.get(p, fallback_id)),
            "amount": str(i.total),
        }
        for i, p in zip(items, paths)
    ]
    task.parsed_result = result

    # ---- account (only from a card number printed on the receipt)
    account, _ = await _match_account(session, task.user_id, find_last_four(text))
    if account is not None:
        result["account_id"] = str(account.id)

    receipt_date = data.date or (task.created_at.date() if task.created_at else datetime.now(timezone.utc).date())
    if data.date is None:
        result["date_assumed"] = receipt_date.isoformat()

    # ---- match
    currency = data.currency or (account.currency if account else None)
    candidates = await matcher.find_candidates(
        session, task.user_id, data.total, receipt_date, currency=data.currency, account_id=account.id if account else None
    )
    decision = matcher.decide(data.total, receipt_date, candidates)

    if decision.action == "auto_merge":
        target = (await session.execute(select(Transaction).where(Transaction.id == decision.candidate.transaction_id))).scalar_one()
        try:
            await matcher.merge_receipt_into(
                session, task, target, auto=True, score=decision.score, fallback_category_id=fallback_id
            )
            return task.parsed_result, float(decision.score), None
        except matcher.MergeConflict:
            # Lost a race (target merged/discarded meanwhile): fall back to review.
            decision = matcher.MatchDecision("potential", decision.candidate, decision.score)
    if decision.action == "potential":
        task.matched_transaction_id = decision.candidate.transaction_id
        result["merge"] = {
            "merged": False,
            "score": str(decision.score),
            "tie": bool(decision.tied_ids),
            "candidate_ids": [str(i) for i in decision.tied_ids],
            "has_splits": decision.candidate.has_splits,
        }
        return result, float(decision.score), None

    # ---- new pending transaction
    if account is None:
        return done("no_account", confidence)
    currency = currency or account.currency
    if currency != account.currency:
        return done("currency_mismatch", confidence)
    components = matcher.build_components(
        [(uuid.UUID(i["category_id"]), Decimal(i["amount"]), i["description"]) for i in result["items"]],
        data.total,
        fallback_id,
    )
    tx = await tx_service.create_transaction(
        session,
        task.user_id,
        TransactionCreate(
            date=_midnight(receipt_date),
            description=(data.store_name or receipt.original_filename or "Receipt")[:500],
            total_amount=data.total,
            currency=currency,
            type="expense",
            source_account_id=account.id,
            components=[ComponentCreate(category_id=c, amount=a, description=d[:255] if d else None) for c, a, d in components],
        ),
        user.default_currency,
        status="pending_review",
        ai_source="receipt",
        ai_confidence=Decimal(str(confidence)),
        ai_task_id=task.id,
        commit=False,
    )
    return result, confidence, tx.id
