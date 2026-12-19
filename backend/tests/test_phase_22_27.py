"""Phase 22.27 - a false card number never stops an order mail; several documents of one purchase are one card.

Mocked providers only. The mails and invoices are synthetic, in the style of a ride and a food order."""

import asyncio
import base64
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import event, select

from app.ai import service as ai_service
from app.ai.llm.mock_provider import MockProvider
from app.ai.ocr.mock_provider import MockOCRProvider
from app.ai.parsing import number_printed
from app.ai.processing import recheck_review
from app.ai.purchase import Node, group, references
from app.ai.worker_main import run_once
from app.models import AITask, TransactionEvidence
from tests.pdf_fixtures import text_pdf
from tests.test_phase_16_2 import make_account
from tests.test_phase_18_1 import PLAIN_DEBIT, _secrets_key, acct, maker, sms, task_of, txs, uid  # noqa: F401
from tests.test_phase_22_21 import H, components, count, pending
from tests.test_receipt_flow import CAT_KEY, STRUCT_KEY, data_dir  # noqa: F401
from tests.test_review import register_other

DAY = "2025-12-05"
MAIL_AT = "2025-12-05T10:00:00+00:00"  # 15:30 IST
BANK_AT = "2025-12-05T09:58:00+00:00"
ORDER = "20251205778123"
EAT = f"Hi, your EatClub order is on its way.\nOrder No. {ORDER}\nBill total Rs 308.00\nPaid online\nPhone: XXXXXX4821"
EAT_INVOICE_MAIL = f"Thanks for ordering with EatClub.\nOrder ID: {ORDER}\nTotal paid: Rs 308.00\nYour invoice is attached."
EAT_PDF = f"EatClub Kitchens\nTax Invoice No: INV-55120\nOrder No: {ORDER}\nDate 05/12/2025\nPaneer Bowl 188.00\nLemonade 120.00\nTotal 308.00"
RIDE = "Thanks for riding, A.\nTrip ID 7781234561\nTotal Rs 181.86\nPayments: UPI\n5 December 2025"
ITEMS = [{"name": "Paneer Bowl", "total": "188"}, {"name": "Lemonade", "total": "120"}]


# ------------------------------------------------------------------ the number (pure)


@pytest.mark.parametrize(
    "text_",
    [
        "Your A/c XX1234 is debited", "a/cXX1234 debited", "AC X1234", "AcctXX1234", "A/C *1234", "A/c no. 1234", "Card ending with 1234",
        "Credit Card No. 4111 XXXX XXXX 1234", "a/c ...1234", "A/c no. 50100123451234", "A/c XXXXXX51234", "HDFC Bank Credit Card 1234 at SHOP",
        "Visa \u2022\u2022\u2022\u2022 1234", "Card Number:\n1234", "last 4 digits of card: 1234", "ICICI Bank Acct 1234 debited", "card xx1234.",
        # a table split over lines, glued words, banks and wallets named beside it, a mask before a comma, a bare number in an alert
        "Card\n1234\nAmount\nRs 5", "Account\n1234", "debited A/cNo.1234", "Cardending 1234", "OneCard 1234", "Paid from HDFC Bank - 1234", "FASTag Wallet 1234",
        "A/c XX1234,2 Dec", "Rs 500 debited from 1234 at SHOP", "Your card has been used. Number in use: (1234)",
    ],
)
def test_a_printed_card_or_account_number_counts(text_):
    assert number_printed(text_, "1234")


@pytest.mark.parametrize(
    "text_",
    [
        "Order No. 20261231234", "Order #1234", "Order ID: EC-991234", "Trip ID 8841234", "Paid by card\nOrder no 991234", "Paid by card for order 1234",
        "Phone: XXXXXX1234", "Mobile ******1234", "Call 1800 266 1234", "Payment mode: Card\n99881234", "Total Rs.1234 card", "9876541234@ybl",
        "EATX1234", "card payment of Rs 1234", "Rs 1234 debited", "Debited for order no 991234", "Order 1234 debited", "debited on Dec 5, 1234", "Payment mode: Card\n1234 items", "nothing here", "",
    ],
)
def test_other_numbers_do_not(text_):
    assert not number_printed(text_, "1234")


def test_hostile_text_is_read_in_linear_time():
    started = datetime.now()
    for junk in ("x" * 60_000, "1234" * 15_000, "card " * 12_000 + "1234", "X1234 " * 10_000, "order no " * 8_000, "order no." + " " * 50_000):
        number_printed(junk, "1234")
        references(junk)
    assert datetime.now() - started < timedelta(seconds=6)


def test_references_need_their_label_and_are_no_date_or_amount():
    assert references("Order No. 20261231\nOrder Total Rs 308") == {"order": ["20261231"]}
    assert references("Order ID: EC-1234 Invoice No.: 26-27/00123") == {"order": ["EC1234"], "invoice": ["262700123"]}
    assert references("Trip ID\n7781234561") == {"trip": ["7781234561"]}
    assert references("Bill No: 42 Order #77") == {"invoice": ["42"], "order": ["77"]}
    # no number of one purchase: a count, the total, a phone in a UPI address, the first block of a longer number
    for junk in ("Order: 2 items", "Bill: 308", "Payment: Rs308", "Payment ID: 9876543210", "Payment ref: 9876543210@ybl", "Txn no: 1234 5678 9012"):
        assert references(junk) == {}
    for junk in ("Order: 2026-12-18", "Order: 308.00", "Order Total: 308.00", "Invoice Date: 18-12-2026", None, ""):
        assert references(junk) == {}


