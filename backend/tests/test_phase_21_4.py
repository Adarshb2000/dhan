"""Phase 21.4 - a brand-new fixed deposit advice is not a renewal.

The owner's real HDFC advice (label/value layout) carries "New Deposit" and "Initial Deposit", a maturity instruction
"RENEW PRINCIPAL AND INTEREST" and T&C about "renewed deposits". A renewal HEADING (or a mail subject) above it made it a
renewal. Rules now: an explicit new-deposit marker beats a heading; the deposit number printed decides (a number of the
user's own deposit = renewal, a number nobody has = new deposit); a renewal heading with an unknown number still offers
"It's a new deposit" in one tap, and that works on rows stored by the earlier version."""
import json
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from tests.test_phase_19_2 import (  # noqa: F401
    _secrets_key, data_dir, maker, bank, bank2, advice, deliver_mail, fds, accounts_of, expenses, pending, open_fd,
)
from tests.test_phase_19_2_adv import run_all
from tests.test_phase_19_1 import H, book, ist
from app.ai import deposit_advice as rules
from app.ai import deposits
from app.models import AITask, FixedDeposit

NUMBER = "50301428705117"

TC = (
    "Thank you for banking with us. This is a system generated Advice, and hence does not require any Signature.\n"
    'IMPORTANT:- "As per section 397(2) of Income-tax Act,2025, TDS will be deducted on interest at applicable rates."\n'
    "Terms & Conditions: For renewed deposits, the new deposit amount consists of the original deposit amount plus Interest "
    "Less TDS, if any. For reinvestment deposit, the interest reinvested is post TDS recovery."
)


def hdfc(number=NUMBER, *, marker=True, heading="", bank_line="", principal="3,60,000.00", start="04 Oct 2026",
         period="18 Month(s)", rate="6.4500", maturity="04 Apr 2028", amount="3,96,283.00", tc=TC):
    """The owner's real HDFC layout (a PDF text layer: label/value rows, then the amounts table)."""
    kind = "New Deposit\n                           INITIAL DEPOSIT\n" if marker else ""
    return f"""{heading}{bank_line}Deposit Account            {number}
Cust ID of 1st Applicant   349550752
Deposit Branch Name        BENGALURU - INDIRA NAGAR CMH R
Deposit Type               REINVEST. DEPOSIT
                           {kind}Deposit Amount | Deposit Start Date | Period of Deposit | Rate of Interest (%p.a) | Maturity Date | Maturity + Amount (in Rs.)
{principal}    | {start}        | {period}       | {rate}                  | {maturity}   | {amount}
Mode of operations             SINGLE
Nominee                        Registered
Interest Payment Frequency     ON MATURITY
Maturity Instruction           RENEW PRINCIPAL AND INTEREST
{tc}
"""


RENEWED_TERMS = dict(principal="3,96,283.00", start="04 Apr 2028", period="12 Month(s)", rate="7.0000", maturity="04 Apr 2029", amount="4,24,960.00")


# ---------------------------------------------------------------- the text rules

@pytest.mark.parametrize("heading", ["", "Fixed Deposit Renewal Advice\n", "Fixed Deposit Booking/Renewal Advice\n"])
def test_the_owners_layout_with_a_new_deposit_marker_is_never_a_renewal_by_heading(heading):
    adv = rules.read(hdfc(heading=heading))
    assert adv.new_marker is True and adv.is_renewal is False
    assert adv.number_last4 == "5117" and adv.number_printed and adv.number_full == NUMBER
    assert adv.complete()


def test_the_heading_is_what_made_it_a_renewal_not_the_instruction_or_the_footer():
    # Without a heading the same document is not a renewal, with every other line unchanged.
    plain = hdfc(marker=False)
    assert rules.renewal_in_heading(plain) is False and rules.read(plain).is_renewal is False
    assert rules.renewal_in_heading("Fixed Deposit Renewal Advice\n" + plain) is True


def test_footer_only_renewed_deposits_text_is_no_renewal_and_no_new_marker():
    for text in (hdfc(marker=False), hdfc(marker=False, tc="Terms: For renewed deposits, the new deposit amount is the old one plus interest.")):
        adv = rules.read(text)
        assert adv.is_renewal is False and adv.new_marker is False


