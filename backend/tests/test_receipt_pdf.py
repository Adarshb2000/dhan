"""PDF text extraction, password inference (real pdfplumber + pypdf-encrypted fixtures)."""

from pathlib import Path
from datetime import date

import pytest

from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.receipt_processor import password_candidates, read_pdf
from tests.pdf_fixtures import blank_pdf, encrypt, text_pdf

NAME, DOB = "Ramesh Kumar", date(1990, 3, 7)
BODY = "Total 250.00\nStore XYZ"


def write(tmp_path, data, name="r.pdf"):
    p = tmp_path / name
    p.write_bytes(data)
    return str(p)


def test_candidate_order_and_names():
    got = password_candidates(NAME, DOB)
    assert got == [
        ("empty", ""),
        ("dob_ddmmyyyy", "07031990"),
        ("dob_dd_mm_yyyy", "07-03-1990"),
        ("dob_yyyymmdd", "19900307"),
        ("dob_ddmm", "0703"),
        ("name_first_lower", "ramesh"),
        ("name_full_lower", "rameshkumar"),
        ("name_first_ddmm", "ramesh0703"),
        ("name_first_yyyy", "ramesh1990"),
        ("name_first4_upper_ddmm", "RAME0703"),
    ]


def test_candidates_only_from_existing_fields():
    assert [p for p, _ in password_candidates("Ramesh Kumar", None)] == ["empty", "name_first_lower", "name_full_lower"]
    assert [p for p, _ in password_candidates("", DOB)] == ["empty", "dob_ddmmyyyy", "dob_dd_mm_yyyy", "dob_yyyymmdd", "dob_ddmm"]
    # single-word name: first == full -> deduplicated, first pattern name wins
    single = password_candidates("Ramesh", None)
    assert single == [("empty", ""), ("name_first_lower", "ramesh")]


async def test_plain_pdf_extracts_text(tmp_path):
    out = await read_pdf(write(tmp_path, text_pdf(BODY)), NAME, DOB, MockOCRProvider())
    assert "Total 250.00" in out.text and "Store XYZ" in out.text
    assert not out.is_protected and out.pattern is None and not out.locked and not out.used_ocr


@pytest.mark.parametrize(
    "pattern,password",
    [
        ("dob_ddmmyyyy", "07031990"),
        ("dob_dd_mm_yyyy", "07-03-1990"),
        ("dob_yyyymmdd", "19900307"),
        ("dob_ddmm", "0703"),
        ("name_first_lower", "ramesh"),
        ("name_full_lower", "rameshkumar"),
        ("name_first_ddmm", "ramesh0703"),
        ("name_first_yyyy", "ramesh1990"),
        ("name_first4_upper_ddmm", "RAME0703"),
    ],
)
@pytest.mark.parametrize("algorithm", ["AES-128", "AES-256"])
async def test_encrypted_pdf_unlocks_and_records_pattern_name(tmp_path, pattern, password, algorithm):
    path = write(tmp_path, encrypt(text_pdf(BODY), password, algorithm))
    out = await read_pdf(path, NAME, DOB, MockOCRProvider())
    assert not out.locked and out.is_protected
    assert out.pattern == pattern  # the pattern NAME, never the literal password
    assert password not in (out.pattern or "")
    assert "Total 250.00" in out.text


async def test_empty_user_password_pdf_is_protected_with_empty_pattern(tmp_path):
    out = await read_pdf(write(tmp_path, encrypt(text_pdf(BODY), "")), NAME, DOB, MockOCRProvider())
    assert out.is_protected and out.pattern == "empty" and "Total" in out.text


async def test_unknown_password_is_locked(tmp_path):
    out = await read_pdf(write(tmp_path, encrypt(text_pdf(BODY), "not-guessable-9")), NAME, DOB, MockOCRProvider())
    assert out.locked and out.is_protected and out.pattern is None and out.text == ""


async def test_textless_pdf_falls_through_to_ocr(tmp_path):
    ocr = MockOCRProvider(default="OCR TEXT 250.00")
    calls = []

    def fake_rasterizer(pdf_path, password, out_dir):
        calls.append((pdf_path, password, out_dir))
        p = f"{out_dir}/page-1.png"
        Path(p).write_bytes(b"\x89PNG")
        return [p]

    path = write(tmp_path, blank_pdf())
    out = await read_pdf(path, NAME, DOB, ocr, fake_rasterizer)
    assert out.used_ocr and out.text == "OCR TEXT 250.00"
    assert len(ocr.calls) == 1 and ocr.calls[0].endswith("page-1.png")
    assert calls[0][0] == path and calls[0][1] is None
    import os

    assert not os.path.exists(calls[0][2])  # temp dir cleaned up


async def test_unlocked_textless_pdf_rasterises_with_the_password(tmp_path):
    seen = []

    def fake(pdf_path, password, out_dir):
        seen.append(password)
        return []

    out = await read_pdf(write(tmp_path, encrypt(blank_pdf(), "ramesh")), NAME, DOB, MockOCRProvider(), fake)
    assert seen == ["ramesh"] and out.pattern == "name_first_lower" and out.used_ocr


async def test_corrupt_pdf_raises(tmp_path):
    with pytest.raises(Exception):
        await read_pdf(write(tmp_path, b"%PDF-1.4 garbage"), NAME, DOB, MockOCRProvider())