# ------------------------------------------------------------------ the groups (pure)


def node(kind="mail", total="308", day=5, shop="EatClub", order=None, invoice=None, **kw):
    refs = {k: frozenset([v]) for k, v in (("order", order), ("invoice", invoice)) if v}
    return Node(uuid.uuid4(), kind, D(total), kw.pop("currency", "INR"), date(2025, 12, day), shop, refs, **kw)


def shape(*nodes):
    g = group(list(nodes))
    names = {n.id: i for i, n in enumerate(nodes)}
    return ([sorted(names[i] for i in s) for s in g.sure], [sorted(names[i] for i in s) for s in g.ask])


def test_what_is_one_purchase():
    assert shape(node(order="ORD12345"), node(order="ORD12345", shop="Other name")) == ([[0, 1]], [])
    assert shape(node("file"), node("mail", total="308.40", day=6)) == ([[0, 1]], [])
    invoice = node("file", shop="Fresh Foods Pvt Ltd", day=9)
    assert shape(invoice, node(carried=frozenset([str(invoice.id)]))) == ([[0, 1]], [])


@pytest.mark.parametrize(
    "a, b",
    [
        ({"order": "ORD12345"}, {"order": "ORD99999"}),  # two real orders
        ({"kind": "file", "invoice": "INV12345"}, {"invoice": "INV99999"}),
        ({"order": "ORD12345"}, {"order": "ORD12345", "total": "309"}),
        ({"kind": "file"}, {"day": 7}),
        ({"kind": "file"}, {"currency": "USD"}),
        ({"kind": "file"}, {"shop": "Curry House"}),
        ({"kind": "file"}, {"shop": None}),
        ({"kind": "file"}, {"apart": True}),
        ({"order": "ORD12345", "rrn": "111111111111"}, {"order": "ORD12345", "rrn": "222222222222"}),
    ],
)
def test_what_is_not(a, b):
    assert shape(node(**a), node(**b)) == ([], [])


def test_two_mails_without_a_number_are_only_asked_about():
    assert shape(node(), node()) == ([], [[0, 1]])
    assert shape(node("file"), node("file")) == ([], [])  # two files: the possible duplicate card asks
    # an invoice and its mail are sure; a second mail no number ties to them is not
    invoice = node("file")
    assert shape(invoice, node(carried=frozenset([str(invoice.id)])), node()) == ([[0, 1]], [[0, 1, 2]])
    assert group([invoice, m := node(carried=frozenset([str(invoice.id)])), node()]).mates(m.id) == {invoice.id}


def test_the_total_printed_as_a_bill_number_ties_nothing():
    assert shape(node(invoice="308"), node(invoice="308")) == ([], [[0, 1]])
    assert shape(node(total="12345", invoice="RS12345"), node(total="12345", invoice="RS12345", shop="Curry House")) == ([], [])
    assert shape(node(invoice="42"), node(invoice="42")) == ([[0, 1]], [])


def test_a_document_that_fits_two_orders_stays_alone():
    assert shape(node(order="ORD12345"), node(order="ORD99999"), node("file")) == ([], [])
    assert shape(node(order="ORD12345"), node("file", order="ORD12345"), node(order="ORD99999"), node()) == ([[0, 1]], [])
    assert shape(node("file", day=4), node(day=5), node("file", day=6)) == ([], [])  # a chain spans two days


# ------------------------------------------------------------------ end to end helpers


async def drain(maker, llm=None):  # noqa: F811
    while await run_once(maker, "w1", llm or MockProvider(), MockOCRProvider()):
        pass


def answer(merchant, amount, last_four=None, **kw):
    return {"amount": amount, "type": "debit", "last_four_digits": last_four, "merchant": merchant, "date": DAY, "currency": "INR",
            "is_transaction": True, **kw}


async def mail(maker, user_auth, body, read, *, subject="Your order", pdf=None, struct=None, at=MAIL_AT, sender="EatClub <no-reply@eat.example>", process=True):  # noqa: F811
    decoded = [("invoice.pdf", text_pdf(pdf))] if pdf else []
    task = await ai_service.build_email_task(uid(user_auth), sender, subject, body, decoded, received_at=datetime.fromisoformat(at))
    async with maker() as s:
        s.add(task)
        await s.commit()
    if process:
        replies = {f"Body: {body[:30]}": read}
        if struct:
            replies[STRUCT_KEY] = struct
            replies[CAT_KEY] = {"categories": ["expenses/food/dining-out"] * 2}
        await drain(maker, MockProvider(replies))
    return task.id


def invoice_read(**kw):
    return {"store_name": "EatClub", "date": DAY, "total_amount": "308.00", "currency": "INR", "items": ITEMS, "time": None, **kw}


async def eatclub(maker, user_auth, *, first=EAT, with_number="8123"):  # noqa: F811
    """The owner's case: an order mail, then the mail that carried the invoice, then (chained) the invoice. The model gives
    the last digits of the order number as a card."""
    order = await mail(maker, user_auth, first, answer("EatClub", "308.00", with_number))
    carrier = await mail(maker, user_auth, EAT_INVOICE_MAIL, answer("EatClub", "308.00", with_number), pdf=EAT_PDF, struct=invoice_read())
    return order, carrier