@pytest.mark.parametrize("cell", ["New Deposit", "INITIAL DEPOSIT", "Fresh Deposit", "Deposit Type | New FD", "Deposit Type New Fixed Deposit"])
def test_new_deposit_markers(cell):
    assert rules.new_deposit_marker(f"Deposit Type   {cell}\nDeposit Amount 1,000.00") is True


def test_the_full_number_is_only_taken_when_unmasked():
    assert rules.full_number_of(NUMBER) == NUMBER
    assert rules.full_number_of("XXXXXXXX5117") is None



@pytest.mark.parametrize("printed, last4, full", [
    ("503000121234 2026", "1234", "503000121234"),  # a year after the number
    ("503000121234 2026-10-04", "1234", "503000121234"),  # a date after it
    ("503000121234 349550752", "1234", "503000121234"),  # the customer ID after it
    ("503000121234 1500 BENGALURU", "1234", "503000121234"),  # a branch code after it
    ("XXXXXXXX1234 2026", "1234", None),  # masked: never a full number
    ("5030 1428 7051 17", "5117", "50301428705117"),  # HDFC's 14 digits printed in groups
])
def test_the_number_never_takes_the_next_token(printed, last4, full):
    advice = rules.read(hdfc(number=printed))
    assert advice is not None
    assert advice.number_last4 == last4
    assert advice.number_full == full


# ---------------------------------------------------------------- booking

@pytest.mark.parametrize("subject", [None, "Fixed Deposit Renewal Advice", "Fixed Deposit Booking/Renewal Advice"])
async def test_the_owners_advice_is_a_new_deposit_awaiting_its_source(client, maker, user_auth, bank, data_dir, subject):
    if subject is None:
        await advice(maker, user_auth, data_dir, hdfc())
    else:  # a mail: the subject is read as the first line of the text
        await deliver_mail(maker, user_auth, body=hdfc(), subject=subject)
    (fd,) = await fds(maker)
    assert fd.is_renewal is False and fd.status == "awaiting_source" and fd.account_id is not None
    assert fd.number_last4 == "5117" and fd.number_hash and NUMBER not in fd.number_hash
    assert len(await accounts_of(maker)) == 1 and await expenses(maker) == []
    # a plain renewal heading beside a marker: the marker decided, so no existing debit is taken as its funding
    assert fd.validated_by == ("unsure" if subject == "Fixed Deposit Renewal Advice" else "advice")


