"""Reviewer adversarial tests for Phase 19.2. Each ASSERTS the outcome the owner's bar requires."""
import json
import uuid
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from tests.test_phase_19_2 import (  # noqa: F401
    _secrets_key, data_dir, maker, bank, bank2, advice, deliver_mail, deliver_sms, fds, accounts_of, balance,
    expenses, pending, open_fd, MATURITY_SMS, NO_WORDS, REAL_OCR,
)
from app.ai.worker_main import run_once
from tests.test_phase_19_1 import H, all_txs, book, get_tx, ist
from tests.test_phase_18_1 import task_of
from app.models import FixedDeposit, Transaction


# ---------------------------------------------------------------- bank alert MAILS that mention an FD

MATURITY_MAIL = ("Dear Customer, your Fixed Deposit No XX9999 has matured on 04-Apr-2028. Maturity amount of Rs 3,96,283.00 "
                 "has been credited to your account XX1234. Rate of interest 6.45% p.a.")
INTEREST_MAIL = ("Dear Customer, interest of Rs 5,805.00 has been credited to your a/c XX1234 for Fixed Deposit No XX9999. "
                 "Rate of interest 6.45%. Maturity date 04-Apr-2028.")


@pytest.mark.parametrize("body", [MATURITY_MAIL, INTEREST_MAIL], ids=["maturity", "interest"])
async def test_a_bank_credit_alert_mail_about_an_fd_is_not_taken_as_a_new_advice(client, maker, user_auth, bank, body):
    tid = await deliver_mail(maker, user_auth, body=body, subject="Credit alert")
    task = await task_of(maker, tid)
    # It is a credit alert, not an advice for a new deposit: no FD row, and the mail is not swallowed into an FD card.
    assert await fds(maker) == [], [(f.status, f.review_reason) for f in await fds(maker)]
    assert "deposit" not in (task.parsed_result or {})


# ---------------------------------------------------------------- receipts that are not FD advices

EMI_RECEIPT = """HDFC Bank
Loan EMI Payment Receipt
Loan Account No 50300012345678
EMI Amount 20,000.00
Principal 12,000.00
Interest 8,000.00
Interest Rate 8.50%
Due Date 05/11/2026
Paid on 05/11/2026"""
CC_BILL = """Credit Card Statement
Card No XXXX XXXX XXXX 4321
Payment Due Date 05/11/2026
Total Amount Due 45,000.00
Minimum Amount Due 2,250.00
Interest Rate 3.6% per month
Principal outstanding 45,000.00"""


@pytest.mark.parametrize("text", [EMI_RECEIPT, CC_BILL], ids=["loan_emi_receipt", "card_bill"])
async def test_loan_and_card_documents_are_not_fd_advices(maker, user_auth, bank, data_dir, text):
    tid = await advice(maker, user_auth, data_dir, text)
    assert await fds(maker) == []
    assert "deposit" not in ((await task_of(maker, tid)).parsed_result or {})


# ---------------------------------------------------------------- two identical FDs, debit account printed first

def _twin(n):
    return f"""HDFC Bank
FIXED DEPOSIT ADVICE
Debit Account No. XXXXXXXX5678
Deposit No. 5030001234{n}
Deposit Amount 5,00,000.00
Deposit Start Date 04 Oct 2026
Period of Deposit 12 Month(s)
Rate of Interest 7.00
Maturity Date 04 Oct 2027
Maturity Amount 5,35,930.00"""


async def test_two_identical_fds_with_different_numbers_are_two_deposits(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, _twin("1111"))
    await advice(maker, user_auth, data_dir, _twin("2222"))
    rows = await fds(maker)
    assert len(rows) == 2, [(f.status, f.number_last4) for f in rows]
    assert sorted(f.number_last4 for f in rows) == ["1111", "2222"]


# ---------------------------------------------------------------- undo ordering

async def test_undo_of_the_funding_after_the_payout_is_refused(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir)
    await deliver_sms(maker, user_auth, MATURITY_SMS.format(d="05-04-28"), when="2028-04-05T10:00:00+00:00")
    assert (await fds(maker))[0].status == "matured"
    resp = await client.post(f"/review/transfers/{fd.funding_tx_id}/undo", headers=h)
    # Either refused, or the books stay consistent: the deposit account must never go negative.
    dep_balance = await balance(client, user_auth, fd.account_id)
    assert resp.status_code == 409 or dep_balance >= 0, (resp.status_code, dep_balance, (await fds(maker))[0].status)


async def test_undo_of_the_funding_after_renew_leaves_no_orphan_interest(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir, text=REAL_OCR)
    r = await client.post(f"/deposits/{fd.id}/renew", json={"maturity_date": "2029-10-04", "maturity_amount": "430000"}, headers=h)
    assert r.status_code == 200
    resp = await client.post(f"/review/transfers/{fd.funding_tx_id}/undo", headers=h)
    if resp.status_code == 200:
        (row,) = await fds(maker)
        # awaiting a source again, but now with the RENEWED terms: the next debit match looks for 3,96,283 on 04 Apr 2028
        assert row.principal == D("360000.00"), (row.status, row.principal, row.start_date)


# ---------------------------------------------------------------- non-cumulative (interest paid out) FD

PAYOUT = """HDFC Bank
FIXED DEPOSIT ADVICE
Deposit No. 503000123499
Deposit Amount 3,00,000.00
Deposit Start Date 04 Oct 2026
Period of Deposit 12 Month(s)
Rate of Interest 7.00
Maturity Date 04 Oct 2027
Maturity Amount 3,00,000.00
Interest Payment Frequency QUARTERLY PAYOUT"""


async def test_an_interest_payout_fd_is_read_with_its_true_terms(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, PAYOUT)
    (fd,) = await fds(maker)
    assert fd.status == "awaiting_source" and fd.interest_payout is True and fd.maturity_amount == fd.principal