async def rides(maker, user_auth, body=RIDE):  # noqa: F811
    one = await mail(maker, user_auth, body, answer("Uber", "181.86", "4561"), subject="Your trip with Uber")
    two = await mail(maker, user_auth, "Updated receipt. " + body, answer("Uber", "181.86"), subject="Your Friday trip with Uber")
    return one, two


async def paid(maker, user_auth, amount="308.00", at=BANK_AT):  # noqa: F811
    await sms(maker, user_auth, PLAIN_DEBIT.replace("250.00", amount).replace("swiggy@icici", "shop@icici"), received=at)
    await drain(maker)


async def tasks(maker):  # noqa: F811
    async with maker() as s:
        return list((await s.execute(select(AITask).order_by(AITask.created_at, AITask.id))).scalars())


def joined(t):
    return (t.parsed_result or {}).get("joined")


async def post(client, user_auth, path, body=None):
    return await client.post(path, json=body or {}, headers=H(user_auth))


# ------------------------------------------------------------------ the false number


async def test_an_order_number_is_no_card_and_the_mail_waits_for_its_payment(client, user_auth, maker, acct):  # noqa: F811
    task = await task_of(maker, await mail(maker, user_auth, EAT, answer("EatClub", "308.00", "8123")))
    parsed = task.parsed_result
    assert parsed["last_four"] is None and parsed["order_state"] == "waiting" and parsed["confidence"] == 0.71
    assert parsed["purchase_refs"] == {"order": [ORDER]}
    assert await count(client, user_auth) == 0


async def test_a_printed_number_of_an_unknown_card_still_needs_an_account(client, user_auth, maker, acct):  # noqa: F811
    await paid(maker, user_auth)
    body = "Thank you for using your Credit Card XX9921 for Rs 308.00 at EATCLUB"
    task = await task_of(maker, await mail(maker, user_auth, body, answer("EATCLUB", "308.00", "9921")))
    assert task.parsed_result["last_four"] == "9921" and task.parsed_result["unlinked_reason"] == "no_account_match"
    assert "order_receipt_id" not in task.parsed_result and not joined(task)
    async with maker() as s:  # nor does Check Review again take the number away later
        await recheck_review(s, uid(user_auth))
    assert (await task_of(maker, task.id)).parsed_result["unlinked_reason"] == "no_account_match"


async def test_a_number_that_is_an_accounts_own_is_never_touched(client, user_auth, maker, acct):  # noqa: F811
    # printed in a way no rule knows: the account has it, so it stands
    task = await task_of(maker, await mail(maker, user_auth, "1234: Rs 99.00 spent at SHOP", answer("SHOP", "99.00", "1234")))
    assert task.linked_transaction_id is not None and task.parsed_result["last_four"] == "1234"


async def test_a_doubted_promotion_with_a_false_number_is_not_dismissed_more_easily(client, user_auth, maker, acct):  # noqa: F811
    body = "Rs 308 paid for order 55678123"
    task = await task_of(maker, await mail(maker, user_auth, body, answer("EatClub", "308.00", "8123", is_transaction=False)))
    assert task.parsed_result.get("dismissed") is None and task.parsed_result["unlinked_reason"] == "no_account_match"


# ------------------------------------------------------------------ one card, one transaction


async def test_three_documents_are_one_card_and_create_books_once(client, user_auth, maker, acct):  # noqa: F811
    await eatclub(maker, user_auth)
    (item,) = await pending(client, user_auth)
    assert item["receipt_task_id"] == item["task_id"]  # the invoice leads: it has the items
    assert item["group"]["sure"] is True and sorted(m["source"] for m in item["group"]["members"]) == ["email", "order_mail"]
    assert await count(client, user_auth) == 1
    first, second = await asyncio.gather(
        *(post(client, user_auth, f"/review/tasks/{i}/create", {"account_id": acct["id"]}) for i in (item["task_id"], item["group"]["members"][0]["task_id"]))
    )
    assert sorted((first.status_code, second.status_code)) == [201, 409]
    (tx,) = await txs(maker)
    assert tx.total_amount == D("308.00")
    assert await pending(client, user_auth) == [] and await count(client, user_auth) == 0


