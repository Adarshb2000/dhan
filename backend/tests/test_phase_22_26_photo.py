"""Phase 22.26 (photo orientation) - a photo is read as stored, and once more upright only when that shows no date.

The photos are blank pictures with an EXIF tag and the OCR is a fake that looks at the shape of the picture it is given."""

import io
import tempfile
from datetime import date, time
from time import monotonic

import pytest
from PIL import Image
from sqlalchemy import select

from app.ai.ocr.base import OCRError
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.processing import recheck_review
from app.ai.receipt_processor import (
    PdfExtraction,
    combine_readings,
    read_photo,
    remove_leftover_copies,
    second_print_time,
    split_second_reading,
    upright_copy,
    verified_date,
)
from app.ai.worker_main import run_once
from app.models import Receipt
from tests.pdf_fixtures import text_pdf
from tests.test_phase_22_26 import BILL, ITEMS, NO_HEADER, SEEN, bank, set_added
from tests.test_receipt_flow import acct, add_receipt, data_dir, llm_for, maker, task_of, uid  # noqa: F401

ADDED = "\n[second reading] Date: 18-12-26 08:56 PM"
FD = """FIXED DEPOSIT ADVICE
Deposit Account Number 50301234567890
Principal Amount Rs. 100000.00
Maturity Amount Rs. 107186.00
Rate of Interest 7.00 %
Maturity Date as per certificate"""


def photo(orientation=6, fmt="JPEG", size=(40, 30)) -> bytes:
    """Stored wide; a tag of 5 to 8 makes it tall when upright. The top left corner is red."""
    image = Image.new("RGB", size, "white")
    image.paste("red", (0, 0, 10, 10))
    exif = Image.Exif()
    if orientation is not None:
        exif[0x0112] = orientation
    out = io.BytesIO()
    image.save(out, fmt, exif=exif)
    return out.getvalue()


class Eyes:
    """Returns ``stored`` for the wide picture and ``upright`` for a tall one, and remembers what it saw."""

    def __init__(self, stored, upright):
        self.texts, self.seen = {"wide": stored, "tall": upright}, []

    async def extract_text(self, path):
        with Image.open(path) as image:
            way = "tall" if image.height > image.width else "wide"
            assert way == "wide" or image.getexif().get(0x0112, 1) == 1  # never turned twice
        self.seen.append(way)
        if isinstance(self.texts[way], Exception):
            raise self.texts[way]
        return self.texts[way]


def saved(tmp_path, content, name="p.jpg") -> str:
    path = tmp_path / name
    path.write_bytes(content)
    return str(path)


# ------------------------------------------------------------------ which pictures are turned


@pytest.mark.parametrize("orientation, corner", [(3, (39, 29)), (6, (29, 0)), (8, (0, 39))])
@pytest.mark.parametrize("fmt", ["JPEG", "PNG"])
def test_upright_copy_turns_the_pixels_and_drops_the_tag(tmp_path, orientation, corner, fmt):
    out = upright_copy(saved(tmp_path, photo(orientation, fmt)), str(tmp_path))
    with Image.open(out) as image:
        assert image.format == fmt and image.getexif().get(0x0112, 1) == 1
        assert image.size == ((40, 30) if orientation == 3 else (30, 40))
        red, green, _ = image.convert("RGB").getpixel(corner)
        assert red > 200 and green < 80


@pytest.mark.parametrize("content", [photo(None), photo(1), photo(0), photo(9), photo(6)[:200], b"\xff\xd8\xff\xe0" + b"0" * 20])
def test_no_tag_a_bad_tag_or_a_broken_picture_is_left_alone(tmp_path, content):
    assert upright_copy(saved(tmp_path, content), str(tmp_path)) is None


# ------------------------------------------------------------------ how often it is read


async def test_an_untagged_photo_is_read_once(tmp_path):
    for orientation in (None, 1):
        eyes = Eyes(NO_HEADER, "never")
        assert await read_photo(saved(tmp_path, photo(orientation)), eyes) == NO_HEADER
        assert eyes.seen == ["wide"]


async def test_the_first_read_gets_the_stored_file_itself(tmp_path):
    path, ocr = saved(tmp_path, photo()), MockOCRProvider(BILL)
    assert await read_photo(path, ocr) == BILL and ocr.calls == [path]


async def test_a_date_in_the_first_reading_ends_it(tmp_path):
    path = saved(tmp_path, photo())
    for text in (BILL, "Shop\nDate: 18/12/2026\nTotal 10.00", "Shop\n18/12/2026\nTotal 10.00"):  # the last has no label
        eyes = Eyes(text, "never")
        assert await read_photo(path, eyes) == text and eyes.seen == ["wide"]


async def test_a_deposit_advice_is_never_read_twice(tmp_path):
    eyes = Eyes(FD, BILL)
    assert await read_photo(saved(tmp_path, photo()), eyes) == FD and eyes.seen == ["wide"]