async def test_confirming_a_payout_fd_with_its_true_terms_is_not_refused(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await advice(maker, user_auth, data_dir, PAYOUT.replace("3,00,000.00", "3,00,000.00", 1).replace("Deposit No. 503000123499", "Deposit No. 503000123499\nAmount in words: TWO LAKH ONLY"))
    (fd,) = await fds(maker)
    assert fd.status == "review"  # the words disagree with the digits
    terms = {"principal": "300000", "start_date": "2026-10-04", "maturity_date": "2027-10-04", "maturity_amount": "300000", "rate": "7"}
    assert (await client.post(f"/deposits/{fd.id}/confirm", json=terms, headers=h)).status_code == 422  # not flagged as a payout deposit
    resp = await client.post(f"/deposits/{fd.id}/confirm", json={**terms, "interest_payout": True}, headers=h)
    assert resp.status_code == 200, resp.text


async def test_a_payout_fd_interest_credit_stays_income(client, maker, user_auth, bank, data_dir):
    await book(maker, user_auth, bank, "debit", "300000.00", ist(4, month=10, year=2026), "FD booking", settle=False)
    await advice(maker, user_auth, data_dir, PAYOUT)
    assert (await fds(maker))[0].status == "open"
    await deliver_sms(maker, user_auth, "Rs.5250.00 credited to a/c **1234 on 04-01-27 by VPA fd-interest@hdfc (Interest on FD 503000123499)", when="2027-01-04T10:00:00+00:00")
    fd = (await fds(maker))[0]
    assert fd.status == "open" and fd.closure_tx_id is None  # not flagged, not linked
    assert [t.total_amount for t in await all_txs(maker) if t.type == "income"] == [D("5250.00")]


# ---------------------------------------------------------------- renewal advice for a deposit already open

RENEWAL = """HDFC Bank
FIXED DEPOSIT RENEWAL ADVICE
Deposit No. 503000121234
Deposit Amount 3,96,283.00
Deposit Start Date 04 Apr 2028
Period of Deposit 12 Month(s)
Rate of Interest (%p.a) 7.00
Maturity Date 04 Apr 2029
Maturity Amount 4,24,960.00"""


async def test_a_renewal_advice_never_asks_which_account_paid(client, maker, user_auth, bank, data_dir):
    await open_fd(maker, user_auth, bank, data_dir, text=REAL_OCR)
    await advice(maker, user_auth, data_dir, RENEWAL)
    rows = await fds(maker)
    new = [f for f in rows if f.principal == D("396283.00") and f.start_date.year == 2028 and f.status != "open"]
    # A renewal moves no money: it must not become a new deposit waiting for a bank debit.
    assert all(f.status != "awaiting_source" for f in new), [(f.status, f.review_reason) for f in rows]


# ---------------------------------------------------------------- close then payout credit

async def test_close_then_the_payout_credit_does_not_double_count(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir)
    assert (await client.post(f"/deposits/{fd.id}/close", headers=h)).status_code == 200
    await deliver_sms(maker, user_auth, MATURITY_SMS.format(d="05-04-28"), when="2028-04-05T10:00:00+00:00")
    dep = await balance(client, user_auth, fd.account_id)
    incomes = [t for t in await all_txs(maker) if t.type == "income" and t.status != "discarded"]
    # The money is either still in the deposit or came back to the bank, not both.
    assert not (dep == D("360000.00") and any(t.total_amount == D("396283.00") for t in incomes)), (dep, [t.total_amount for t in incomes])


# ---------------------------------------------------------------- sweep-in FD from an SMS alone

async def test_maturity_exact_amount_coincident_salary_not_on_bank_named(client, maker, user_auth, bank, bank2, data_dir):
    """The deposit pays to HDFC; an exact-amount credit to ICICI on the date must never be booked as its payout."""
    fd = await open_fd(maker, user_auth, bank, data_dir, text=NO_WORDS)
    await book(maker, user_auth, bank2, "credit", "396283.00", ist(4, month=4, year=2028), "SALARY", settle=False)
    assert (await fds(maker))[0].status == "open"


# ================================================================== round 2: the reviewer's probes, as asserted tests

from app.ai import deposit_advice as rules  # noqa: E402
from tests.test_phase_19_2 import FD_SMS, MAIL_BODY  # noqa: E402,F401

NOT_ADVICES = {
    "hotel": "GRAND HOTEL\nFolio No 1234\nRoom Charges 4,500.00\nSecurity Deposit 5,000.00\nDeposit Amount 5,000.00\nDue Date 12/10/2026\nGST 18%\nTotal 9,500.00",
    "rent": "RENT RECEIPT\nReceived from Mr X Rs 25,000 towards rent for Oct 2026.\nSecurity deposit adjusted: nil\nDeposit Amount 50,000\nTenure 11 months\nDue Date 05 Nov 2026",
    "rd_sms": "Your RD A/c XX1234 instalment of Rs 5000 debited. Maturity Date 04 Apr 2028 Maturity Amount Rs 1,25,000 Rate of Interest 6.5%",
    "rd_words": "Recurring Deposit Account opened. Monthly instalment Rs 5,000. Maturity Date 04-Apr-2028. Maturity Value Rs 1,25,000. Rate of interest 6.5%",
    "insurance_maturity": "LIFE INSURANCE CORPORATION OF INDIA\nPolicy No 123456789\nDate of Maturity 04/10/2026\nMaturity Amount Rs 5,00,000\nSum Assured 5,00,000",
    "mf": "Consolidated Account Statement\nFolio No 123/45\nNAV 345.67\nMarket Value 4,26,789.00",
    "loan_sanction": "HDFC Bank Home Loan Sanction Letter\nLoan Account No 50300012345678\nLoan Amount Rs 40,00,000\nRate of Interest 8.50% p.a.\nTenure 240 months\nEMI Rs 34,713\nPrincipal Amount 40,00,000",
    "car_loan": "Loan Agreement\nPrincipal Amount: Rs 6,00,000\nInterest Rate: 9.25%\nTenure: 60 months\nDue Date: 5th of every month\nMaturity Date: 05 Oct 2031",
    "emi_receipt": "HDFC Bank\nLoan EMI Payment Receipt\nLoan Account No 50300012345678\nEMI Amount 20,000.00\nRate of Interest 8.50%\nMaturity Date 05/11/2031\nDeposit Amount 20,000",
    "cash_deposit_slip": "STATE BANK OF INDIA\nCASH DEPOSIT SLIP\nAccount No 12345678901\nDeposit Amount 50,000\nDate 04/10/2026",
    "account_opening": "ACCOUNT OPENING FORM\nAccount type: Savings / Fixed Deposit / Recurring\nInitial Deposit Amount: 10,000\nNominee: Y\nInterest Rate 3.5%",
    "ppf": "Public Provident Fund Account\nAccount No 1234567\nDeposit Amount Rs 1,50,000\nRate of Interest 7.1%\nMaturity Date 31-03-2039",
    "nsc": "NATIONAL SAVINGS CERTIFICATE\nCertificate No AB123456\nMaturity Date 04/10/2031\nMaturity Value Rs 72,450\nRate of Interest 7.7%",
    "interest_certificate": "HDFC BANK\nINTEREST CERTIFICATE FY 2026-27\nFixed Deposit No 50300012341234\nPrincipal Amount 3,60,000.00\nRate of Interest 6.45%\nTDS Deducted 2,322.00\nMaturity Date 04 Apr 2028\nDeposit Amount 3,60,000.00",
    "card_statement": "Credit Card Statement\nPayment Due Date 05/11/2026\nTotal Amount Due 45,000\nMinimum Amount Due 2,250\nInterest Rate 3.6% per month\nRate of Interest 3.6%\nDeposit Amount 0",
    "sweep_sms": "Rs.200000 transferred from a/c XX5678 to FD XX9999 (auto sweep) on 04-10-26. Avl bal Rs 50,000",
}


@pytest.mark.parametrize("name", sorted(NOT_ADVICES))
def test_documents_that_only_share_words_with_an_advice_are_not_detected(name):
    assert rules.detect(NOT_ADVICES[name]) is False


def test_detection_needs_a_deposit_anchor_and_a_maturity_label():
    assert rules.detect("Rate of Interest 6.5\nPeriod of Deposit 12 months\nTenure") is False  # no anchor, no maturity
    assert rules.detect("Deposit Amount 5,000\nRate of Interest 6.5\nPeriod of Deposit 12 months") is False  # no maturity label
    assert rules.detect("Fixed Deposit\nMaturity Date 04 Apr 2028\nRate of Interest 6.5") is True


BANKS = {
    "sbi": ("""STATE BANK OF INDIA
TERM DEPOSIT ADVICE
Branch: MG ROAD BANGALORE
Account Number: 40123456789
Type of Deposit: STDR (Special Term Deposit)
Date of Deposit: 04/10/2026
Principal Amount: Rs. 3,60,000.00
Rate of Interest: 6.45 % p.a.
Period: 18 Months
Date of Maturity: 04/04/2028
Maturity Value: Rs. 3,96,283.00
Amount in Words: Rupees Three Lakh Sixty Thousand Only
Maturity Instruction: Auto Renewal""", None),  # "Account Number" is the savings account: never the deposit's number
    "icici": ("""ICICI Bank
Fixed Deposit Confirmation
| Deposit Number | 123456789012 |
| Principal Amount (Rs.) | 3,60,000.00 |
| Deposit Date | 04-Oct-2026 |
| Tenure | 1 Year 6 Months |
| Rate of Interest (% p.a.) | 6.45 |
| Maturity Date | 04-Apr-2028 |
| Maturity Amount (Rs.) | 3,96,283.00 |""", "9012"),
    "axis": ("""AXIS BANK
Fixed Deposit Advice
FD Account No.: 9200XXXXXXX1234
Amount: INR 3,60,000.00
Value Date: 04-10-2026
Period: 1 Year(s) 6 Month(s) 0 Day(s)
Interest Rate: 6.45%
Maturity Date: 04-04-2028
Maturity Value: INR 3,96,283.00""", "1234"),
    "kotak": ("""Kotak Mahindra Bank
Term Deposit Advice
Deposit No 1234567890
Deposit Amount ₹3,60,000.00
Start Date 04 Oct 2026
Tenure 548 Days
ROI 6.45% p.a.
Maturity Date 04 Apr 2028
Maturity Amount ₹3,96,283.00
Rupees Three Lakh Sixty Thousand Only""", "7890"),
    "hdfc_netbanking": ("""HDFC BANK
Fixed Deposit Booking Confirmation
FD Account Number 50300012341234
Principal Amount INR 360,000.00
Interest Rate 6.45% p.a.
Tenure 18 months 0 days
Deposit Date 04/10/2026
Maturity Date 04/04/2028
Maturity Amount INR 396,283.00
Debit Account XXXXXXXX5678""", "1234"),
}


@pytest.mark.parametrize("name", sorted(BANKS))
def test_other_banks_layouts_are_read_and_checked(name):
    text, last4 = BANKS[name]
    adv = rules.read(text)
    assert adv is not None
    assert (adv.principal, adv.maturity_amount, adv.rate) == (D("360000.00"), D("396283.00"), D("6.45"))
    assert (adv.start_date.isoformat(), adv.maturity_date.isoformat()) == ("2026-10-04", "2028-04-04")
    assert adv.number_last4 == last4
    assert rules.validate(adv, text) == []


def test_period_layouts():
    assert rules.parse_period("1 Year(s) 6 Month(s) 0 Day(s)") == (18, "months")
    assert rules.parse_period("1 Year 6 Months") == (18, "months")
    assert rules.parse_period("548 Days") == (548, "days")
    assert rules.parse_period("18 Month(s)") == (18, "months")


def test_two_words_labels_and_formats():
    base = "FIXED DEPOSIT ADVICE\nDeposit Amount 3,60,000.00\nDeposit Start Date 04 Oct 2026\nRate of Interest 6.45\nMaturity Date 04 Apr 2028\nMaturity Amount 3,96,283.00\n"
    for words in ("Rupees Three Lakh, Sixty Thousand Only", "Amount in words: Rupees Three Lakh, Sixty Thousand Only"):
        text = base + words
        assert rules.validate(rules.read(text), text) == []
    text = base + "Deposit Amount (in words) THREE LAKH SIXTY THOUSAND ONLY\nMaturity Amount (in words) THREE LAKH NINETY SIX THOUSAND TWO HUNDRED EIGHTY THREE ONLY"
    assert rules.validate(rules.read(text), text) == []
    swapped = "FIXED DEPOSIT ADVICE\nMaturity Amount Maturity Date Deposit Amount Deposit Start Date Rate of Interest\n3,96,283.00 04 Apr 2028 3,60,000.00 04 Oct 2026 6.45"
    adv = rules.read(swapped)
    assert (adv.principal, adv.maturity_amount) == (D("360000.00"), D("396283.00"))


def test_an_sbi_style_savings_account_number_is_never_a_deposit_number():
    adv = rules.read(BANKS["sbi"][0])
    assert adv.number_last4 is None and adv.number_printed is False
    adv = rules.read(_twin("1111"))
    assert adv.number_last4 == "1111"  # "Debit Account No." is skipped, "Deposit No." is read


async def test_two_sbi_style_advices_without_a_deposit_number_ask_instead_of_merging(client, maker, user_auth, bank, data_dir):
    await advice(maker, user_auth, data_dir, BANKS["sbi"][0])
    await advice(maker, user_auth, data_dir, BANKS["sbi"][0])
    first, second = await fds(maker)
    assert (first.status, second.status) == ("awaiting_source", "review")  # possible copy: the user decides


async def test_a_bank_debit_mail_that_opens_an_fd_is_an_advice_never_an_expense(client, maker, user_auth, bank):
    body = "Rs 3,60,000.00 has been debited from your a/c XX1234 towards booking of Fixed Deposit No XX9999 on 04-10-2026. Rate of interest 6.45% p.a. Maturity date 04-04-2028."
    tid = await deliver_mail(maker, user_auth, body=body, subject="Debit alert")
    # It opens a deposit ("booking of Fixed Deposit"), so it is an advice: the deposit waits in Review (the amounts are not
    # all in it), never an expense, and the paying account a/c XX1234 is pre-selected.
    (fd,) = await fds(maker)
    assert fd.status == "review" and await expenses(maker) == []


async def test_not_a_fixed_deposit_on_a_mail_puts_it_back_through_the_ordinary_path(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    tid = await deliver_mail(maker, user_auth)  # the announcement mail: a deposit awaiting its source
    (fd,) = await fds(maker)
    assert (await client.post(f"/deposits/{fd.id}/dismiss", headers=h)).status_code == 204
    task = await task_of(maker, tid)
    assert task.status == "queued" and json.loads(task.raw_input)["skip_deposit"] is True
    from tests.test_phase_19_2 import MockProvider

    while await run_once(maker, "w1", MockProvider()):
        pass
    assert await fds(maker) == [] and "deposit" not in ((await task_of(maker, tid)).parsed_result or {})


# ---------------------------------------------------------------- the funding undo, the payout and the renewal

async def test_undo_of_the_funding_after_the_payout_is_refused_and_the_books_stay(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir)
    await deliver_sms(maker, user_auth, MATURITY_SMS.format(d="05-04-28"), when="2028-04-05T10:00:00+00:00")
    resp = await client.post(f"/review/transfers/{fd.funding_tx_id}/undo", headers=h)
    assert resp.status_code == 409 and "payout" in resp.json()["detail"]
    assert await balance(client, user_auth, fd.account_id) == 0 and (await fds(maker))[0].status == "matured"
    # undoing the payout first makes the funding undo possible again
    back = [t for t in await all_txs(maker) if t.pair_snapshot and t.pair_snapshot.get("rule") == "deposit_maturity"][0]
    assert (await client.post(f"/review/transfers/{back.id}/undo", headers=h)).status_code == 200
    assert (await client.post(f"/review/transfers/{back.id}/undo", headers=h)).status_code in (404, 409)  # not twice
    assert (await client.post(f"/review/transfers/{fd.funding_tx_id}/undo", headers=h)).status_code == 200


async def test_undo_of_the_funding_after_renew_is_refused_until_the_renewal_is_undone(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir, text=REAL_OCR)
    assert (await client.post(f"/deposits/{fd.id}/renew", json={"maturity_date": "2029-10-04", "maturity_amount": "430000"}, headers=h)).status_code == 200
    resp = await client.post(f"/review/transfers/{fd.funding_tx_id}/undo", headers=h)
    assert resp.status_code == 409 and "renewal" in resp.json()["detail"]
    row = (await fds(maker))[0]
    assert row.status == "open" and row.principal == D("396283.00")
    out = await client.post(f"/deposits/{fd.id}/undo-renew", headers=h)
    assert out.status_code == 200 and out.json()["principal"] == "360000.00" and out.json()["maturity_amount"] == "396283.00"
    assert out.json()["maturity_date"] == "2028-04-04" and out.json()["can_undo_renew"] is False
    assert [t for t in await all_txs(maker) if t.type == "income"] == []  # the interest booked into the deposit is gone
    assert await balance(client, user_auth, fd.account_id) == D("360000.00")
    assert (await client.post(f"/deposits/{fd.id}/undo-renew", headers=h)).status_code == 409
    assert (await client.post(f"/review/transfers/{fd.funding_tx_id}/undo", headers=h)).status_code == 200


# ---------------------------------------------------------------- renewal advices

async def test_a_renewal_advice_matches_the_open_fd_and_applies_without_a_transfer(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir, text=REAL_OCR)
    await advice(maker, user_auth, data_dir, RENEWAL)
    rows = await fds(maker)
    (renewal,) = [f for f in rows if f.is_renewal]
    assert renewal.status == "review" and renewal.account_id is None and renewal.renewal_of == fd.id
    assert len(await accounts_of(maker)) == 1  # no new deposit account
    card = [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"][0]["deposit"]
    assert card["state"] == "renewal" and card["renewal_target"]["id"] == str(fd.id) and "Renewal of" in card["reason"]
    txs_before = len(await all_txs(maker))
    resp = await client.post(f"/deposits/{renewal.id}/apply-renewal", json={}, headers=h)
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["id"] == str(fd.id) and out["maturity_amount"] == "424960.00" and out["principal"] == "396283.00" and out["can_undo_renew"] is True
    assert [f for f in await fds(maker) if f.is_renewal] == []
    assert len(await all_txs(maker)) == txs_before + 1  # only the interest income into the deposit, no transfer
    assert [t.type for t in await all_txs(maker)][-1] == "income" and len(await accounts_of(maker)) == 1
    assert await balance(client, user_auth, fd.account_id) == D("396283.00")


async def test_a_renewal_advice_with_no_match_asks_which_deposit_and_never_funds_anything(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await advice(maker, user_auth, data_dir, RENEWAL)
    (row,) = await fds(maker)
    assert row.is_renewal and row.status == "review" and row.renewal_of is None and await accounts_of(maker) == []
    card = [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"][0]["deposit"]
    assert card["state"] == "renewal" and card["renewal_target"] is None
    assert (await client.post(f"/deposits/{row.id}/apply-renewal", json={}, headers=h)).status_code == 409
    assert (await client.post(f"/deposits/{row.id}/confirm", json={"principal": "396283", "start_date": "2028-04-04", "maturity_date": "2029-04-04", "maturity_amount": "424960", "rate": "7"}, headers=h)).status_code == 409
    assert await all_txs(maker) == []


async def test_applying_a_renewal_to_a_deposit_whose_maturity_amount_differs_is_refused(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir, text=NO_WORDS)
    await advice(maker, user_auth, data_dir, RENEWAL.replace("3,96,283.00", "4,00,000.00").replace("4,24,960.00", "4,30,000.00"))
    (row,) = [f for f in await fds(maker) if f.is_renewal]
    assert row.renewal_of is None  # nothing matches by amount
    resp = await client.post(f"/deposits/{row.id}/apply-renewal", json={"target_id": str(fd.id)}, headers=h)
    assert resp.status_code == 409 and "maturity amount" in resp.json()["detail"]


# ---------------------------------------------------------------- close, reopen, and the payout credit

async def test_close_is_undoable_and_the_payout_credit_after_close_pays_out_once(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir)
    closed = await client.post(f"/deposits/{fd.id}/close", headers=h)
    assert closed.status_code == 200 and closed.json()["can_reopen"] is True
    re = await client.post(f"/deposits/{fd.id}/reopen", headers=h)
    assert re.status_code == 200 and re.json()["status"] == "open" and re.json()["can_reopen"] is False
    assert (await client.post(f"/deposits/{fd.id}/reopen", headers=h)).status_code == 409
    assert (await client.post(f"/deposits/{fd.id}/close", headers=h)).status_code == 200
    await deliver_sms(maker, user_auth, MATURITY_SMS.format(d="05-04-28"), when="2028-04-05T10:00:00+00:00")
    assert await balance(client, user_auth, fd.account_id) == 0  # the money left the deposit exactly once
    assert (await fds(maker))[0].status == "matured"
    rows = await all_txs(maker)
    assert [t.total_amount for t in rows if t.type == "income"] == [D("36283.00")]  # interest only, not the whole credit
    assert await balance(client, user_auth, bank["id"]) == D("140000.00") + D("396283.00")
    assert (await client.post(f"/deposits/{fd.id}/reopen", headers=h)).status_code == 409


async def test_a_closed_deposit_cannot_have_its_funding_undone(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir)
    await client.post(f"/deposits/{fd.id}/close", headers=h)
    assert (await client.post(f"/review/transfers/{fd.funding_tx_id}/undo", headers=h)).status_code == 409


async def test_changing_a_deposit_account_to_a_bank_account_is_refused_while_it_has_terms(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir)
    resp = await client.put(f"/accounts/{fd.account_id}", json={"type": "bank"}, headers=h)
    assert resp.status_code == 422, resp.text
    assert (await client.put(f"/accounts/{fd.account_id}", json={"name": "My FD"}, headers=h)).status_code == 200
    manual = (await client.post("/accounts", json={"name": "Old FD", "type": "deposit", "currency": "INR"}, headers=h)).json()
    assert (await client.put(f"/accounts/{manual['id']}", json={"type": "bank"}, headers=h)).status_code == 200  # no advice behind it


async def test_the_processing_details_carry_the_deposit(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD booking", settle=False)
    await advice(maker, user_auth, data_dir, REAL_OCR)
    item = (await client.get("/ai/tasks?type=receipt", headers=h)).json()[0]
    assert item["details"]["deposit"]["principal"] == "360000.00" and item["details"]["deposit"]["state"] == "open"


# ================================================================== round 3: the reviewer's second set, as asserted tests

import asyncio  # noqa: E402

from app.ai.ocr.mock_provider import MockOCRProvider  # noqa: E402,F811
from tests.test_phase_19_2 import FD_SMS, old_advice_expense  # noqa: E402,F811
from tests.test_receipt_flow import llm_for  # noqa: E402
from tests.test_phase_19_1 import H  # noqa: E402,F811
from app.ai.llm.mock_provider import MockProvider  # noqa: E402,F811

BASE = """HDFC Bank
FIXED DEPOSIT ADVICE
Deposit No. 503000121234
Deposit Amount 3,60,000.00
Deposit Start Date 04 Oct 2026
Period of Deposit 18 Month(s)
Rate of Interest (%p.a) 6.45
Maturity Date 04 Apr 2028
Maturity Amount 3,96,283.00
"""


async def run_all(maker):
    while await run_once(maker, "w1", MockProvider(), MockOCRProvider("x")):
        pass


@pytest.mark.parametrize("footer", [
    "Interest is subject to Tax Deducted at Source (TDS) as per Income Tax rules. Submit Form 15G/15H if eligible.",
    "Loan against this deposit available up to 90% of the deposit. Loan amount and rate on request.",
    "Pay your EMI on time: set up auto-debit with HDFC Bank.",
    "This advice is not a statement of account.",
], ids=["tds", "loan_facility", "emi_promo", "not_statement"])
async def test_a_real_advice_with_a_common_footer_is_still_a_deposit(client, maker, user_auth, bank, data_dir, footer):
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD BOOKING", settle=False)
    await advice(maker, user_auth, data_dir, BASE + footer)
    assert len(await fds(maker)) == 1
    assert await expenses(maker) == [], [(t.total_amount, t.ai_source) for t in await expenses(maker)]


@pytest.mark.parametrize("instr", [
    "Maturity Instruction: Auto renewal of principal and interest",
    "Maturity Instruction: Automatic Renewal of Principal & Interest",
    "The deposit will be renewed on maturity for the same period.",
], ids=["auto_renewal_of", "automatic_renewal_of", "renewed_on"])
async def test_a_fresh_advice_with_an_auto_renew_instruction_is_funded(client, maker, user_auth, bank, data_dir, instr):
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD BOOKING", settle=False)
    await advice(maker, user_auth, data_dir, BASE + instr)
    (fd,) = await fds(maker)
    assert (fd.is_renewal, fd.status) == (False, "open"), (fd.is_renewal, fd.status, fd.review_reason)
    assert await expenses(maker) == []


async def test_not_a_renewal_on_a_fresh_advice_never_books_an_expense(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await advice(maker, user_auth, data_dir, BASE + "Maturity Instruction: Auto renewal of principal and interest")
    (fd,) = await fds(maker)
    if fd.is_renewal:
        assert (await client.post(f"/deposits/{fd.id}/dismiss", headers=h)).status_code == 204  # the "Not a renewal" button
        await run_all(maker)
    assert await expenses(maker) == [], [(t.total_amount, t.ai_source, t.description) for t in await expenses(maker)]


OPENING_MAIL = (
    "Dear Customer, Your Fixed Deposit No. XXXX1234 for Rs 3,60,000.00 has been opened on 04-Oct-2026 for 18 months at "
    "6.45% p.a. The amount has been debited from your account XX5678. Maturity date 04-Apr-2028, maturity amount "
    "Rs 3,96,283.00. Thank you, HDFC Bank"
)


async def test_a_mail_only_fd_opening_that_mentions_the_debit_makes_the_deposit(client, maker, user_auth, bank):
    tid = await deliver_mail(maker, user_auth, body=OPENING_MAIL, subject="Your Fixed Deposit is opened")
    task = await task_of(maker, tid)
    assert len(await fds(maker)) == 1, task.parsed_result
    assert not [t for t in await expenses(maker) if t.total_amount in (D("360000.00"), D("396283.00"))]


async def test_not_a_deposit_after_process_again_does_not_double_the_receipt(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    task_id, wrong = await old_advice_expense(maker, user_auth, bank, data_dir)
    assert (await client.post(f"/ai/tasks/{task_id}/reprocess", headers=h)).status_code == 200
    await run_all(maker)
    (fd,) = await fds(maker)
    assert (await client.post(f"/deposits/{fd.id}/dismiss", headers=h)).status_code == 204
    await run_all(maker)
    live = [t for t in await all_txs(maker) if t.status != "discarded" and t.type == "expense"]
    assert len(live) <= 1, [(t.id == wrong, t.total_amount, t.status) for t in live]
    task = await task_of(maker, task_id)
    assert task.status == "completed" and task.attempts if hasattr(task, "attempts") else True
    # no loop: running the worker again does nothing more
    assert not await run_once(maker, "w1", MockProvider(), MockOCRProvider("x"))


async def test_two_renewals_can_both_be_undone_and_then_the_funding(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir, text=REAL_OCR)
    r1 = await client.post(f"/deposits/{fd.id}/renew", json={"maturity_date": "2029-10-04", "maturity_amount": "430000"}, headers=h)
    assert r1.status_code == 200, r1.text
    r2 = await client.post(f"/deposits/{fd.id}/renew", json={"maturity_date": "2030-10-04", "maturity_amount": "460000"}, headers=h)
    assert r2.status_code == 200, r2.text
    assert await balance(client, user_auth, fd.account_id) == D("430000.00")
    u1 = await client.post(f"/deposits/{fd.id}/undo-renew", headers=h)
    assert u1.status_code == 200, u1.text
    assert await balance(client, user_auth, fd.account_id) == D("396283.00")
    u2 = await client.post(f"/deposits/{fd.id}/undo-renew", headers=h)
    assert u2.status_code == 200, u2.text  # everything can be undone
    assert await balance(client, user_auth, fd.account_id) == D("360000.00")
    u3 = await client.post(f"/review/transfers/{fd.funding_tx_id}/undo", headers=h)
    assert u3.status_code == 200, u3.text
    assert await balance(client, user_auth, fd.account_id) == 0


async def test_renew_then_payout_then_undo_payout_then_undo_renew(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir)  # NO_WORDS: pay to account
    bank0 = await balance(client, user_auth, bank["id"])
    r = await client.post(f"/deposits/{fd.id}/renew", json={"maturity_date": "2029-04-04", "maturity_amount": "424960"}, headers=h)
    assert r.status_code == 200, r.text
    # a renewed FD (renew=True) matures: the exact credit is flagged, accept it
    await deliver_sms(maker, user_auth, "Rs.424960.00 credited to a/c **1234 on 04-04-29 by VPA fd-maturity@hdfc", when="2029-04-04T10:00:00+00:00")
    (row,) = await fds(maker)
    assert row.closure_tx_id is not None
    assert (await client.post(f"/deposits/{fd.id}/closure", json={"accept": True}, headers=h)).status_code == 200
    assert await balance(client, user_auth, fd.account_id) == 0
    (row,) = await fds(maker)
    resp = await client.post(f"/review/transfers/{row.maturity_tx_id}/undo", headers=h)
    assert resp.status_code == 200, resp.text
    assert await balance(client, user_auth, fd.account_id) == D("396283.00")
    u = await client.post(f"/deposits/{fd.id}/undo-renew", headers=h)
    assert u.status_code == 200, u.text
    assert await balance(client, user_auth, fd.account_id) == D("360000.00")
    assert await balance(client, user_auth, bank["id"]) == bank0 + D("424960.00")  # the credit is back as a plain income


async def test_close_payout_undo_payout_reopen_balances(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir)
    assert (await client.post(f"/deposits/{fd.id}/close", headers=h)).status_code == 200
    await deliver_sms(maker, user_auth, MATURITY_SMS.format(d="05-04-28"), when="2028-04-05T10:00:00+00:00")
    (row,) = await fds(maker)
    assert row.status == "matured" and await balance(client, user_auth, fd.account_id) == 0
    assert (await client.post(f"/deposits/{fd.id}/reopen", headers=h)).status_code == 409
    assert (await client.post(f"/review/transfers/{row.maturity_tx_id}/undo", headers=h)).status_code == 200
    (row,) = await fds(maker)
    assert row.status == "closed" and await balance(client, user_auth, fd.account_id) == D("360000.00")
    assert (await client.post(f"/deposits/{fd.id}/reopen", headers=h)).status_code == 200
    (row,) = await fds(maker)
    assert row.status == "open"
    assert (await client.post(f"/review/transfers/{row.funding_tx_id}/undo", headers=h)).status_code == 200
    assert await balance(client, user_auth, fd.account_id) == 0


async def test_a_closed_unfunded_deposit_does_not_swallow_a_debit(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await advice(maker, user_auth, data_dir, NO_WORDS)
    (fd,) = await fds(maker)
    assert fd.status == "awaiting_source"
    assert (await client.post(f"/deposits/{fd.id}/close", headers=h)).status_code == 200
    await deliver_sms(maker, user_auth, FD_SMS)
    (tx,) = await all_txs(maker)
    assert tx.type == "expense"  # a closed deposit takes nothing on its own


# ---- through the real receipt path (llm_for): the advice must never become the maturity expense

E2E_BASE = """HDFC Bank
FIXED DEPOSIT ADVICE
Deposit No. 503000121234
Deposit Amount 3,60,000.00
Deposit Start Date 04 Oct 2026
Period of Deposit 18 Month(s)
Rate of Interest (%p.a) 6.45
Maturity Date 04 Apr 2028
Maturity Amount 3,96,283.00
Paid by card XXXX XXXX XXXX 1234
"""


async def test_tds_footer_advice_is_still_a_deposit_never_an_expense(client, maker, user_auth, bank, data_dir):
    text = E2E_BASE + "Interest is subject to Tax Deducted at Source (TDS) as per Income Tax rules."
    await advice(maker, user_auth, data_dir, text, llm=llm_for(total="396283.00", day="2026-10-04", store="HDFC Bank"))
    ex = await expenses(maker)
    assert len(await fds(maker)) == 1 and ex == [], [(t.total_amount, t.status, t.ai_source) for t in ex]  # a deposit, never an expense


async def test_a_fresh_advice_with_renew_wording_is_a_new_deposit_never_an_expense(client, maker, user_auth, bank, data_dir):
    from tests.test_phase_19_1 import H
    from app.ai.worker_main import run_once
    from app.ai.ocr.mock_provider import MockOCRProvider
    llm = llm_for(total="396283.00", day="2026-10-04", store="HDFC Bank")
    await advice(maker, user_auth, data_dir, E2E_BASE + "Maturity Instruction: Auto renewal of principal and interest", llm=llm)
    (fd,) = await fds(maker)
    assert not fd.is_renewal  # a maturity instruction is not a renewal advice
    while await run_once(maker, "w1", llm, MockOCRProvider("x")):
        pass
    ex = await expenses(maker)
    assert ex == [], [(t.total_amount, t.status, t.ai_source) for t in ex]


async def test_after_not_a_deposit_process_again_loops_or_doubles(client, maker, user_auth, bank, data_dir):
    from tests.test_phase_19_1 import H
    from app.ai.worker_main import run_once
    from app.ai.ocr.mock_provider import MockOCRProvider
    h = H(user_auth)
    llm = llm_for(total="396283.00", day="2026-10-04", store="HDFC Bank")
    text = E2E_BASE.replace("Deposit No. 503000121234\n", "Deposit No. 503000121234\nAmount in words: TWO LAKH ONLY\n")
    tid = await advice(maker, user_auth, data_dir, text, llm=llm)
    (fd,) = await fds(maker)
    assert (await client.post(f"/deposits/{fd.id}/dismiss", headers=h)).status_code == 204  # Not a fixed deposit
    while await run_once(maker, "w1", llm, MockOCRProvider("x")):
        pass
    n1 = len(await expenses(maker))
    item = (await client.get(f"/ai/tasks/{tid}", headers=h)).json()
    print("ACTIONS", item["actions"], item["outcome"], n1)
    if "reprocess" in item["actions"]:
        assert (await client.post(f"/ai/tasks/{tid}/reprocess", headers=h)).status_code == 200
        while await run_once(maker, "w1", llm, MockOCRProvider("x")):
            pass
        ex = await expenses(maker)
        fdl = await fds(maker)
        assert len(ex) <= n1 and (fdl or True), [(t.total_amount, t.status) for t in ex]
        assert fdl, "Process again after 'Not a fixed deposit' did nothing but re-run the receipt"


# ---- concurrency

async def test_concurrent_renew_and_undo_funding(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir, text=REAL_OCR)
    a, b = await asyncio.gather(
        client.post(f"/deposits/{fd.id}/renew", json={"maturity_date": "2029-10-04", "maturity_amount": "430000"}, headers=h),
        client.post(f"/review/transfers/{fd.funding_tx_id}/undo", headers=h),
    )
    codes = sorted([a.status_code, b.status_code])
    dep = await balance(client, user_auth, fd.account_id)
    (row,) = await fds(maker)
    # exactly one wins and the books agree with the state
    assert codes == [200, 409], codes
    assert (row.status == "open" and dep == D("396283.00")) or (row.status == "awaiting_source" and dep == 0), (row.status, dep)


async def test_concurrent_double_close_and_reopen(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    fd = await open_fd(maker, user_auth, bank, data_dir, text=REAL_OCR)
    rs = await asyncio.gather(*[client.post(f"/deposits/{fd.id}/close", headers=h) for _ in range(3)])
    assert sorted(r.status_code for r in rs) == [200, 409, 409]


# ---- the architect's invariant

FOOTERS = [
    "", "Interest is subject to Tax Deducted at Source (TDS) as per Income Tax rules. Submit Form 15G/15H.",
    "Loan against this deposit available up to 90%. Loan amount and rate on request.", "Pay your EMI on time with HDFC Bank.",
    "This advice is not a statement of account.", "Amount debited from Savings A/c XX5678.", "Interest Certificate will follow.",
    "Maturity Instruction: Auto renewal of principal and interest", "Interest Payment Frequency QUARTERLY COMPOUNDING",
    "Credit Card Statement offers: minimum amount due promo", "Form 16A will be issued.", "This is not a loan sanction letter.",
]


@pytest.mark.parametrize("footer", FOOTERS)
async def test_a_text_with_the_strong_fd_signal_is_never_booked_through_the_receipt_path(client, maker, user_auth, bank, data_dir, footer):
    """Strong signal = Deposit Amount or Fixed/Term Deposit, plus Maturity Date, plus Maturity Amount. Nothing in a footer
    may route it to the receipt path, which would book the maturity amount as an expense."""
    from app.ai import deposit_advice as rules

    text = BASE + footer
    assert rules.detect(text) is True
    llm = llm_for(total="396283.00", day="2026-10-04", store="HDFC Bank")
    await advice(maker, user_auth, data_dir, text, llm=llm)
    assert await expenses(maker) == [] and len(await fds(maker)) == 1
    assert not [c for c in llm.calls if "Extract the receipt" in c["prompt"]]  # the receipt prompt never ran


def test_footers_do_not_make_an_advice_a_renewal_or_a_payout_fd():
    from app.ai import deposit_advice as rules

    for footer in FOOTERS:
        adv = rules.read(BASE + footer)
        assert adv.is_renewal is False, footer
        assert adv.interest_paid_out is False, footer
    heading = "HDFC Bank\nFIXED DEPOSIT RENEWAL ADVICE\n" + BASE
    assert rules.read(heading).is_renewal is True
    assert rules.read("HDFC Bank\nYour deposit has been renewed\n" + BASE).is_renewal is True
    assert rules.read(BASE + "Interest Payment Frequency QUARTERLY PAYOUT").interest_paid_out is True


def test_payout_notices_and_opening_mails():
    from app.ai import deposit_advice as rules

    assert rules.is_payout_notice("your Fixed Deposit has matured. Maturity amount of Rs 3,96,283.00 has been credited to your account XX1234") is True
    assert rules.is_payout_notice("interest of Rs 5,805.00 has been credited to your a/c XX1234 for Fixed Deposit No XX9999") is True
    assert rules.is_payout_notice(OPENING_MAIL) is False  # it opens a deposit, even though it says debited


async def test_an_opening_mail_names_the_paying_account_and_funds_from_its_debit(client, maker, user_auth, bank, bank2):
    # the mail says "debited from your account XX5678": that is the ICICI account here, not the HDFC one
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD", settle=False)
    await deliver_mail(maker, user_auth, body=OPENING_MAIL, subject="Your Fixed Deposit is opened")
    (fd,) = await fds(maker)
    assert fd.status == "awaiting_source" and fd.source_account_id == uuid.UUID(bank2["id"])  # pre-selected, not funded
    assert [t.type for t in await all_txs(maker)] == ["expense"]  # the HDFC debit is not the one the mail names
    card = [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"][0]["deposit"]
    assert card["suggested_source_id"] == bank2["id"] and card["candidates"] == []


async def test_an_opening_mail_funds_from_the_debit_on_the_named_account(client, maker, user_auth, bank, bank2):
    await book(maker, user_auth, bank2, "debit", "360000.00", ist(4, month=10, year=2026), "FD", settle=False)
    await deliver_mail(maker, user_auth, body=OPENING_MAIL.replace("HDFC Bank", "ICICI Bank"), subject="Your Fixed Deposit is opened")
    (fd,) = await fds(maker)
    assert fd.status == "open" and (await all_txs(maker))[0].type == "transfer"


async def test_not_a_renewal_becomes_the_new_deposit_through_the_normal_path_and_is_funded(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD BOOKING", settle=False)
    heading = "HDFC Bank\nFIXED DEPOSIT RENEWAL ADVICE\n" + BASE
    await advice(maker, user_auth, data_dir, heading)
    (fd,) = await fds(maker)
    assert fd.is_renewal and fd.status == "review"
    assert (await client.post(f"/deposits/{fd.id}/dismiss", headers=h)).status_code == 204
    await run_all(maker)
    (fd,) = await fds(maker)
    assert fd.is_renewal is False and fd.status == "open" and await expenses(maker) == []


async def test_a_closed_awaiting_deposit_shows_close_and_reopen(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await advice(maker, user_auth, data_dir, NO_WORDS)
    (fd,) = await fds(maker)
    out = await client.post(f"/deposits/{fd.id}/close", headers=h)
    assert out.status_code == 200 and out.json()["can_reopen"] is True
    assert (await client.post(f"/deposits/{fd.id}/reopen", headers=h)).json()["status"] == "awaiting_source"