async def test_the_owners_advice_with_a_number_of_an_open_deposit_is_its_renewal(client, maker, user_auth, bank, data_dir):
    old = await open_fd(maker, user_auth, bank, data_dir, text=hdfc())
    assert old.status == "open" and old.number_hash
    await advice(maker, user_auth, data_dir, hdfc(**RENEWED_TERMS))
    (renewal,) = [f for f in await fds(maker) if f.is_renewal]
    assert renewal.status == "review" and renewal.account_id is None and renewal.renewal_of == old.id
    assert len(await accounts_of(maker)) == 1  # no second deposit account
    card = [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"][0]["deposit"]
    assert card["state"] == "renewal" and card["renewal_target"]["id"] == str(old.id)


async def test_a_true_renewal_advice_with_a_matching_number_is_a_renewal(client, maker, user_auth, bank, data_dir):
    old = await open_fd(maker, user_auth, bank, data_dir, text=hdfc())
    text = hdfc(marker=False, heading="Fixed Deposit Renewal Advice\n", **RENEWED_TERMS)
    await advice(maker, user_auth, data_dir, text)
    (renewal,) = [f for f in await fds(maker) if f.is_renewal]
    assert renewal.renewal_of == old.id and renewal.status == "review"


async def test_a_matching_number_without_any_heading_is_a_renewal(client, maker, user_auth, bank, data_dir):
    old = await open_fd(maker, user_auth, bank, data_dir, text=hdfc())
    await advice(maker, user_auth, data_dir, hdfc(marker=False, **RENEWED_TERMS))
    (renewal,) = [f for f in await fds(maker) if f.is_renewal]
    assert renewal.renewal_of == old.id


async def test_the_same_advice_again_is_a_duplicate_not_a_renewal(client, maker, user_auth, bank, data_dir):
    await open_fd(maker, user_auth, bank, data_dir, text=hdfc())
    await advice(maker, user_auth, data_dir, hdfc() + "\n")
    assert [f for f in await fds(maker) if f.is_renewal] == [] and len(await fds(maker)) == 1


async def test_a_renewal_heading_with_an_unknown_number_offers_the_new_deposit_action_and_it_creates_it(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    await open_fd(maker, user_auth, bank, data_dir, text=hdfc())
    text = hdfc("50301428709999", marker=False, heading="Fixed Deposit Renewal Advice\n", **RENEWED_TERMS)
    await advice(maker, user_auth, data_dir, text)
    (row,) = [f for f in await fds(maker) if f.is_renewal]
    assert row.status == "review" and row.account_id is None
    card = [i for i in await pending(client, user_auth) if i["kind"] == "fixed_deposit"][0]["deposit"]
    assert card["state"] == "renewal" and card["renewal_target"] is None and "new deposit" in card["reason"].lower()
    assert (await client.post(f"/deposits/{row.id}/dismiss", headers=h)).status_code == 204  # "It's a new deposit"
    await run_all(maker)
    rows = await fds(maker)
    new = [f for f in rows if f.id != row.id and f.number_last4 == "9999"]
    assert len(new) == 1 and new[0].is_renewal is False and new[0].status == "awaiting_source" and new[0].account_id is not None
    assert [f for f in rows if f.is_renewal] == [] and await expenses(maker) == []


async def test_a_row_stored_by_the_earlier_version_can_still_be_made_a_new_deposit(client, maker, user_auth, bank, data_dir):
    """The owner's live item: is_renewal in Review, no number hash, written before this change."""
    h = H(user_auth)
    await advice(maker, user_auth, data_dir, hdfc(marker=False, heading="Fixed Deposit Renewal Advice\n"))
    (row,) = await fds(maker)
    assert row.is_renewal
    async with maker() as s:  # what the old code wrote: no hash
        await s.execute(update(FixedDeposit).where(FixedDeposit.id == row.id).values(number_hash=None))
        await s.commit()
    assert (await client.post(f"/deposits/{row.id}/dismiss", headers=h)).status_code == 204
    await run_all(maker)
    (fd,) = await fds(maker)
    assert fd.is_renewal is False and fd.status == "awaiting_source" and fd.account_id is not None


async def test_two_banks_with_the_same_last_four_are_not_a_renewal(client, maker, user_auth, bank, data_dir):
    await open_fd(maker, user_auth, bank, data_dir, text=hdfc(bank_line="HDFC Bank\n"))
    other = hdfc("77700005117", bank_line="ICICI Bank\n", **RENEWED_TERMS)
    await advice(maker, user_auth, data_dir, other)
    assert [f for f in await fds(maker) if f.is_renewal] == []
    assert len(await fds(maker)) == 2
    # the same bank, a different whole number that ends alike: the hash tells them apart too
    await advice(maker, user_auth, data_dir, hdfc("12345675117", bank_line="HDFC Bank\n", **RENEWED_TERMS))
    assert [f for f in await fds(maker) if f.is_renewal] == [] and len(await fds(maker)) == 3


def test_same_deposit_number_without_a_hash_needs_the_same_bank():
    adv = rules.read(hdfc(bank_line="ICICI Bank\n"))
    old = SimpleNamespace(number_last4="5117", number_hash=None, bank_name="HDFC Bank")
    assert deposits.same_deposit_number(old, adv) is False
    old.bank_name = "ICICI Bank"
    assert deposits.same_deposit_number(old, adv) is True
    old.bank_name = None  # an older row that never knew its bank: the last four alone decide
    assert deposits.same_deposit_number(old, adv) is True


# ---------------------------------------------------------------- reviewer cases: the marker, the number, the hash

BODY = """Deposit No. 503000121234
Deposit Amount 3,96,283.00
Deposit Start Date 04 Apr 2028
Period of Deposit 12 Month(s)
Rate of Interest (%p.a) 7.00
Maturity Date 04 Apr 2029
Maturity Amount 4,24,960.00"""


@pytest.mark.parametrize("extra", [
    "Booking Date 04 Apr 2028", "Date of Booking 04 Apr 2028", "Booking Branch BENGALURU", "Renewed on / booked on 04 Apr 2028",
    "New Deposit No. 503000129999", "New FD Number 503000129999",
    "Old Deposit No 503000121234 | New Deposit No 503000129999",
])
def test_a_renewal_heading_survives_ordinary_labels(extra):
    adv = rules.read("HDFC Bank\nFIXED DEPOSIT RENEWAL ADVICE\n" + BODY + "\n" + extra)
    assert adv.is_renewal is True and adv.new_marker is False


def test_the_booking_renewal_subject_decides_neither_way():
    adv = rules.read("Fixed Deposit Booking/Renewal Advice\nHDFC Bank\n" + BODY)
    assert adv.new_marker is False and adv.is_renewal is False and adv.renewal_cue is False


@pytest.mark.parametrize("value", [
    "XXXXXXXX1234 dated 04-04-2028", "XXXXXXXX1234 04 04 2028", "XXXX XXXX 1234 / 0404 2028", "XX301428705117",
])
def test_a_masked_number_is_never_hashed(value):
    assert rules.full_number_of(value) is None


def test_masked_number_read_from_the_advice_has_no_full_number():
    adv = rules.read("HDFC Bank\nFIXED DEPOSIT ADVICE\n" + BODY.replace("Deposit No. 503000121234", "Deposit No. XXXXXXXX1234 dated 04-04-2028"))
    assert adv.number_last4 == "1234" and adv.number_full is None


def test_a_spaced_number_takes_its_last_four_not_its_first():
    assert rules.last_four_of("5030 0012 1234") == "1234" and rules.last_four_of("5030-0012-1234") == "1234"
    assert rules.full_number_of("5030 0012 1234") == "503000121234"
    adv = rules.read("HDFC Bank\nFIXED DEPOSIT ADVICE\n" + BODY.replace("503000121234", "5030 0012 1234"))
    assert adv.number_last4 == "1234" and adv.number_full == "503000121234"


def test_terms_sentences_never_mark_new():
    for tc in [
        "For renewed deposits, the new deposit amount consists of the original deposit amount plus interest.",
        "New deposit will be booked at the prevailing rate.",
        "Booking of new deposit is subject to T&C.",
        "Premature withdrawal of a new FD booked online",
        "Booking Date 04 Apr 2028",
    ]:
        assert rules.new_deposit_marker(tc) is False, tc


RENEWAL_HDFC = """HDFC Bank
FIXED DEPOSIT RENEWAL ADVICE
Deposit No. XXXXXXXX7777
Booking Date 04 Apr 2028
Deposit Amount 3,96,283.00
Deposit Start Date 04 Apr 2028
Period of Deposit 12 Month(s)
Rate of Interest (%p.a) 7.00
Maturity Date 04 Apr 2029
Maturity Amount 4,24,960.00"""


async def test_untracked_renewal_with_booking_date_is_not_auto_booked_as_new(client, maker, user_auth, bank, data_dir):
    await book(maker, user_auth, bank, "debit", "396283.00", ist(4, month=4, year=2028), "NEFT to builder", settle=False)
    await advice(maker, user_auth, data_dir, RENEWAL_HDFC)
    (fd,) = await fds(maker)
    assert fd.is_renewal and fd.status == "review" and fd.funding_tx_id is None


async def test_bank_issues_a_new_number_on_renewal_with_a_booking_label(client, maker, user_auth, bank, data_dir):
    old = await open_fd(maker, user_auth, bank, data_dir, text=hdfc())
    text = hdfc("50301428709999", marker=False, heading="Fixed Deposit Renewal Advice\n", **RENEWED_TERMS) + "Booking Date 04 Apr 2028\n"
    await book(maker, user_auth, bank, "debit", "396283.00", ist(4, month=4, year=2028), "Rent", settle=False)
    await advice(maker, user_auth, data_dir, text)
    rows = [f for f in await fds(maker) if f.id != old.id]
    assert len(rows) == 1 and rows[0].is_renewal and rows[0].funding_tx_id is None


async def test_a_marker_beside_a_renewal_heading_never_auto_funds_from_an_equal_debit(client, maker, user_auth, bank, data_dir):
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "NEFT to builder", settle=False)
    await advice(maker, user_auth, data_dir, hdfc(heading="Fixed Deposit Renewal Advice\n"))
    (fd,) = await fds(maker)
    assert fd.is_renewal is False and fd.status == "awaiting_source" and fd.funding_tx_id is None
    # a debit that arrives later is not taken either
    await book(maker, user_auth, bank, "debit", "360000.00", ist(4, month=10, year=2026), "FD booking", settle=True)
    (fd,) = await fds(maker)
    assert fd.status == "awaiting_source" and fd.funding_tx_id is None


async def test_a_document_with_no_renewal_cue_still_funds_from_the_one_debit(client, maker, user_auth, bank, data_dir):
    fd = await open_fd(maker, user_auth, bank, data_dir, text=hdfc())
    assert fd.status == "open" and fd.funding_tx_id is not None


async def test_full_number_never_leaks(client, maker, user_auth, bank, data_dir, caplog):
    caplog.set_level(logging.DEBUG)
    h = H(user_auth)
    old = await open_fd(maker, user_auth, bank, data_dir, text=hdfc())
    await deliver_mail(maker, user_auth, body=hdfc(**RENEWED_TERMS), subject="Fixed Deposit Booking/Renewal Advice")
    await deliver_mail(maker, user_auth, body=hdfc("50301428709999", marker=False, **RENEWED_TERMS), subject="Fixed Deposit Renewal Advice")
    blobs = [caplog.text]
    async with maker() as s:
        for t in (await s.execute(select(AITask))).scalars():
            blobs.append(json.dumps(t.parsed_result or {}, default=str))
        for f in (await s.execute(select(FixedDeposit))).scalars():
            blobs.append(json.dumps(f.review_fields or {}, default=str))
            blobs.append(json.dumps(f.undo_state or {}, default=str))
            blobs.append(str(f.review_reason) + str(f.maturity_instruction) + str(f.period_text))
            assert f.number_hash is None or len(f.number_hash) == 64
    for url in ("/review/pending", "/deposits", f"/deposits/{old.id}"):
        blobs.append((await client.get(url, headers=h)).text)
    for n in (NUMBER, "50301428709999", "5030 1428"):
        for b in blobs:
            assert n not in b, n


async def test_apply_renewal_copies_the_hash_and_undo_takes_it_back(client, maker, user_auth, bank, data_dir):
    h = H(user_auth)
    old = await open_fd(maker, user_auth, bank, data_dir, text=hdfc())
    async with maker() as s:  # a pre-migration row: no hash
        await s.execute(update(FixedDeposit).where(FixedDeposit.id == old.id).values(number_hash=None))
        await s.commit()
    await advice(maker, user_auth, data_dir, hdfc(**RENEWED_TERMS))
    (row,) = [f for f in await fds(maker) if f.is_renewal]
    assert row.renewal_of == old.id and row.number_hash
    assert (await client.post(f"/deposits/{row.id}/apply-renewal", headers=h, json={})).status_code == 200
    (t,) = [f for f in await fds(maker) if f.id == old.id]
    assert t.number_hash == row.number_hash and t.renewals == 1 and t.undo_state["renews"][-1]["hash_copied"] is True
    assert (await client.post(f"/deposits/{old.id}/undo-renew", headers=h)).status_code == 200
    (t,) = [f for f in await fds(maker) if f.id == old.id]
    assert t.number_hash is None and t.number_last4 == "5117"
    await advice(maker, user_auth, data_dir, hdfc(**RENEWED_TERMS) + " ")  # still a renewal of it (last four, bank unknown)
    ren = [f for f in await fds(maker) if f.is_renewal]
    assert len(ren) == 1 and ren[0].renewal_of == old.id


async def test_hashless_same_bank_last4_goes_to_review_as_a_renewal_known_trade_off(client, maker, user_auth, bank, data_dir):
    """Documented trade-off: a row from before the migration has no hash, so the same bank and last four is asked about in
    Review ("Renewal of X?"), where "It's a new deposit" is one tap. Nothing is booked or funded."""
    old = await open_fd(maker, user_auth, bank, data_dir, text=hdfc(bank_line="HDFC Bank\n"))
    async with maker() as s:
        await s.execute(update(FixedDeposit).where(FixedDeposit.id == old.id).values(number_hash=None))
        await s.commit()
    await advice(maker, user_auth, data_dir, hdfc("99999999995117", bank_line="HDFC Bank\n", principal="1,00,000.00",
                                                   amount="1,10,000.00", start="01 Nov 2026", maturity="01 May 2028"))
    rows = [f for f in await fds(maker) if f.id != old.id]
    assert len(rows) == 1 and rows[0].status == "review" and rows[0].funding_tx_id is None