@pytest.mark.parametrize("who", ["invoice", "mail"])
async def test_a_group_booked_by_hand_then_paid_is_one_transaction(client, user_auth, maker, acct, who):  # noqa: F811
    await eatclub(maker, user_auth)
    (item,) = await pending(client, user_auth)
    task_id = item["task_id"] if who == "invoice" else next(m["task_id"] for m in item["group"]["members"] if m["source"] == "email")
    assert (await post(client, user_auth, f"/review/tasks/{task_id}/create", {"account_id": acct["id"]})).status_code == 201
    (own,) = await txs(maker)
    assert len(await evidence(maker, own.id)) >= 2
    await paid(maker, user_auth)
    (match,) = await pending(client, user_auth)
    if who == "mail":  # two messages about one payment: the duplicate card of Phase 18
        assert match["kind"] == "possible_duplicate"
        path = f"/review/duplicates/{match['transaction']['id']}/same"
        assert (await post(client, user_auth, path)).status_code == 200
    else:
        assert match["kind"] == "potential_match"
        assert (await post(client, user_auth, f"/review/tasks/{task_id}/merge")).status_code == 200
    (one,) = await txs(maker)
    assert await pending(client, user_auth) == []
    # booked from the mail, the invoice is merged into it (its items, its undo) and only the order mail is further evidence
    linked = [t for t in await tasks(maker) if joined(t) or ((t.parsed_result or {}).get("merge") or {}).get("merged")]
    assert len(linked) == (2 if who == "mail" else 3) and {t.matched_transaction_id for t in linked} == {one.id}
    if who == "mail":
        async with maker() as s:
            rows = (await s.execute(select(TransactionEvidence).where(TransactionEvidence.transaction_id == one.id))).scalars()
            ev = next(e.id for e in rows if (e.merge or {}).get("snapshot"))
        assert (await post(client, user_auth, f"/review/duplicates/{ev}/undo")).status_code == 200
        back = next(t for t in await txs(maker) if t.ai_source == ("sms" if one.ai_source == "email" else "email"))
        mail_tx = next(t for t in await txs(maker) if t.ai_source == "email")
        assert back is not None and {t.matched_transaction_id for t in await tasks(maker) if joined(t)} == {mail_tx.id}
    if who == "invoice":  # undo: the owner's own transaction is back, and what followed it is with it
        assert one.ai_source == "sms"
        assert (await post(client, user_auth, f"/review/tasks/{task_id}/unmerge")).status_code == 200
        both = await txs(maker)
        back = next(t for t in both if t.ai_source == "receipt")
        assert len(both) == 2 and {t.matched_transaction_id for t in await tasks(maker) if joined(t)} == {back.id}


async def evidence(maker, tx_id):  # noqa: F811
    async with maker() as s:
        return sorted((await s.execute(select(TransactionEvidence.kind).where(TransactionEvidence.transaction_id == tx_id))).scalars())


async def test_the_payment_after_them_merges_the_group_once_and_undo_restores_all(client, user_auth, maker, acct):  # noqa: F811
    await eatclub(maker, user_auth)
    await paid(maker, user_auth)
    (item,) = await pending(client, user_auth)  # the invoice prints no time: by its own rules a possible match, not a tie
    assert item["kind"] == "potential_match" and item["parsed"]["merge"]["tie"] is False and len(item["group"]["members"]) == 2
    (before,) = await txs(maker)
    old = await components(maker, before.id)
    assert (await post(client, user_auth, f"/review/tasks/{item['task_id']}/merge")).status_code == 200
    (tx,) = await txs(maker)
    assert [c[1] for c in await components(maker, tx.id)] == ["Lemonade", "Paneer Bowl"]
    assert await pending(client, user_auth) == [] and await evidence(maker, tx.id) == ["receipt", "receipt", "receipt", "sms"]
    assert (await post(client, user_auth, f"/review/tasks/{item['task_id']}/unmerge")).status_code == 200
    (tx,) = await txs(maker)
    assert await components(maker, tx.id) == old and await evidence(maker, tx.id) == ["sms"]
    (back,) = await pending(client, user_auth)
    assert back["kind"] == "unlinked" and len(back["group"]["members"]) == 2
    await paid(maker, user_auth, at="2025-12-05T11:30:00+00:00")  # a later payment takes none of them on the quiet
    assert not any(joined(t) for t in await tasks(maker))


async def test_the_payment_first_then_each_document_joins(client, user_auth, maker, acct):  # noqa: F811
    await paid(maker, user_auth)
    order, carrier = await eatclub(maker, user_auth)
    (tx,) = await txs(maker)
    assert (await task_of(maker, order)).parsed_result["order_state"] == "merged"  # timed, same day, one payment: the old rule
    assert joined(await task_of(maker, carrier)) and await pending(client, user_auth) == []
    assert await evidence(maker, tx.id) == ["receipt", "receipt", "receipt", "sms"]
    (auto,) = (await client.get("/review/auto-merged?days=30", headers=H(user_auth))).json()
    assert auto["joined"] == 2
    assert (await post(client, user_auth, f"/review/tasks/{auto['task_id']}/unmerge")).status_code == 200
    (card,) = await pending(client, user_auth)
    assert len(card["group"]["members"]) == 2 and await evidence(maker, tx.id) == ["sms"]


async def test_the_payment_between_them(client, user_auth, maker, acct):  # noqa: F811
    await mail(maker, user_auth, EAT, answer("EatClub", "308.00", "8123"))
    await paid(maker, user_auth)
    await mail(maker, user_auth, EAT_INVOICE_MAIL, answer("EatClub", "308.00"), pdf=EAT_PDF, struct=invoice_read())
    (tx,) = await txs(maker)
    assert await pending(client, user_auth) == [] and await evidence(maker, tx.id) == ["receipt", "receipt", "receipt", "sms"]