async def test_no_date_as_stored_takes_the_date_and_clock_of_the_upright_reading(tmp_path):
    eyes = Eyes(NO_HEADER, BILL.replace("Asha Medicos", "A5ha Med"))
    text = await read_photo(saved(tmp_path, photo()), eyes)
    assert eyes.seen == ["wide", "tall"]
    assert text == NO_HEADER + ADDED  # shop, items and total stay the first reading's
    assert verified_date(None, text) == date(2026, 12, 18)


async def test_a_due_date_alone_is_not_the_receipts_date(tmp_path):
    eyes = Eyes(NO_HEADER + "\nDue date: 25/12/2026", BILL)
    text = await read_photo(saved(tmp_path, photo()), eyes)
    assert eyes.seen == ["wide", "tall"] and verified_date(date(2026, 12, 25), text) == date(2026, 12, 18)


async def test_a_failed_second_read_leaves_the_first(tmp_path, monkeypatch):
    path = saved(tmp_path, photo())
    assert await read_photo(path, Eyes(NO_HEADER, OCRError("down"))) == NO_HEADER
    monkeypatch.setattr("app.ai.receipt_processor.tempfile.mkdtemp", lambda **_: (_ for _ in ()).throw(OSError("disk full")))
    assert await read_photo(path, Eyes(NO_HEADER, BILL)) == NO_HEADER
    with pytest.raises(OCRError):  # the first read failing fails the task, as before
        await read_photo(path, Eyes(OCRError("down"), BILL))


@pytest.mark.parametrize("second", [BILL, OCRError("down")])
async def test_no_copy_of_the_photo_is_left_behind(tmp_path, monkeypatch, second):
    path, tmp = saved(tmp_path, photo()), tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    eyes = Eyes(NO_HEADER, second)
    await read_photo(path, eyes)
    assert eyes.seen == ["wide", "tall"] and list(tmp.iterdir()) == []


def test_copies_left_by_a_killed_worker_are_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    for name in ("paisa-photo-a", "paisa-pdf-b", "paisa-stmt-c", "other"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "upright.jpg").write_bytes(b"x")
    assert remove_leftover_copies() == 3
    assert [p.name for p in tmp_path.iterdir()] == ["other"]


async def test_a_bill_that_prints_the_marker_cannot_pass_for_a_second_reading(tmp_path):
    for printed in (NO_HEADER + ADDED, NO_HEADER + ADDED.replace("second", "sec\x00ond")):
        eyes = Eyes(printed, "never")
        text = await read_photo(saved(tmp_path, photo()), eyes)
        assert eyes.seen == ["wide"] and split_second_reading(text) == (text, "")
        assert verified_date(None, text) == date(2026, 12, 18)  # a date like any other printed one


# ------------------------------------------------------------------ two readings


@pytest.mark.parametrize(
    "stored",
    [
        "", NO_HEADER, "gibberish",
        BILL.replace("429.00", "529.00"),  # another total: another bill, or a misread one
        BILL + "\nGRAND TOTAL 900.00",  # it also sees a second, larger bill
        "Asha Medicos\n18-12-26 08:56 PM",  # no total to compare
        BILL + "\nDate: 17-12-26",  # two dates
        BILL.replace("18-12-26 08:56 PM", "Valid till 18-12-26 08:56 PM"),
    ],
)
def test_a_second_reading_that_adds_nothing_sure_changes_nothing(stored):
    assert combine_readings(NO_HEADER, stored) == NO_HEADER


def test_the_total_is_compared_however_it_is_printed():
    for first, second in (
        ("Shop\nTotal 250", "Date: 18/12/26\nTOTAL : Rs.250.00"),
        ("Shop\nRs.1,250.00", "Date: 18/12/26\nNet Payable \u20b91250"),
        ("Shop\nTea 40.00\nCake 90.00\n130.00", "Date: 18/12/26\nTotal 130.00"),
    ):
        assert combine_readings(first, second) == f"{first}\n[second reading] Date: 18/12/26"
    assert combine_readings("Shop\nTotal 3 items", "Date: 18/12/26\nTotal 3 items") == "Shop\nTotal 3 items"


def test_a_reprint_time_is_not_taken():
    assert combine_readings("S\nTotal 10.00", "Total 10.00\nReprinted on date 18/12/26 10:15") == "S\nTotal 10.00\n[second reading] Date: 18/12/26"


@pytest.mark.parametrize("gap", range(0, 30))
def test_a_wide_gap_never_turns_pm_into_am(gap):
    added = split_second_reading(combine_readings("S\nTotal 10.00", f"Total 10.00\nDate: 18-12-26{' ' * gap}08:56 PM"))[1]
    assert "18-12-26" in added and second_print_time(added, date(2026, 12, 18), "INR") in (time(20, 56), None)


def test_a_first_reading_without_a_digit_has_nothing_to_lose():
    assert combine_readings("", BILL) == BILL and combine_readings("Asha", BILL) == BILL
    assert combine_readings("Asha", "blur") == "Asha" and combine_readings("", "") == ""


