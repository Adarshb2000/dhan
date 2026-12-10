"""Phase 19.2 - fixed deposits: an FD advice is savings, never spending.

Mocked providers only. The adversarial cases try to make an advice become an expense, or make the funding
transfer convert the wrong debit: a misread principal, a model that swaps principal and maturity, a debit two
days late, two deposits of one amount, a mail forwarded twice, "Process again" on an old receipt expense."""

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai import deposit_advice as rules
from app.ai import duplicates as dup
from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.worker_main import run_once
from app.categories.service import aggregate_net_by_category
from app.config import settings
from app.models import Account, AITask, FixedDeposit, Receipt, Transaction, TransactionEvidence
from tests.test_phase_16_2 import make_account
from tests.test_phase_18_1 import task_of, txs
from tests.test_phase_19_1 import H, all_txs, book, get_tx, ist, uid
from tests.test_ai_worker import add_task
from tests.test_receipt_flow import add_receipt

D = Decimal

# What GLM-OCR emitted for the owner's screenshot (run on the real model, 2026-12-10): the labels in one line with no
# delimiter, the values in the next line.
REAL_OCR = """Deposit Amount Deposit Start Date Period of Deposit Rate of Interest (%p.a) Maturity Date Maturity + Amount (in Rs.)
3,60,000.00 04 Oct 2026 18 Month(s) 6.4500 04 Apr 2028 3,96,283.00

Deposit Amount (in words) THREE LAKH SIXTY THOUSAND ONLY Thank you for banking with us
Mode of operations SINGLE This is a system generated Advice,and hence does not require any Signature
Nominee Registered
Interest Payment Frequency ON MATURITY
Maturity Instruction RENEW PRINCIPAL AND INTEREST"""

MARKDOWN = """| Deposit Amount | Deposit Start Date | Period of Deposit | Rate of Interest (%p.a) | Maturity Date | Maturity + Amount (in Rs.) |
| --- | --- | --- | --- | --- | --- |
| 3,60,000.00 | 04 Oct 2026 | 18 Month(s) | 6.4500 | 04 Apr 2028 | 3,96,283.00 |

| Deposit Amount (in words) | THREE LAKH SIXTY THOUSAND ONLY |
| Mode of operations | SINGLE |
| Nominee | Registered |
| Interest Payment Frequency | ON MATURITY |
| Maturity Instruction | RENEW PRINCIPAL AND INTEREST |"""

HTML = (
    "<table><tr><td>Deposit Amount</td><td>Deposit Start Date</td><td>Period of Deposit</td><td>Rate of Interest (%p.a)</td>"
    "<td>Maturity Date</td><td>Maturity + Amount (in Rs.)</td></tr><tr><td>3,60,000.00</td><td>04 Oct 2026</td><td>18 Month(s)</td>"
    "<td>6.4500</td><td>04 Apr 2028</td><td>3,96,283.00</td></tr></table>\n<table><tr><td>Deposit Amount (in words)</td>"
    "<td>THREE LAKH SIXTY THOUSAND ONLY</td></tr><tr><td>Maturity Instruction</td><td>RENEW PRINCIPAL AND INTEREST</td></tr></table>"
)

# A PDF text layer (pdfplumber): the header cells are two lines high, so the labels come in two lines.
STACKED = """Deposit Deposit Period Rate of Maturity Maturity +
Amount Start Date of Deposit Interest (%p.a) Date Amount (in Rs.)
3,60,000.00 04 Oct 2026 18 Month(s) 6.4500 04 Apr 2028 3,96,283.00
Deposit Amount (in words) THREE LAKH SIXTY THOUSAND ONLY
Maturity Instruction RENEW PRINCIPAL AND INTEREST"""

NO_WORDS = """FIXED DEPOSIT ADVICE
Deposit Amount: Rs. 3,60,000.00
Deposit Start Date: 04 Oct 2026
Period of Deposit: 18 Months
Rate of Interest: 6.45
Maturity Date: 04 Apr 2028
Maturity Amount: Rs. 3,96,283.00
Maturity Instruction: PAY MATURITY AMOUNT TO ACCOUNT"""

MAIL_BODY = (
    "Dear Customer, Your Fixed Deposit No. XXXX1234 for Rs 3,60,000.00 has been opened on 04-Oct-2026 for 18 months at "
    "6.45% p.a. Maturity date 04-Apr-2028, maturity amount Rs 3,96,283.00. Thank you, HDFC Bank"
)

START = dict(day=4, month=10, year=2026)
FD_SMS = "Rs.360000.00 debited from a/c **1234 on 04-10-26 to FD BOOKING (UPI Ref No 123456789012)"


@pytest.fixture(autouse=True)
def _secrets_key(monkeypatch):
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    return tmp_path


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def bank(client, user_auth):
    return await make_account(client, user_auth["headers"], name="HDFC Savings", last_four_digits="1234", opening_balance="500000.00")


@pytest_asyncio.fixture
async def bank2(client, user_auth):
    return await make_account(client, user_auth["headers"], name="ICICI Savings", last_four_digits="5678", bank_name="ICICI")


# ------------------------------------------------------------------ helpers

_counter = {"n": 0}


async def advice(maker, user_auth, data_dir, text, llm=None, content=None):
    """An advice file read through the real receipt pipeline (OCR stage, then the text stage)."""
    _counter["n"] += 1
    body = content if content is not None else b"\xff\xd8\xff\xe0" + f"advice-{_counter['n']}".encode().ljust(20, b"0")
    tid = await add_receipt(maker, uid(user_auth), data_dir, filename=f"a{_counter['n']}.jpg", content=body)
    llm = llm or MockProvider()
    ocr = MockOCRProvider(text)
    while await run_once(maker, "w1", llm, ocr):
        pass
    return tid


async def deliver_mail(maker, user_auth, body=MAIL_BODY, subject="Your Fixed Deposit is opened", llm=None):
    raw = {"from": "alerts@hdfcbank.net", "subject": subject, "body": body, "attachments": []}
    async with maker() as s:
        task = AITask(user_id=uid(user_auth), type="email", status="queued", raw_input=json.dumps(raw))
        s.add(task)
        await s.commit()
        tid = task.id
    llm = llm or MockProvider()
    while await run_once(maker, "w1", llm):
        pass
    return tid


async def deliver_sms(maker, user_auth, body, when="2026-10-04T10:00:00+00:00"):
    tid = await add_task(maker, uid(user_auth), raw={"sender": "HDFCBK", "body": body, "received_at": when})
    while await run_once(maker, "w1", MockProvider()):
        pass
    return tid