@pytest.mark.parametrize("when", ["before", "between", "after"])
async def test_two_mails_of_one_ride(client, user_auth, maker, acct, when):  # noqa: F811
    if when == "before":
        await paid(maker, user_auth, "181.86")
    one = await mail(maker, user_auth, RIDE, answer("Uber", "181.86", "4561"), subject="Your trip with Uber")
    if when == "between":
        await paid(maker, user_auth, "181.86")
    two = await mail(maker, user_auth, "Updated receipt. " + RIDE, answer("Uber", "181.86"), subject="Your Friday trip with Uber")
    if when == "after":
        (card,) = await pending(client, user_auth)
        assert card["group"]["sure"] is True and await count(client, user_auth) == 0
        await paid(maker, user_auth, "181.86")
    (tx,) = await txs(maker)
    assert tx.status == "confirmed" and await evidence(maker, tx.id) == ["receipt", "receipt", "sms"]
    assert await pending(client, user_auth) == []
    children = [await task_of(maker, uuid.UUID((await task_of(maker, m)).parsed_result["order_receipt_id"])) for m in (one, two)]
    assert sorted(bool(joined(c)) for c in children) == [False, True]
    states = {i["id"]: i for i in (await client.get("/ai/tasks?limit=50", headers=H(user_auth))).json()}
    assert {states[str(m)]["outcome"] for m in (one, two)} == {"receipts"}


async def test_booking_the_mail_takes_the_invoice_items_and_can_be_undone(client, user_auth, maker, acct):  # noqa: F811
    await eatclub(maker, user_auth)
    (item,) = await pending(client, user_auth)
    mail_id = next(m["task_id"] for m in item["group"]["members"] if m["source"] == "email")
    assert (await post(client, user_auth, f"/review/tasks/{mail_id}/create", {"account_id": acct["id"]})).status_code == 201
    (tx,) = await txs(maker)
    assert [c[1] for c in await components(maker, tx.id)] == ["Lemonade", "Paneer Bowl"] and await pending(client, user_auth) == []
    assert (await post(client, user_auth, f"/review/tasks/{item['task_id']}/unmerge")).status_code == 200
    assert len(await txs(maker)) == 1 and len(await pending(client, user_auth)) == 1


# ------------------------------------------------------------------ real second purchases


async def test_two_orders_with_their_own_numbers_stay_two(client, user_auth, maker, acct):  # noqa: F811
    await mail(maker, user_auth, EAT, answer("EatClub", "308.00"))
    await mail(maker, user_auth, "Second. " + EAT.replace(ORDER, "20251205990001"), answer("EatClub", "308.00"))
    items = await pending(client, user_auth)
    assert len(items) == 2 and all(i["group"] is None for i in items)
    await paid(maker, user_auth)  # two orders fit one payment: never guessed
    assert not any((t.parsed_result.get("merge") or {}).get("merged") or joined(t) for t in await tasks(maker) if t.type == "receipt")


NO_REF = "Thanks for riding.\nTotal Rs 181.86\nPaid by UPI"


async def test_mails_no_number_ties_are_asked_about_and_never_joined_by_themselves(client, user_auth, maker, acct):  # noqa: F811
    await rides(maker, user_auth, NO_REF)
    (card,) = await pending(client, user_auth)
    assert card["group"]["sure"] is False
    other = card["group"]["members"][0]["task_id"]
    await paid(maker, user_auth, "181.86")  # a tie, as before
    assert not any((t.parsed_result.get("merge") or {}).get("merged") or joined(t) for t in await tasks(maker))
    # an action on one is that one's alone while nobody has answered
    ids = [card["task_id"], other]
    assert (await post(client, user_auth, f"/review/tasks/{card['task_id']}/same-purchase", {"task_ids": [ids[0], str(uuid.uuid4())]})).status_code == 409
    assert (await post(client, user_auth, f"/review/tasks/{card['task_id']}/same-purchase", {"task_ids": ids})).status_code == 204
    (card,) = await pending(client, user_auth)
    assert card["group"]["sure"] is True and card["parsed"]["merge"]["tie"] is False
    assert (await post(client, user_auth, "/review/merge-many", {"task_ids": ids})).json()["merged"] == 1
    (tx,) = await txs(maker)
    assert await pending(client, user_auth) == [] and await evidence(maker, tx.id) == ["receipt", "receipt", "sms"]


async def test_create_on_an_unanswered_pair_leaves_the_other_waiting(client, user_auth, maker, acct):  # noqa: F811
    await rides(maker, user_auth, NO_REF)
    (card,) = await pending(client, user_auth)
    assert (await post(client, user_auth, f"/review/tasks/{card['task_id']}/create", {"account_id": acct["id"]})).status_code == 201
    (left,) = await pending(client, user_auth)
    assert left["task_id"] == card["group"]["members"][0]["task_id"] and left["group"] is None


@pytest.mark.parametrize("answer_", ["same", "different"])
async def test_booking_both_of_an_unanswered_pair_asks_before_it_counts_twice(client, user_auth, maker, acct, answer_):  # noqa: F811
    """Book a sender's group: only the card shown is booked. Its twin, booked later, is flagged."""
    await rides(maker, user_auth, NO_REF)
    ids = [str(t.id) for t in await tasks(maker) if t.type == "receipt"]
    for i, flagged in zip(ids, (0, 1)):
        result = (await post(client, user_auth, "/review/assign-many", {"account_id": acct["id"], "task_ids": [i]})).json()
        assert (result["booked"], result["flagged"], result["failed"]) == (1, flagged, [])
    (card,) = await pending(client, user_auth)
    assert card["kind"] == "possible_duplicate"
    assert (await post(client, user_auth, f"/review/duplicates/{card['transaction']['id']}/{answer_}")).status_code == 200
    assert len(await txs(maker)) == (1 if answer_ == "same" else 2) and await pending(client, user_auth) == []
    assert {t.status for t in await txs(maker)} == {"confirmed"}