def test_the_added_line_is_split_off_again_with_its_clock():
    day = date(2026, 12, 18)
    assert split_second_reading(combine_readings(NO_HEADER, BILL)) == (NO_HEADER, ADDED)
    assert second_print_time(ADDED, day, "INR") == time(20, 56)
    assert second_print_time(ADDED, date(2026, 12, 17), "INR") is None  # the receipt got another date: not its clock
    assert second_print_time("\n[second reading] Date: 18/12/26", day, None) is None
    for text in ("", BILL, "Date: 18-12-26 08:56 PM", f"S{ADDED}\nTotal 10.00"):  # not at the very end: a bill's own text
        assert split_second_reading(text) == (text, "") and second_print_time("", day, None) is None


def test_hostile_text_is_compared_in_bounded_time():
    for junk in ("total" + " " * 100_000, "total " * 20_000, "1," * 50_000, "rs." * 30_000, "total" + ":|=" * 30_000, "9" * 100_000):
        start = monotonic()
        combine_readings(f"1 {junk}", f"{junk}\nDate: 18/12/26")
        assert monotonic() - start < 3


# ------------------------------------------------------------------ through the worker


async def upload(maker, user_auth, data_dir, content=None):  # noqa: F811
    tid = await add_receipt(maker, uid(user_auth), data_dir, content=content or photo())
    await set_added(maker, tid, SEEN)
    return tid


async def stored_text(maker, tid):  # noqa: F811
    async with maker() as s:
        return (await s.execute(select(Receipt.ocr_text).where(Receipt.ai_task_id == tid))).scalar_one()


async def test_both_reads_are_one_ocr_stage_and_the_bill_merges(client, user_auth, acct, maker, data_dir):  # noqa: F811
    tx = await bank(maker, user_auth, acct)
    tid = await upload(maker, user_auth, data_dir)
    eyes, llm = Eyes(NO_HEADER, BILL), llm_for(total="429.00", day=None, store="Asha Medicos", time=None, items=ITEMS)  # the model sees no date and no time
    assert await run_once(maker, "w1", llm, eyes) is True
    task = await task_of(maker, tid)
    assert (task.status, task.model, llm.calls, eyes.seen) == ("queued", "text", [], ["wide", "tall"])
    assert await run_once(maker, "w1", llm, eyes) is True
    task = await task_of(maker, tid)
    assert eyes.seen == ["wide", "tall"]  # the text stage never goes back to the OCR model
    assert task.parsed_result["date"] == "2026-12-18" and task.parsed_result["printed_time"] == "20:56"
    assert all("second reading" not in str(call) and "18-12-26" not in str(call) for call in llm.calls) and llm.calls
    assert task.matched_transaction_id == tx and task.parsed_result["merge"]["auto"] is True


async def test_a_pdf_that_ends_with_the_marker_is_read_whole(client, user_auth, acct, maker, data_dir, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.ai.receipt_processor.extract_pdf_text", lambda *_: PdfExtraction(text=NO_HEADER + ADDED))
    tid = await add_receipt(maker, uid(user_auth), data_dir, filename="r.pdf", content=text_pdf("x"), ftype="pdf")
    await set_added(maker, tid, SEEN)
    llm, ocr = llm_for(total="429.00", day=None, store="Asha Medicos", time=None, items=ITEMS), MockOCRProvider("never")
    for _ in range(2):
        await run_once(maker, "w1", llm, ocr)
    task = await task_of(maker, tid)
    assert ocr.calls == [] and any("[second reading]" in str(call) for call in llm.calls)  # the model sees every line
    assert task.parsed_result["date"] == "2026-12-18" and "printed_time" not in task.parsed_result  # the model gave no time


async def test_the_stored_text_keeps_the_date_for_check_review_again(client, user_auth, acct, maker, data_dir):  # noqa: F811
    tid = await upload(maker, user_auth, data_dir)
    llm = llm_for(total="429.00", day=None, store="Asha Medicos", time=None, items=ITEMS)
    for _ in range(2):
        await run_once(maker, "w1", llm, Eyes(NO_HEADER, BILL))
    assert (await stored_text(maker, tid)).endswith(ADDED)
    async with maker() as s:
        await recheck_review(s, uid(user_auth))
    assert (await task_of(maker, tid)).parsed_result["date"] == "2026-12-18"


async def test_a_crash_between_the_reads_starts_the_stage_again(client, user_auth, acct, maker, data_dir):  # noqa: F811
    tid = await upload(maker, user_auth, data_dir)
    with pytest.raises(KeyboardInterrupt):  # the process dies in the second read
        class Dies(Eyes):
            async def extract_text(self, path):
                if self.seen:
                    raise KeyboardInterrupt
                return await super().extract_text(path)

        await run_once(maker, "w1", llm_for(), Dies(NO_HEADER, BILL))
    task = await task_of(maker, tid)
    assert (task.status, task.model) == ("processing", "ocr") and await stored_text(maker, tid) is None
    from app.ai import queue

    async with maker() as s:
        assert await queue.recover_stale_tasks(s, "w2", True) == 1
    eyes = Eyes(NO_HEADER, BILL)
    await run_once(maker, "w2", llm_for(), eyes)
    assert eyes.seen == ["wide", "tall"] and (await task_of(maker, tid)).model == "text"