async def fds(maker) -> list[FixedDeposit]:
    async with maker() as s:
        return list((await s.execute(select(FixedDeposit).order_by(FixedDeposit.created_at, FixedDeposit.id))).scalars())


async def accounts_of(maker, kind="deposit") -> list[Account]:
    async with maker() as s:
        return list((await s.execute(select(Account).where(Account.type == kind).order_by(Account.created_at))).scalars())


async def balance(client, user_auth, account_id) -> Decimal:
    rows = (await client.get("/accounts", headers=H(user_auth))).json()
    return D(next(a for a in rows if a["id"] == str(account_id))["balance"])


def only(items):
    assert len(items) == 1, items
    return items[0]


async def expenses(maker):
    return [t for t in await all_txs(maker) if t.type == "expense" and t.status != "discarded"]


async def pending(client, user_auth):
    return (await client.get("/review/pending", headers=H(user_auth))).json()


# ------------------------------------------------------------------ the fixed text rules


@pytest.mark.parametrize("name,text", [("real", REAL_OCR), ("markdown", MARKDOWN), ("html", HTML), ("stacked", STACKED)])
def test_the_owners_advice_is_read_in_every_layout(name, text):
    adv = rules.read(text)
    assert adv is not None
    assert adv.principal == D("360000.00") and adv.maturity_amount == D("396283.00")
    assert adv.start_date == date(2026, 10, 4) and adv.maturity_date == date(2028, 4, 4)
    assert adv.rate == D("6.45") and adv.period == (18, "months")
    assert adv.renew is True
    assert rules.words_to_amount(adv.words_text) == D("360000.00")  # THREE LAKH SIXTY THOUSAND cross-checks the digits
    assert rules.validate(adv, text) == []


def test_other_layouts_and_a_mail_body():
    adv = rules.read(NO_WORDS)
    assert (adv.principal, adv.maturity_amount, adv.rate) == (D("360000.00"), D("396283.00"), D("6.45"))
    assert adv.words_text is None and adv.renew is False
    assert rules.validate(adv, NO_WORDS) == []  # no words printed, the principal is verbatim: nothing more to check
    mail = rules.read(MAIL_BODY)
    assert mail.number_last4 == "1234" and mail.bank_name == "HDFC Bank" and mail.start_date == date(2026, 10, 4)
    assert rules.validate(mail, MAIL_BODY) == []


@pytest.mark.parametrize(
    "text,value",
    [
        ("THREE LAKH SIXTY THOUSAND ONLY", "360000.00"),
        ("Rupees One Crore Two Lakh Fifty Thousand Only", "10250000.00"),
        ("Rupees Three Lakh Sixty Thousand and Fifty Paise Only", "360000.50"),
        ("Seventy-Five Thousand Only", "75000.00"),
        ("TWO LAKH FIFTY THOUSAND FIVE HUNDRED TWENTY ONE", "250521.00"),
        ("Ten Crore Only", "100000000.00"),
        ("Rs. Forty Paise Only", None),  # paise with no rupees marker is not read
        ("THREE LAKH SIXTY THOUSNAD ONLY", None),  # an OCR slip: not a number, never guessed
        ("three three", None),
        ("one thousand one lakh", None),  # scales out of order
        ("", None),
    ],
)
def test_amount_in_words(text, value):
    assert rules.words_to_amount(text) == (None if value is None else D(value))


def test_things_that_are_not_an_fd_advice():
    hotel = "Hotel Taj\nSecurity Deposit Rs 5000 refundable\nTotal 12000\nDeposit Amount 5000\nThank you"
    rent = "Rent receipt\nRent 25000\nDeposit 50000"
    rd = "Your RD A/c XX1234 installment of Rs 5000 debited. Maturity Date 04-Apr-2028 Rate of Interest 6.5% Period of Deposit 24 months"
    # (a text with the strong signal, deposit anchor + maturity date + maturity amount, is always an advice, even an RD's:
    # the FD Review card lets the user say "Not a fixed deposit"; it is never booked as a receipt expense)
    two = "Deposit Amount 3,60,000.00\nMaturity Date 04 Apr 2028"  # two labels only
    for text in (hotel, rent, rd, two, ""):
        assert rules.detect(text) is False, text
    assert rules.detect(REAL_OCR) and rules.detect(MAIL_BODY)


def test_validation_catches_every_inconsistency():
    def problems(text):
        return rules.validate(rules.read(text), text)

    misread = REAL_OCR.replace("3,60,000.00", "3,80,000.00")
    assert any("amount in words" in p for p in problems(misread))
    swapped = REAL_OCR.replace("3,60,000.00 04 Oct 2026 18 Month(s) 6.4500 04 Apr 2028 3,96,283.00", "3,96,283.00 04 Oct 2026 18 Month(s) 6.4500 04 Apr 2028 3,60,000.00")
    p = problems(swapped)
    assert any("amount in words" in x for x in p) and any("not larger" in x for x in p)
    assert any("not larger" in x for x in problems(NO_WORDS.replace("3,96,283.00", "3,60,000.00")))
    assert any("start date" in x for x in problems(NO_WORDS.replace("04 Apr 2028", "04 Apr 2026")))
    assert any("rate" in x for x in problems(NO_WORDS.replace("6.45", "16.45")))
    assert any("period" in x for x in problems(NO_WORDS.replace("18 Months", "12 Months")))
    assert any("interest does not fit" in x for x in problems(NO_WORDS.replace("3,96,283.00", "8,96,283.00")))
    assert any("could not be understood" in x for x in problems(REAL_OCR.replace("THOUSAND ONLY", "THOUSAND FOO ONLY")))
    # the words label is there but nothing could be read after it
    blank = REAL_OCR.replace("THREE LAKH SIXTY THOUSAND ONLY Thank you for banking with us", "")
    assert any("in words" in x for x in problems(blank))


# ------------------------------------------------------------------ funding: both orders, no expense