async def test_a_separated_mail_is_booked_without_a_question(client, user_auth, maker, acct):  # noqa: F811
    await rides(maker, user_auth, NO_REF)
    (card,) = await pending(client, user_auth)
    assert (await post(client, user_auth, f"/review/tasks/{card['task_id']}/separate")).status_code == 204
    for t in [t for t in await tasks(maker) if t.type == "receipt"]:
        assert (await post(client, user_auth, f"/review/tasks/{t.id}/create", {"account_id": acct["id"]})).status_code == 201
    assert [t.status for t in await txs(maker)] == ["confirmed"] * 2


async def test_check_review_again_never_joins_what_the_owner_separated(client, user_auth, maker, acct):  # noqa: F811
    await rides(maker, user_auth)  # one trip number on both: a sure pair, and the owner says they are two
    (card,) = await pending(client, user_auth)
    out, left = card["task_id"], card["group"]["members"][0]["task_id"]
    assert (await post(client, user_auth, f"/review/tasks/{out}/separate")).status_code == 204
    assert (await post(client, user_auth, f"/review/tasks/{out}/create", {"account_id": acct["id"]})).status_code == 201
    assert (await post(client, user_auth, "/review/recheck")).status_code == 200
    (still,) = await pending(client, user_auth)
    assert still["task_id"] == left and not any(joined(t) for t in await tasks(maker))


@pytest.mark.parametrize("how", ["create", "merge"])
async def test_deleting_the_transaction_brings_every_document_back(client, user_auth, maker, acct, how):  # noqa: F811
    await eatclub(maker, user_auth)
    if how == "merge":
        await paid(maker, user_auth)
    (item,) = await pending(client, user_auth)
    body = {"account_id": acct["id"]} if how == "create" else None
    assert (await post(client, user_auth, f"/review/tasks/{item['task_id']}/{how}", body)).status_code in (200, 201)
    (tx,) = await txs(maker)
    assert sum(bool(joined(t)) for t in await tasks(maker)) == 2
    assert (await client.delete(f"/transactions/{tx.id}", headers=H(user_auth))).status_code == 204
    assert not any(joined(t) or t.matched_transaction_id for t in await tasks(maker))
    (back,) = await pending(client, user_auth)
    assert len(back["group"]["members"]) == 2
    if how == "create":  # nothing was merged or undone: the payment, when it comes, finds the purchase as before
        await paid(maker, user_auth)
        (match,) = await pending(client, user_auth)
        assert match["kind"] == "potential_match" and len(match["group"]["members"]) == 2
    else:  # booked again by hand: one transaction
        assert (await post(client, user_auth, f"/review/tasks/{back['task_id']}/create", {"account_id": acct["id"]})).status_code == 201
        assert len(await txs(maker)) == 1 and await pending(client, user_auth) == []


async def test_a_like_mail_after_the_payment_asks_and_its_own_payment_still_takes_it(client, user_auth, maker, acct):  # noqa: F811
    await paid(maker, user_auth, "181.86")
    await rides(maker, user_auth, NO_REF)
    (ask,) = await pending(client, user_auth)
    assert ask["kind"] == "potential_match" and ask["parsed"]["merge"]["why_code"] == "same_purchase"
    assert (await post(client, user_auth, "/review/merge-many", {"task_ids": [ask["task_id"]]})).json()["skipped"] == 1
    await paid(maker, user_auth, "181.86", at="2025-12-05T10:02:00+00:00")  # the second ride was real
    both = await txs(maker)
    assert len(both) == 2
    child = await task_of(maker, uuid.UUID(ask["task_id"]))
    assert child.matched_transaction_id == both[1].id


async def test_the_owner_says_the_late_mail_is_the_same_purchase(client, user_auth, maker, acct):  # noqa: F811
    await paid(maker, user_auth, "181.86")
    await rides(maker, user_auth, NO_REF)
    (ask,) = await pending(client, user_auth)
    assert (await post(client, user_auth, f"/review/tasks/{ask['task_id']}/merge")).status_code == 200
    (tx,) = await txs(maker)
    assert await pending(client, user_auth) == [] and await evidence(maker, tx.id) == ["receipt", "receipt", "sms"]


async def bill(client, maker, user_auth, text_, read):  # noqa: F811
    """A bill uploaded by hand."""
    task_id = (await client.post("/ai/receipt", files={"file": ("bill.pdf", text_pdf(text_), "application/pdf")}, headers=H(user_auth))).json()["id"]
    await drain(maker, MockProvider({STRUCT_KEY: read, CAT_KEY: {"categories": ["expenses/food/dining-out"] * 2}}))
    return await task_of(maker, uuid.UUID(task_id))


@pytest.mark.parametrize("day, silent", [(DAY, True), ("2025-12-06", False)])
async def test_a_bill_of_the_next_day_is_never_joined_by_its_shop_alone(client, user_auth, maker, acct, day, silent):  # noqa: F811
    await paid(maker, user_auth)
    await mail(maker, user_auth, "EatClub order placed. Rs 308.00", answer("EatClub", "308.00"))
    printed = "/".join(reversed(day.split("-")))
    task = await bill(client, maker, user_auth, f"EatClub\nDate {printed}\nPaneer Bowl 188.00\nLemonade 120.00\nTotal 308.00", invoice_read(date=day))
    assert bool(joined(task)) is silent
    assert len(await txs(maker)) == 1
    asked = await pending(client, user_auth)
    assert [i["parsed"]["merge"]["why_code"] for i in asked] == ([] if silent else ["same_purchase"])


async def test_a_bill_on_another_card_is_flagged_beside_the_mail_already_booked(client, user_auth, maker, acct):  # noqa: F811
    await make_account(client, H(user_auth), name="Card", type="credit_card", last_four_digits="9921")
    await paid(maker, user_auth)
    await mail(maker, user_auth, "EatClub order placed. Rs 308.00", answer("EatClub", "308.00"))
    text_ = "EatClub\nDate 05/12/2025\nPaneer Bowl 188.00\nLemonade 120.00\nTotal 308.00\nPaid by card XXXX9921"
    task = await bill(client, maker, user_auth, text_, invoice_read(payment_method="card", card_last_four="9921"))
    assert not joined(task) and len(await txs(maker)) == 2
    (asked,) = await pending(client, user_auth)
    assert asked["kind"] == "possible_duplicate"


async def test_a_free_payment_is_not_passed_over_for_a_like_one(client, user_auth, maker, acct):  # noqa: F811
    """Two real orders, no numbers: the second mail belongs to the second payment, not to the first one's purchase."""
    await paid(maker, user_auth)
    await mail(maker, user_auth, "EatClub order placed. Rs 308.00", answer("EatClub", "308.00"))
    await paid(maker, user_auth, at="2025-12-05T12:58:00+00:00")
    await mail(maker, user_auth, "Invoice for your meal. Rs 308.00", answer("EatClub", "308.00"), at="2025-12-05T13:00:00+00:00")
    assert not any(joined(t) for t in await tasks(maker))
    homes = {t.matched_transaction_id for t in await tasks(maker) if t.type == "receipt"}
    assert len(homes) == 2 and len(await txs(maker)) == 2


async def test_a_member_that_names_another_card_stops_the_automatic_merge(client, user_auth, maker, acct):  # noqa: F811
    await mail(maker, user_auth, RIDE, answer("Uber", "181.86"), subject="Your trip")
    await mail(maker, user_auth, "Receipt. Paid with card **9921\n" + RIDE, answer("Uber", "181.86", "9921"), subject="Your trip")
    await paid(maker, user_auth, "181.86")
    (item,) = await pending(client, user_auth)
    assert item["kind"] == "potential_match" and not any(joined(t) for t in await tasks(maker))


# ------------------------------------------------------------------ the card's other actions


async def test_dismiss_takes_the_group_and_separate_takes_one_out(client, user_auth, maker, acct):  # noqa: F811
    await eatclub(maker, user_auth)
    (card,) = await pending(client, user_auth)
    out = next(m["task_id"] for m in card["group"]["members"] if m["source"] == "order_mail")
    assert (await post(client, user_auth, f"/review/tasks/{out}/separate")).status_code == 204
    items = await pending(client, user_auth)
    assert len(items) == 2 and {i["task_id"] for i in items if i["group"] is None} == {out}
    assert (await post(client, user_auth, f"/review/tasks/{out}/separate")).status_code == 409
    assert (await post(client, user_auth, f"/review/tasks/{card['task_id']}/dismiss")).status_code == 200
    (left,) = await pending(client, user_auth)
    assert left["task_id"] == out


async def test_a_bulk_dismiss_of_the_group_can_be_undone_whole(client, user_auth, maker, acct):  # noqa: F811
    # two mails naming a printed unknown card: mails only, so a dismissal has its way back
    body = "Paid with card **9921\nOrder No. 5512345678\nRs 308.00"
    ids = [str(await mail(maker, user_auth, lead + body, answer("EatClub", "308.00", "9921"))) for lead in ("", "Again: ")]
    (card,) = await pending(client, user_auth)
    assert card["group"]["sure"] is True and await count(client, user_auth) == 1
    done = (await post(client, user_auth, "/review/dismiss-many", {"items": [{"kind": "unlinked", "id": i} for i in ids]})).json()
    assert len(done["dismissed"]) == 2 and done["skipped"] == [] and await pending(client, user_auth) == []
    await post(client, user_auth, "/review/undismiss-many", {"items": [{"kind": "unlinked", "id": ids[0]}]})
    (card,) = await pending(client, user_auth)
    assert len(card["group"]["members"]) == 1


async def test_assigning_both_mails_of_one_purchase_books_it_once(client, user_auth, maker, acct):  # noqa: F811
    await rides(maker, user_auth)
    ids = [str(t.id) for t in await tasks(maker) if t.type == "receipt"]
    result = (await post(client, user_auth, "/review/assign-many", {"account_id": acct["id"], "task_ids": ids})).json()
    assert result["booked"] == 1 and result["failed"] == [] and len(await txs(maker)) == 1


async def test_adding_the_account_books_two_mails_of_one_order_once(client, user_auth, maker, acct):  # noqa: F811
    body = "Paid with card **9921\nOrder No. 5512345678\nRs 308.00"
    for lead in ("", "Again: "):
        await mail(maker, user_auth, lead + body, answer("EatClub", "308.00", "9921"))
    await make_account(client, H(user_auth), name="Card", type="credit_card", last_four_digits="9921")
    assert len(await txs(maker)) == 1