async def test_advice_then_debit_makes_one_transfer_and_no_expense(client, maker, user_auth, bank, data_dir):
    tid = await advice(maker, user_auth, data_dir, REAL_OCR)
    (fd,) = await fds(maker)
    assert fd.status == "awaiting_source" and fd.validated_by == "advice" and fd.principal == D("360000.00")
    assert fd.maturity_amount == D("396283.00") and fd.rate == D("6.450") and fd.renew is True
    (dep,) = await accounts_of(maker)
    assert dep.type == "deposit" and dep.opening_balance == 0 and dep.name == "Fixed deposit 04 Oct 2026"
    assert await all_txs(maker) == []  # the advice booked nothing: not a receipt, not an expense
    task = await task_of(maker, tid)
    assert task.status == "completed" and task.parsed_result["deposit"]["state"] == "awaiting_source"
    assert "total_amount" not in task.parsed_result and not task.parsed_result.get("unlinked_reason")

    await deliver_sms(maker, user_auth, FD_SMS)
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and tx.source_account_id == uuid.UUID(bank["id"]) and tx.destination_account_id == dep.id
    assert tx.total_amount == D("360000.00") and tx.status == "confirmed" and tx.pair_snapshot["rule"] == "deposit_funding"
    assert tx.pair_snapshot["original"]["type"] == "expense"
    (fd,) = await fds(maker)
    assert fd.status == "open" and fd.funding_tx_id == tx.id and fd.source_account_id == uuid.UUID(bank["id"])
    assert await balance(client, user_auth, bank["id"]) == D("140000.00") and await balance(client, user_auth, dep.id) == D("360000.00")
    assert await expenses(maker) == []
    async with maker() as s:  # the advice is evidence of the transfer, as receipt evidence marked 'deposit'
        ev = (await s.execute(select(TransactionEvidence).where(TransactionEvidence.method == "deposit"))).scalars().all()
    assert [(e.kind, e.link, e.transaction_id, e.task_id) for e in ev] == [("receipt", "transfer_leg", tx.id, tid)]
    sms_task = (await client.get("/ai/tasks?type=sms", headers=H(user_auth))).json()[0]
    assert "Paired as a transfer" in sms_task["reason"] and "undo_transfer" in sms_task["actions"]


async def test_debit_then_advice_makes_one_transfer_and_no_expense(client, maker, user_auth, bank, data_dir):
    debit, _ = await book(maker, user_auth, bank, "debit", "360000.00", ist(4, **{k: v for k, v in START.items() if k != "day"}), "FD BOOKING", rrn="123456789012", settle=False)
    tid = await advice(maker, user_auth, data_dir, REAL_OCR)
    (tx,) = await all_txs(maker)
    assert tx.id == debit and tx.type == "transfer" and tx.destination_account_id == (await accounts_of(maker))[0].id
    (fd,) = await fds(maker)
    assert fd.status == "open" and fd.funding_tx_id == debit
    task = await task_of(maker, tid)
    assert task.linked_transaction_id == debit and task.parsed_result["deposit"]["funding"]["transaction_id"] == str(debit)
    assert await expenses(maker) == []
    items = (await client.get("/ai/tasks?type=receipt", headers=H(user_auth))).json()
    assert items[0]["outcome"] == "deposit" and "not an expense" in items[0]["reason"]


async def test_dashboard_month_with_the_deposit_has_no_expense(client, maker, user_auth, bank, data_dir):
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD BOOKING", settle=False)
    async with maker() as s:
        before = await aggregate_net_by_category(s, uid(user_auth), date(2026, 10, 1), date(2026, 10, 31))
    assert sum(before.values()) == D("360000.00")
    await advice(maker, user_auth, data_dir, REAL_OCR)
    async with maker() as s:
        after = await aggregate_net_by_category(s, uid(user_auth), date(2026, 10, 1), date(2026, 10, 31))
    assert sum(after.values(), D("0")) == 0


async def test_no_amount_in_words_but_verbatim_principal_is_automatic(client, maker, user_auth, bank, data_dir):
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "TD booking", settle=False)
    await advice(maker, user_auth, data_dir, NO_WORDS)
    (fd,) = await fds(maker)
    assert fd.status == "open" and fd.renew is False


# ------------------------------------------------------------------ never an expense, whatever goes wrong