async def test_another_users_documents_are_never_seen(client, user_auth, maker, acct):  # noqa: F811
    await mail(maker, user_auth, EAT, answer("EatClub", "308.00"))
    headers = await register_other(client)
    other_auth = {"headers": headers, "user": (await client.get("/auth/me", headers=headers)).json()}
    await mail(maker, other_auth, EAT, answer("EatClub", "308.00"))
    (mine,) = await pending(client, user_auth)
    assert mine["group"] is None
    for path, body in (("separate", None), ("same-purchase", {"task_ids": [mine["task_id"], str(uuid.uuid4())]})):
        assert (await post(client, other_auth, f"/review/tasks/{mine['task_id']}/{path}", body)).status_code == 404


# ------------------------------------------------------------------ items that already wait


async def strip(maker, task_id, *keys, **values):  # noqa: F811
    """An item as it was stored before this phase, its mail sealed."""
    async with maker() as s:
        t = (await s.execute(select(AITask).where(AITask.id == task_id))).scalar_one()
        t.parsed_result = {**{k: v for k, v in t.parsed_result.items() if k not in keys}, **values}
        t.raw_input = None
        await s.commit()


OLD = ("purchase_refs", "order_receipt_id", "order_state", "receipt_task_ids", "number_printed")


async def old_mail(maker, user_auth, merchant, amount, last_four):  # noqa: F811
    async with maker() as s:
        t = AITask(
            user_id=uid(user_auth), type="email", status="completed", model="text", confidence=0.95, created_at=datetime.fromisoformat(MAIL_AT),
            parsed_result={"amount": amount, "type": "debit", "last_four": last_four, "merchant": merchant, "date": DAY, "currency": "INR",
                           "source": "llm", "read_by": "model", "is_transaction": True, "confidence": 0.95, "unlinked_reason": "no_account_match"},
        )
        s.add(t)
        await s.commit()
        return t.id


async def test_old_mails_with_a_false_number_are_offered_beside_their_payment_only(client, user_auth, maker, acct):  # noqa: F811
    old = await old_mail(maker, user_auth, "Uber", "181.86", "4561")
    stranger = await old_mail(maker, user_auth, "Book House", "181.86", "7777")
    assert (await post(client, user_auth, "/review/recheck")).json()["matched"] == 0  # no payment: both wait for an account as before
    for i in (old, stranger):
        assert (await task_of(maker, i)).parsed_result["unlinked_reason"] == "no_account_match"
    await sms(maker, user_auth, "Rs.181.86 debited from a/c **1234 on 05-12-25 to UBER INDIA (UPI Ref No 1)", received=BANK_AT)
    await drain(maker)
    assert (await post(client, user_auth, "/review/recheck")).json()["matched"] == 1
    items = {i["kind"]: i for i in await pending(client, user_auth)}
    assert items["potential_match"]["transaction"]["total_amount"] == "181.86"  # possible, never merged: nobody can check the number
    assert items["unlinked"]["task_id"] == str(stranger)


async def test_two_old_mails_are_one_card(client, user_auth, maker, acct):  # noqa: F811
    for _ in range(2):
        await old_mail(maker, user_auth, "Uber", "181.86", "4561")
    (card,) = await pending(client, user_auth)
    assert card["group"]["sure"] is False and await count(client, user_auth) == 1


async def test_an_old_invoice_held_as_a_copy_of_its_mail_is_put_right(client, user_auth, maker, acct):  # noqa: F811
    await eatclub(maker, user_auth)
    (invoice,) = [t for t in await tasks(maker) if t.type == "receipt" and not t.parsed_result.get("order_mail")]
    (child,) = [t for t in await tasks(maker) if t.type == "receipt" and t.parsed_result.get("order_mail")]
    await strip(maker, invoice.id, "purchase_refs", unlinked_reason="possible_duplicate", possible_duplicate_reason="x", possible_duplicate_task=str(child.id))
    await post(client, user_auth, "/review/recheck")
    parsed = (await task_of(maker, invoice.id)).parsed_result
    assert parsed["unlinked_reason"] == "no_account" and "possible_duplicate_task" not in parsed and parsed["purchase_refs"]["order"] == [ORDER]


# ------------------------------------------------------------------ bounds


async def test_the_list_takes_no_more_queries_for_more_groups(client, user_auth, maker, acct, test_engine):  # noqa: F811
    async def queries(path):
        seen = []

        def bump(*args):
            seen.append(1)

        event.listen(test_engine.sync_engine, "before_cursor_execute", bump)
        try:
            assert (await client.get(path, headers=H(user_auth))).status_code == 200
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", bump)
        return len(seen)

    await rides(maker, user_auth)
    before = [await queries(p) for p in ("/review/pending", "/review/count")]
    for n in range(4):
        body = RIDE.replace("7781234561", f"99{n}1234561")
        await rides(maker, user_auth, f"Ride {n}. " + body)
    assert [await queries(p) for p in ("/review/pending", "/review/count")] == before


def test_grouping_many_waiting_items_is_quick():
    started = datetime.now()
    group([node(day=1 + n % 28, order=f"ORD{n:06d}") for n in range(1500)])
    assert datetime.now() - started < timedelta(seconds=8)