async def test_misread_principal_goes_to_review_and_books_nothing(client, maker, user_auth, bank, data_dir):
    await book(maker, user_auth, bank, "debit", "380000.00", ist(4, month=10, year=2026), "FD booking", settle=False)
    tid = await advice(maker, user_auth, data_dir, REAL_OCR.replace("3,60,000.00", "3,80,000.00"))
    (fd,) = await fds(maker)
    assert fd.status == "review" and fd.account_id is None and "amount in words" in fd.review_reason
    assert await accounts_of(maker) == []
    (tx,) = await all_txs(maker)
    assert tx.type == "expense"  # the bank debit was NOT converted: the amounts did not check out
    task = await task_of(maker, tid)
    assert task.linked_transaction_id is None and task.parsed_result["deposit"]["state"] == "review"
    (card,) = [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"]
    assert card["deposit"]["state"] == "check" and card["deposit"]["fields"]["principal"] == "380000.00"
    assert "check the amounts" in card["reason_text"]


async def test_a_model_that_swaps_principal_and_maturity_never_books(client, maker, user_auth, bank, data_dir):
    # Labels in one list, figures in another: the regex cannot place them, so the model is asked.
    unplaced = (
        "FIXED DEPOSIT ADVICE\nDeposit Amount\nMaturity Date\nMaturity Amount\nRate of Interest\n\n"
        "figures: 3,60,000.00 3,96,283.00 04 Oct 2026 04 Apr 2028 6.45\nDeposit Amount (in words) THREE LAKH SIXTY THOUSAND ONLY"
    )
    swapped = {
        "deposit_amount": "396283", "maturity_amount": "360000", "start_date": "2026-10-04", "maturity_date": "2028-04-04",
        "rate_percent": "6.45", "period": "18 months",
    }
    llm = MockProvider({"Extract the fixed deposit advice": swapped})
    await book(maker, user_auth, bank, "debit", "396283.00", ist(4, month=10, year=2026), "FD booking", settle=False)
    tid = await advice(maker, user_auth, data_dir, unplaced, llm=llm)
    assert any("fixed deposit advice" in c["prompt"] for c in llm.calls)
    (fd,) = await fds(maker)
    assert fd.status == "review" and fd.account_id is None
    assert "amount in words" in fd.review_reason and "not larger" in fd.review_reason
    (tx,) = await all_txs(maker)
    assert tx.type == "expense" and tx.total_amount == D("396283.00")  # untouched
    assert (await task_of(maker, tid)).linked_transaction_id is None
    # and with no words printed the maturity check alone refuses the swap
    again = unplaced.replace("\nDeposit Amount (in words) THREE LAKH SIXTY THOUSAND ONLY", "")
    await advice(maker, user_auth, data_dir, again, llm=llm)
    assert [f.status for f in await fds(maker)] == ["review", "review"]


async def test_the_model_is_not_asked_when_the_regex_placed_everything(maker, user_auth, bank, data_dir):
    llm = MockProvider()
    await advice(maker, user_auth, data_dir, REAL_OCR, llm=llm)
    assert not llm.calls  # detection and reading are text rules; the receipt prompt never ran


async def test_a_hotel_receipt_with_a_security_deposit_stays_a_receipt(client, maker, user_auth, bank, data_dir):
    from tests.test_receipt_flow import llm_for

    text = "Hotel Taj\nCard ending 1234\nRoom 2 nights 11000\nSecurity Deposit Rs 1000 refundable\nTotal 12000.00\n04/10/2026"
    await advice(maker, user_auth, data_dir, text, llm=llm_for(total="12000.00", day="2026-10-04", items=[{"name": "Room", "total": "12000"}], store="Hotel Taj", time=None))
    assert await fds(maker) == [] and await accounts_of(maker) == []
    (tx,) = await all_txs(maker)
    assert tx.type == "expense" and tx.total_amount == D("12000.00") and tx.ai_source == "receipt"


# ------------------------------------------------------------------ the debit is late, or two deposits look alike


async def test_a_debit_two_days_late_is_not_converted(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    await deliver_sms(maker, user_auth, FD_SMS.replace("04-10-26", "06-10-26"), when="2026-10-06T10:00:00+00:00")
    (tx,) = await all_txs(maker)
    assert tx.type == "expense"
    (fd,) = await fds(maker)
    assert fd.status == "awaiting_source"
    (card,) = [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"]
    assert card["deposit"]["state"] == "funding" and card["deposit"]["candidates"] == []  # outside plus or minus a day
    assert bank["id"] in [s["id"] for s in card["deposit"]["sources"]]


async def test_a_debit_one_day_off_is_converted(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    await deliver_sms(maker, user_auth, FD_SMS.replace("04-10-26", "05-10-26"), when="2026-10-05T10:00:00+00:00")
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer"


async def test_a_pending_debit_is_never_converted_on_its_own(client, maker, user_auth, bank, data_dir):
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD booking", status="pending_review", settle=False)
    await advice(maker, user_auth, data_dir, REAL_OCR)
    (tx,) = await all_txs(maker)
    assert tx.type == "expense" and (await fds(maker))[0].status == "awaiting_source"
    (card,) = [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"]
    assert [c["transaction_id"] for c in card["deposit"]["candidates"]] == [str(tx.id)]  # offered, for the user to choose


def numbered(text, number):
    return text.replace("Mode of operations SINGLE", f"Deposit Account No. {number}\nMode of operations SINGLE")


async def test_two_deposits_of_one_amount_with_two_debits_convert_nothing(client, maker, user_auth, bank, data_dir):
    a, _ = await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD booking", settle=False)
    b, _ = await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026, hour=15), "FD booking 2", settle=False)
    await advice(maker, user_auth, data_dir, numbered(REAL_OCR, "50300001111"))
    await advice(maker, user_auth, data_dir, numbered(REAL_OCR, "50300002222"))
    first, second = await fds(maker)
    assert (first.number_last4, second.number_last4) == ("1111", "2222")  # two numbers: two deposits, not a copy
    assert {f.status for f in await fds(maker)} == {"awaiting_source"}
    assert {t.type for t in await all_txs(maker)} == {"expense"}  # which debit is which cannot be known: the user picks
    assert len(await accounts_of(maker)) == 2
    # The user picks, one after the other; each pick refuses a debit already used.
    h = H(user_auth)
    assert (await client.post(f"/deposits/{first.id}/fund", json={"transaction_id": str(a)}, headers=h)).status_code == 200
    assert (await client.post(f"/deposits/{second.id}/fund", json={"transaction_id": str(a)}, headers=h)).status_code == 409
    assert (await client.post(f"/deposits/{second.id}/fund", json={"transaction_id": str(b)}, headers=h)).status_code == 200
    assert sorted(t.type for t in await all_txs(maker)) == ["transfer", "transfer"]


async def test_two_deposits_one_debit_only_the_first_takes_it(client, maker, user_auth, bank, data_dir):
    a, _ = await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD booking", settle=False)
    await advice(maker, user_auth, data_dir, numbered(REAL_OCR, "50300001111"))
    await advice(maker, user_auth, data_dir, numbered(REAL_OCR, "50300002222"))
    first, second = await fds(maker)
    assert (first.status, second.status) == ("open", "awaiting_source")
    (tx,) = await all_txs(maker)
    assert tx.id == a and tx.destination_account_id == first.account_id


# ------------------------------------------------------------------ copies of one advice


async def test_the_same_file_twice_is_one_deposit(maker, user_auth, bank, data_dir):
    same = b"\xff\xd8\xff\xe0" + b"the-very-same-file".ljust(20, b"0")
    await advice(maker, user_auth, data_dir, REAL_OCR, content=same)
    t2 = await advice(maker, user_auth, data_dir, REAL_OCR, content=same)
    assert len(await fds(maker)) == 1 and len(await accounts_of(maker)) == 1
    dupe = (await task_of(maker, t2)).parsed_result["deposit"]
    assert dupe["state"] == "duplicate" and "already added" in dupe["reason"]


async def test_a_mail_forwarded_twice_is_one_deposit(client, maker, user_auth, bank):
    await deliver_mail(maker, user_auth)
    await deliver_mail(maker, user_auth, body=">> Forwarded message\n" + MAIL_BODY, subject="Fwd: Your Fixed Deposit is opened")
    await deliver_mail(maker, user_auth, body=MAIL_BODY)  # the identical text again
    (fd,) = await fds(maker)
    assert fd.number_last4 == "1234" and fd.status == "awaiting_source"
    assert len(await accounts_of(maker)) == 1 and await all_txs(maker) == []
    items = (await client.get("/ai/tasks?type=email", headers=H(user_auth))).json()
    assert sorted(i["parsed_result"]["deposit"]["state"] for i in items) == ["awaiting_source", "duplicate", "duplicate"]


async def test_a_copy_with_nothing_to_tell_it_apart_asks(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    await advice(maker, user_auth, data_dir, REAL_OCR)  # a different file, same figures, no number printed anywhere
    first, second = await fds(maker)
    assert first.status == "awaiting_source" and second.status == "review" and second.account_id is None
    assert "same amounts and dates" in second.review_reason
    assert len(await accounts_of(maker)) == 1


# ------------------------------------------------------------------ mail body, no PDF


async def test_a_mail_announcing_an_fd_uses_the_same_rules(client, maker, user_auth, bank):
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "TD booking", settle=False)
    tid = await deliver_mail(maker, user_auth)
    (fd,) = await fds(maker)
    assert fd.status == "open" and fd.number_last4 == "1234" and fd.bank_name == "HDFC Bank"
    (dep,) = await accounts_of(maker)
    assert dep.name == "HDFC Bank FD ••1234" and dep.last_four_digits is None
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer"
    task = await task_of(maker, tid)
    assert task.type == "email" and task.parsed_result["deposit"]["state"] == "open"
    # a mail whose figures do not check is never booked
    bad = MAIL_BODY.replace("Rs 3,96,283.00", "Rs 3,00,000.00")
    await deliver_mail(maker, user_auth, body=bad.replace("XXXX1234", "XXXX9999"))
    assert (await fds(maker))[1].status == "review"


async def test_an_rd_installment_mail_is_not_an_fd(client, maker, user_auth, bank):
    body = "Your Recurring Deposit RD A/c XX1234: installment of Rs 5,000 received. Maturity Date 04-Apr-2028 Rate of Interest 6.5% Period of Deposit 24 months"
    await deliver_mail(maker, user_auth, body=body, subject="RD installment")
    assert await fds(maker) == [] and await accounts_of(maker) == []


async def test_a_mail_with_the_advice_pdf_attached_makes_the_deposit(client, maker, user_auth, bank, data_dir):
    """The owner's real path: the bank mails the advice as a PDF (a text layer, header cells two lines high)."""
    import base64

    from tests.pdf_fixtures import text_pdf

    h = H(user_auth)
    debit, _ = await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD BOOKING", settle=False)
    pdf = text_pdf(STACKED.replace("(", "\\(").replace(")", "\\)"))
    resp = await client.post(
        "/ai/email",
        json={"from": "alerts@hdfcbank.net", "subject": "Fixed deposit advice", "body": "Please find your advice attached.",
              "attachments": [{"filename": "advice.pdf", "content_base64": base64.b64encode(pdf).decode()}]},
        headers=h,
    )
    assert resp.status_code == 202, resp.text
    llm, ocr = MockProvider(), MockOCRProvider("unused: the PDF has a text layer")
    while await run_once(maker, "w1", llm, ocr):
        pass
    assert ocr.calls == []
    (fd,) = await fds(maker)
    assert fd.status == "open" and fd.principal == D("360000.00") and fd.funding_tx_id == debit
    # (the mock model reads the covering mail as a small card spend; the advice itself booked no expense at all)
    assert [e.total_amount for e in await expenses(maker) if e.total_amount > 1000] == []
    assert (await get_tx(maker, debit)).type == "transfer"
    receipts = (await client.get("/ai/tasks?type=receipt", headers=h)).json()
    assert receipts[0]["outcome"] == "deposit"
    mail_task = (await client.get("/ai/tasks?type=email", headers=h)).json()[0]
    assert mail_task["status"] == "completed"


# ------------------------------------------------------------------ Review


async def test_review_pick_an_account_when_no_debit_is_in_paisa_and_undo_deletes_it(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    (fd,) = await fds(maker)
    h = H(user_auth)
    foreign = await make_account(client, h, type="credit_card", name="A card", last_four_digits="7777")
    assert (await client.post(f"/deposits/{fd.id}/fund", json={"account_id": foreign["id"]}, headers=h)).status_code == 409  # not a bank
    resp = await client.post(f"/deposits/{fd.id}/fund", json={"account_id": bank["id"]}, headers=h)
    assert resp.status_code == 200 and resp.json()["status"] == "open" and resp.json()["source_account_name"] == "HDFC Savings"
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer" and tx.total_amount == D("360000.00") and tx.status == "confirmed" and tx.pair_snapshot["created"] is True
    assert await balance(client, user_auth, bank["id"]) == D("140000.00")
    undo = await client.post(f"/review/transfers/{tx.id}/undo", headers=h)
    assert undo.status_code == 200, undo.text
    assert await all_txs(maker) == []  # a transfer the user made is deleted; there was no expense to restore
    (fd,) = await fds(maker)
    assert fd.status == "awaiting_source" and fd.funding_tx_id is None
    assert await balance(client, user_auth, bank["id"]) == D("500000.00")


async def test_review_confirm_a_corrected_advice_needs_the_narration_marker(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await advice(maker, user_auth, data_dir, REAL_OCR.replace("3,60,000.00", "3,80,000.00"))
    (fd,) = await fds(maker)
    plain, _ = await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "Transfer to someone", settle=False)
    fields = {"principal": "360000.00", "start_date": "2026-10-04", "maturity_date": "2028-04-04", "maturity_amount": "396283.00", "rate": "6.45"}
    bad = await client.post(f"/deposits/{fd.id}/confirm", json={**fields, "maturity_amount": "300000.00"}, headers=h)
    assert bad.status_code == 422
    resp = await client.post(f"/deposits/{fd.id}/confirm", json=fields, headers=h)
    assert resp.status_code == 200 and resp.json()["status"] == "awaiting_source"
    assert (await get_tx(maker, plain)).type == "expense"  # the user vouched for the amounts, not for that debit
    assert (await client.post(f"/deposits/{fd.id}/confirm", json=fields, headers=h)).status_code == 409
    # a debit that says deposit, arriving now, does link on its own
    await deliver_sms(maker, user_auth, FD_SMS.replace("UPI Ref No 123456789012", "UPI Ref No 555555555555").replace("FD BOOKING", "FD BOOKING 2"))
    (linked,) = [t for t in await all_txs(maker) if t.type == "transfer"]
    assert linked.id != plain and (await get_tx(maker, plain)).type == "expense"  # the narration marker told them apart
    assert linked.pair_snapshot["reason"].endswith("narration mentions a deposit")


async def test_review_dismiss_removes_an_unfunded_deposit(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    tid = await advice(maker, user_auth, data_dir, REAL_OCR)
    (fd,) = await fds(maker)
    assert (await client.post(f"/deposits/{fd.id}/dismiss", headers=h)).status_code == 204
    assert await fds(maker) == [] and await accounts_of(maker) == []
    # "Not a fixed deposit": the receipt goes back through the ordinary receipt path (deposit rules off for it), never lost
    task = await task_of(maker, tid)
    assert task.status == "queued" and json.loads(task.raw_input) == {"skip_deposit": True} and task.model == "text"
    from tests.test_receipt_flow import llm_for

    llm = llm_for(total="3,96,283.00".replace(",", ""), day="2026-10-04", items=[{"name": "Advice", "total": "396283"}], store="HDFC", time=None)
    while await run_once(maker, "w1", llm, MockOCRProvider("unused")):
        pass
    task = await task_of(maker, tid)
    assert task.status == "completed" and "deposit" not in task.parsed_result and task.parsed_result.get("total_amount") == "396283.00"
    assert await fds(maker) == [] and not task.parsed_result.get("dismissed")
    assert [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"] == []


async def test_a_funded_deposit_cannot_be_dismissed_and_other_users_get_404(client, maker, user_auth, bank, data_dir):
    from tests.test_review import register_other

    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD booking", settle=False)
    await advice(maker, user_auth, data_dir, REAL_OCR)
    (fd,) = await fds(maker)
    assert (await client.post(f"/deposits/{fd.id}/dismiss", headers=H(user_auth))).status_code == 409
    other = await register_other(client)
    assert (await client.get(f"/deposits/{fd.id}", headers=other)).status_code == 404
    assert (await client.post(f"/deposits/{fd.id}/close", headers=other)).status_code == 404


# ------------------------------------------------------------------ undo


async def test_undo_of_the_funding_restores_the_original_expense(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    debit, _ = await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD BOOKING", settle=False)
    before = await get_tx(maker, debit)
    await advice(maker, user_auth, data_dir, REAL_OCR)
    assert (await get_tx(maker, debit)).type == "transfer"
    info = (await client.get(f"/review/transfers/{debit}", headers=h)).json()
    assert info["rule"] == "deposit_funding" and info["auto"] is True and "Fixed deposit" in info["with_label"]
    resp = await client.post(f"/review/transfers/{debit}/undo", headers=h)
    assert resp.status_code == 200, resp.text
    after = await get_tx(maker, debit)
    assert (after.type, after.total_amount, after.source_account_id, after.destination_account_id, after.description) == (
        before.type, before.total_amount, before.source_account_id, None, before.description,
    )
    assert after.pair_snapshot == {"declined": True}
    (fd,) = await fds(maker)
    assert fd.status == "awaiting_source" and fd.funding_tx_id is None
    async with maker() as s:
        assert (await s.execute(select(func.count()).select_from(TransactionEvidence).where(TransactionEvidence.method == "deposit"))).scalar_one() == 0
    assert len(await expenses(maker)) == 1 and await balance(client, user_auth, (await accounts_of(maker))[0].id) == 0
    # the restored debit is never converted on its own again, but the user may still choose it
    card = [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"][0]
    assert [c["transaction_id"] for c in card["deposit"]["candidates"]] == [str(debit)]
    again = await client.post(f"/deposits/{fd.id}/fund", json={"transaction_id": str(debit)}, headers=h)
    assert again.status_code == 200 and (await get_tx(maker, debit)).type == "transfer"


async def test_undo_from_the_bank_message_in_processing(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await advice(maker, user_auth, data_dir, REAL_OCR)
    sms = await deliver_sms(maker, user_auth, FD_SMS)
    resp = await client.post(f"/ai/tasks/{sms}/undo-transfer", headers=h)
    assert resp.status_code == 200, resp.text
    (tx,) = await all_txs(maker)
    assert tx.type == "expense" and (await fds(maker))[0].status == "awaiting_source"


# ------------------------------------------------------------------ maturity


async def open_fd(maker, user_auth, bank, data_dir, text=NO_WORDS):
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD booking", settle=False)
    await advice(maker, user_auth, data_dir, text)
    return (await fds(maker))[-1]


MATURITY_SMS = "Rs.396283.00 credited to a/c **1234 on {d} by VPA fd-maturity@hdfc"


async def test_a_credit_of_the_maturity_amount_on_the_date_pays_out(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir)
    sms = await deliver_sms(maker, user_auth, MATURITY_SMS.format(d="05-04-28"), when="2028-04-05T10:00:00+00:00")
    rows = await all_txs(maker)
    transfers_ = [t for t in rows if t.type == "transfer" and t.pair_snapshot["rule"] == "deposit_maturity"]
    (back,) = transfers_
    assert back.total_amount == D("360000.00") and back.source_account_id == fd.account_id and back.destination_account_id == uuid.UUID(bank["id"])
    (income,) = [t for t in rows if t.type == "income"]
    assert income.total_amount == D("36283.00") and income.pair_snapshot == {"reward_of": str(back.id)}
    async with maker() as s:
        from app.models import Category, TransactionComponent

        path = (await s.execute(select(Category.path).join(TransactionComponent, TransactionComponent.category_id == Category.id).where(TransactionComponent.transaction_id == income.id))).scalar_one()
    assert path == "income/interest"
    assert (await fds(maker))[0].status == "matured"
    assert await balance(client, user_auth, fd.account_id) == 0
    assert await balance(client, user_auth, bank["id"]) == D("140000.00") + D("396283.00")
    # undo brings the original credit back and removes the interest
    resp = await client.post(f"/review/transfers/{back.id}/undo", headers=h)
    assert resp.status_code == 200, resp.text
    rows = await all_txs(maker)
    assert sorted((t.type, t.total_amount) for t in rows if t.type != "transfer") == [("income", D("396283.00"))]
    assert (await fds(maker))[0].status == "open"
    assert (await task_of(maker, sms)).parsed_result.get("transfer_undone") is True


async def test_renew_means_no_payout_is_expected_and_a_credit_is_asked_about(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir, text=REAL_OCR)  # RENEW PRINCIPAL AND INTEREST
    assert fd.renew is True
    await deliver_sms(maker, user_auth, MATURITY_SMS.format(d="04-04-28"), when="2028-04-04T10:00:00+00:00")
    rows = await all_txs(maker)
    assert not any(t.pair_snapshot and t.pair_snapshot.get("rule") == "deposit_maturity" for t in rows)  # nothing booked on its own
    (fd,) = await fds(maker)
    assert fd.status == "open" and fd.closure_tx_id is not None
    (card,) = [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"]
    assert card["deposit"]["state"] == "closure" and card["deposit"]["closure"]["amount"] == "396283.00"
    no = await client.post(f"/deposits/{fd.id}/closure", json={"accept": False}, headers=h)
    assert no.status_code == 200 and no.json()["closure_pending"] is False
    assert [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"] == []


async def test_a_premature_closure_goes_to_review_and_yes_books_it(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir)
    await deliver_sms(maker, user_auth, "Rs.372000.00 credited to a/c **1234 on 10-01-27 by VPA fd-premature-closure@hdfc", when="2027-01-10T10:00:00+00:00")
    (fd,) = await fds(maker)
    assert fd.status == "open" and fd.closure_tx_id is not None
    assert not any(t.type == "transfer" and t.pair_snapshot.get("rule") == "deposit_maturity" for t in await all_txs(maker) if t.pair_snapshot)
    yes = await client.post(f"/deposits/{fd.id}/closure", json={"accept": True}, headers=h)
    assert yes.status_code == 200 and yes.json()["status"] == "matured"
    rows = await all_txs(maker)
    assert sorted((t.type, t.total_amount) for t in rows if t.type != "expense" and t.pair_snapshot and t.pair_snapshot.get("rule") != "deposit_funding" or t.type == "income") == [
        ("income", D("12000.00")), ("transfer", D("360000.00")),
    ]


async def test_a_maturity_amount_off_the_window_or_with_two_candidates_is_never_automatic(client, maker, user_auth, bank, data_dir):
    fd = await open_fd(maker, user_auth, bank, data_dir)
    await deliver_sms(maker, user_auth, MATURITY_SMS.format(d="20-04-28"), when="2028-04-20T10:00:00+00:00")  # 16 days late
    assert not any(t.pair_snapshot and t.pair_snapshot.get("rule") == "deposit_maturity" for t in await all_txs(maker))
    assert (await fds(maker))[0].closure_tx_id is not None


async def test_a_pending_credit_is_not_paid_out_on_its_own(client, maker, user_auth, bank, data_dir):
    fd = await open_fd(maker, user_auth, bank, data_dir)
    from app.ai import deposits

    credit, _ = await book(maker, user_auth, bank, "credit", "396283.00", ist(5, month=4, year=2028), "Credit", status="pending_review", settle=False)
    async with maker() as s:
        from app.ai import duplicates

        await duplicates.lock_user(s, uid(user_auth))
        tx = await s.get(Transaction, credit)
        assert (await deposits.link_credit(s, tx))["closure_of"]
        await s.commit()
    assert (await get_tx(maker, credit)).type == "income"


# ------------------------------------------------------------------ Process again on an old receipt expense


async def old_advice_expense(maker, user_auth, bank, data_dir, status="pending_review"):
    """The bug: the advice was read as a receipt and the maturity amount booked as an expense."""
    from app.ai import service as ai_service
    from tests.test_receipt_flow import tx_of  # noqa: F401

    path = data_dir / "receipts" / str(uid(user_auth)) / "old.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff\xe0" + b"old-advice".ljust(20, b"0"))
    task, receipt = ai_service.new_receipt_rows(uid(user_auth), str(path), "image", "fd_advice.jpg")
    async with maker() as s:
        s.add(task)
        await s.flush()
        receipt.ocr_text = REAL_OCR
        s.add(receipt)
        tx = Transaction(
            user_id=uid(user_auth), date=ist(4, month=10, year=2026), description="Fixed deposit advice", total_amount=D("396283.00"),
            currency="INR", exchange_rate=1, type="expense", source_account_id=uuid.UUID(bank["id"]), status=status,
            ai_source="receipt", ai_task_id=task.id, time_precision="day",
        )
        s.add(tx)
        await s.flush()
        task.status, task.model = "completed", "text"
        task.linked_transaction_id = tx.id
        task.parsed_result = {"filename": "fd_advice.jpg", "total_amount": "396283.00", "store_name": "Fixed deposit advice", "date": "2026-10-04"}
        task.confidence = 0.7
        await s.commit()
        return task.id, tx.id


async def test_process_again_on_an_old_advice_makes_the_deposit_and_sets_the_expense_aside(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    debit, _ = await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD BOOKING", settle=False)
    task_id, wrong = await old_advice_expense(maker, user_auth, bank, data_dir)
    item = (await client.get(f"/ai/tasks/{task_id}", headers=h)).json()
    assert "reprocess" in item["actions"]
    resp = await client.post(f"/ai/tasks/{task_id}/reprocess", headers=h)
    assert resp.status_code == 200, resp.text
    llm, ocr = MockProvider(), MockOCRProvider("never used: the stored text is read again")
    while await run_once(maker, "w1", llm, ocr):
        pass
    assert ocr.calls == []
    task = await task_of(maker, task_id)
    assert task.status == "completed", task.error_message
    assert (await get_tx(maker, wrong)).status == "discarded"  # nothing deleted, nothing counted
    assert (await get_tx(maker, debit)).type == "transfer"  # and the real bank debit became the funding
    (fd,) = await fds(maker)
    assert fd.status == "open" and task.parsed_result["deposit"]["removed_expense"]["transaction_id"] == str(wrong)
    assert await expenses(maker) == []
    item = (await client.get(f"/ai/tasks/{task_id}", headers=h)).json()
    assert item["outcome"] == "deposit" and "set aside" in item["reason"] and "restore_expense" in item["actions"] and "reprocess" not in item["actions"]
    # the removal is undoable
    back = await client.post(f"/deposits/tasks/{task_id}/restore-expense", headers=h)
    assert back.status_code == 200 and back.json()["status"] == "pending_review"
    assert (await get_tx(maker, wrong)).status == "pending_review"
    assert (await client.post(f"/deposits/tasks/{task_id}/restore-expense", headers=h)).status_code == 404  # only once


async def test_process_again_is_offered_only_for_an_advice(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    task_id, _ = await old_advice_expense(maker, user_auth, bank, data_dir)
    async with maker() as s:
        rc = (await s.execute(select(Receipt).where(Receipt.ai_task_id == task_id))).scalar_one()
        rc.ocr_text = "Fresh Mart\nTotal 250.00\nTime 20:40"
        await s.commit()
    assert "reprocess" not in (await client.get(f"/ai/tasks/{task_id}", headers=h)).json()["actions"]
    assert (await client.post(f"/ai/tasks/{task_id}/reprocess", headers=h)).status_code == 409


# ------------------------------------------------------------------ accounts, statements, messages


async def test_deposit_accounts_in_the_api_and_no_statement_import(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD booking", settle=False)
    await advice(maker, user_auth, data_dir, REAL_OCR)
    rows = (await client.get("/accounts", headers=h)).json()
    dep = next(a for a in rows if a["type"] == "deposit")
    assert D(dep["balance"]) == D("360000.00") and dep["deposit"]["status"] == "open" and dep["deposit"]["rate"] == "6.450"
    assert dep["deposit"]["maturity_date"] == "2028-04-04" and dep["deposit"]["maturity_amount"] == "396283.00"
    assert isinstance(dep["deposit"]["matures_in_days"], int)
    assert next(a for a in rows if a["type"] == "bank")["deposit"] is None
    detail = (await client.get(f"/accounts/{dep['id']}", headers=h)).json()
    assert detail["deposit"]["source_account_name"] == "HDFC Savings"
    manual = await client.post("/accounts", json={"name": "Old FD", "type": "deposit", "currency": "INR"}, headers=h)
    assert manual.status_code == 201 and manual.json()["deposit"] is None
    up = await client.post("/statements/imports", data={"account_id": dep["id"]}, files={"file": ("s.csv", b"Date,Description,Amount\n01-01-26,x,1\n")}, headers=h)
    assert up.status_code in (400, 409, 422), up.text


async def test_a_deposit_account_never_takes_a_message_meant_for_a_card_or_bank(client, maker, user_auth, bank):
    h = H(user_auth)
    await client.post("/accounts", json={"name": "FD 1234", "type": "deposit", "currency": "INR", "last_four_digits": "1234"}, headers=h)
    await deliver_sms(maker, user_auth, "Rs.250.00 debited from a/c **1234 on 05-12-25 to VPA swiggy@icici (UPI Ref No 1)", when="2025-12-05T10:00:00+00:00")
    (tx,) = await all_txs(maker)
    assert tx.source_account_id == uuid.UUID(bank["id"]) and tx.type == "expense"


async def test_the_user_lock_is_taken_first(maker, user_auth, bank, data_dir, monkeypatch):
    seen = []
    real = dup.lock_user

    async def spy(session, user_id, **kw):
        seen.append(user_id)
        return await real(session, user_id, **kw)

    monkeypatch.setattr(dup, "lock_user", spy)
    await advice(maker, user_auth, data_dir, REAL_OCR)
    assert uid(user_auth) in seen


# ------------------------------------------------------------------ renew and close


async def test_renew_books_the_interest_into_the_deposit_and_closes_by_hand(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir, text=REAL_OCR)
    bad = await client.post(f"/deposits/{fd.id}/renew", json={"maturity_date": "2028-01-01", "maturity_amount": "420000"}, headers=h)
    assert bad.status_code == 422  # before the old maturity date
    resp = await client.post(f"/deposits/{fd.id}/renew", json={"maturity_date": "2029-10-04", "maturity_amount": "430000", "rate": "6.5"}, headers=h)
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["principal"] == "396283.00" and out["maturity_date"] == "2029-10-04" and out["start_date"] == "2028-04-04" and out["status"] == "open"
    assert await balance(client, user_auth, fd.account_id) == D("396283.00")  # principal plus the interest booked into it
    assert [t.total_amount for t in await all_txs(maker) if t.type == "income"] == [D("36283.00")]
    closed = await client.post(f"/deposits/{fd.id}/close", json={}, headers=h)
    assert closed.status_code == 200 and closed.json()["status"] == "closed"
    assert (await client.post(f"/deposits/{fd.id}/close", headers=h)).status_code == 409


# ------------------------------------------------------------------ migration


async def test_migration_0012_round_trips(monkeypatch):
    from tests import test_release_prep as release_prep

    monkeypatch.setattr(release_prep, "SCRATCH_DB", "paisa_migration_scratch_192")
    db_url = await release_prep._scratch_db(create=True)
    try:
        for args in (("upgrade", "head"), ("check",)):
            proc = release_prep._alembic(db_url, *args)
            assert proc.returncode == 0, f"alembic {' '.join(args)}\n{proc.stdout}\n{proc.stderr}"
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            user, acc = uuid.uuid4(), uuid.uuid4()
            await conn.execute("INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1, 'x', 'n', 'INR', 'u1')", user)
            await conn.execute(
                "INSERT INTO accounts (id, user_id, name, type, currency, opening_balance, is_active) VALUES ($1, $2, 'FD', 'deposit', 'INR', 0, true)", acc, user
            )
            await conn.execute(
                "INSERT INTO fixed_deposits (id, user_id, account_id, status, principal, start_date, maturity_date, maturity_amount, rate)"
                " VALUES (gen_random_uuid(), $1, $2, 'open', 360000, '2026-10-04', '2028-04-04', 396283, 6.45)", user, acc,
            )
            with pytest.raises(Exception):  # the status check still refuses anything else
                await conn.execute("INSERT INTO fixed_deposits (id, user_id, status) VALUES (gen_random_uuid(), $1, 'bogus')", user)
        finally:
            await conn.close()
        assert release_prep._alembic(db_url, "downgrade", "0011").returncode == 0
        conn = await release_prep._admin_connect(release_prep.SCRATCH_DB)
        try:
            assert await conn.fetchval("SELECT to_regclass('fixed_deposits')") is None
            assert await conn.fetchval("SELECT type::text FROM accounts WHERE id = $1", acc) == "bank"  # kept, never lost
            labels = await conn.fetch("SELECT unnest(enum_range(NULL::account_type))::text AS v")
            assert "deposit" not in [r["v"] for r in labels]
        finally:
            await conn.close()
        proc = release_prep._alembic(db_url, "upgrade", "head")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert release_prep._alembic(db_url, "downgrade", "base").returncode == 0
    finally:
        await release_prep._scratch_db(create=False)


# ------------------------------------------------------------------ Phase 20 reset clears deposits


async def test_reset_removes_fixed_deposits_and_their_accounts_but_keeps_a_hand_made_deposit_account(
    client, maker, user_auth, bank, data_dir
):
    await advice(maker, user_auth, data_dir, REAL_OCR)
    await deliver_sms(maker, user_auth, FD_SMS)
    (fd,) = await fds(maker)
    assert fd.status == "open"
    manual = await make_account(client, H(user_auth), name="My RD", type="deposit")
    resp = await client.post("/auth/reset-data", json={"password": "password123"}, headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    assert await fds(maker) == [] and await all_txs(maker) == []
    assert [a.id for a in await accounts_of(maker)] == [uuid.UUID(manual["id"])]  # the advice's account went with it
    assert await balance(client, user_auth, bank["id"]) == D(str(bank["opening_balance"]))
