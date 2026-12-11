"""Phase 19.1 adversarial review tests. Each ASSERTS the safe outcome."""
import uuid
from decimal import Decimal as D

from sqlalchemy import select

from app.ai import transfers
from app.models import AITask, Transaction, TransactionEvidence
from tests.test_phase_16_2 import csv_with, upload_ok
from tests.test_phase_18_1 import drain, sms, task_of, txs, evidence  # noqa
from tests.test_phase_19_1 import (  # noqa
    _secrets_key, maker, acct, acct_b, card, card2, wallet, uid, H, ist, book, all_txs, by_type, suggestions, get_tx,
)


def mk(text, merchant, direction, own):
    return transfers.read_markers(text, merchant, direction, (own,) if own else ())


# A1: the debit names card 4321 (HDFC Card); a different card (Axis 8765) shows a payment received first.
# Rule 2 must not send the money to the card the text did not name.
async def test_a1_named_card_mismatch_never_auto_pairs(maker, user_auth, acct, card, card2):
    await book(maker, user_auth, card2, "credit", "10000.00", ist(5, 9), "PAYMENT RECEIVED", marker="received")
    _, settled = await book(maker, user_auth, acct, "debit", "10000.00", ist(5, 10), "CRED Club", marker="card", named="4321")
    assert settled is None or settled.record is None or settled.record.get("with", "").endswith("HDFC Card"), settled and settled.record
    transfer = await by_type(maker, "transfer")
    assert not [t for t in transfer if str(t.destination_account_id) == card2["id"]], "paid card 4321 but money paired into card 8765"


# A2: a merchant credit on the card with a CRED promo footer is not a payment received.
async def test_a2_card_credit_with_cred_footer_is_not_payment_received(maker, user_auth, acct, card):
    text = "Rs 10000 credited to your card XX4321 from AMAZON SELLER. Pay your bill via CRED"
    marker, _ = mk(text, None, "credit", "4321")
    await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "AMAZON SELLER", marker=marker)
    _, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    assert settled is None or settled.record is None, "merchant credit with a CRED footer auto-paired as a card payment"


async def test_a2b_card_adjustment_with_bbps_footer_is_not_payment_received(maker, user_auth, acct, card):
    text = "Your credit card XX4321 has been credited with Rs 10000 merchant credit adjustment. Pay via BBPS"
    assert mk(text, None, "credit", "4321")[0] is None


# A3: card SMS first, bank debit second (credit-first order); then the card statement shows PAYMENT RECEIVED 10,000.
async def test_a3_card_statement_after_credit_first_pair_is_not_booked_again(client, maker, user_auth, acct, card):
    h = H(user_auth)
    await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    _, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    assert settled.record is not None
    body = await upload_ok(client, h, card["id"], "s.csv", csv_with(["06/12/2025,PAYMENT RECEIVED - THANK YOU,,10000.00"]))
    resp = await client.post(f"/statements/imports/{body['id']}/apply", headers=h)
    assert resp.status_code == 200, resp.text
    got = sorted((t.type, t.total_amount) for t in await all_txs(maker))
    assert got == [("income", D("15.00")), ("transfer", D("9985.00"))], f"card payment booked twice: {got}"


DEBIT = "Rs.500.00 debited from a/c **1234 on 05-12-25 to VPA self@icici (UPI Ref No 123456789012)"
CREDIT = "Rs.500.00 credited to a/c **5678 on 05-12-25 by VPA self@hdfc (UPI Ref No 123456789012)"


# A4: pair, undo, then a later copy of the debit (forwarded / old mail upload) arrives.
async def test_a4_copy_after_undo_is_a_duplicate_not_a_new_pair(client, maker, user_auth, acct, acct_b):
    await sms(maker, user_auth, DEBIT, received="2025-12-05T10:00:00+00:00")
    await sms(maker, user_auth, CREDIT, received="2025-12-05T10:01:00+00:00")
    await drain(maker)
    (tx,) = await all_txs(maker)
    assert (await client.post(f"/review/transfers/{tx.id}/undo", headers=H(user_auth))).status_code == 200
    assert sorted(t.type for t in await all_txs(maker)) == ["expense", "income"]
    copy = await sms(maker, user_auth, CREDIT, received="2025-12-05T10:30:00+00:00", sender="ICICIB")
    await drain(maker)
    got = sorted((t.type, t.total_amount) for t in await all_txs(maker))
    t = await task_of(maker, copy)
    assert got == [("expense", D("500.00")), ("income", D("500.00"))], f"after undo the copy re-booked: {got}; {t.parsed_result}"


# A5: X waits as a possible transfer; Y is a possible duplicate of X; the user accepts X's transfer.
# Y must not lose its 'possible duplicate of' link silently (it would then look like a fresh purchase).
async def test_a5_pairing_the_target_of_a_possible_duplicate(client, maker, user_auth, acct):
    from tests.test_phase_16_2 import make_account
    from tests.test_phase_18_1 import card_sms

    # a bank account that a debit-card text names (a card purchase on a credit card is never paired by amount alone)
    await make_account(client, H(user_auth), name="Debit Card Account", last_four_digits="4321")
    await book(maker, user_auth, acct, "credit", "500.00", ist(5, 15), "Refund")
    await sms(maker, user_auth, card_sms("10:30:00"))
    await drain(maker)
    await sms(maker, user_auth, card_sms("10:35:00"), received="2025-12-05T05:06:00+00:00")
    await drain(maker)
    all_ = await all_txs(maker)
    x = next(t for t in all_ if t.type == "expense" and t.status == "confirmed")
    y = next(t for t in all_ if t.type == "expense" and t.status == "pending_review")
    sugs = await suggestions(maker)
    assert any(s.tx_id == x.id for s in sugs), [(s.tx_id, s.other_id, s.rule) for s in sugs]
    resp = await client.post(f"/review/transfers/{x.id}/pair", headers=H(user_auth))
    assert resp.status_code in (200, 409), resp.text
    async with maker() as s:
        ev = (await s.execute(select(TransactionEvidence).where(TransactionEvidence.transaction_id == y.id))).scalar_one()
    pending = (await client.get("/review/pending", headers=H(user_auth))).json()
    kinds = {i["id"]: i["kind"] for i in pending}
    assert resp.status_code == 409 or ev.possible_of is not None, f"Y lost its possible-duplicate link; Review shows it as {kinds.get(str(y.id))}"


# A6: rule 3 one-sided via SMS, undo it: Processing must not keep saying 'Paired as a transfer'.
async def test_a6_one_sided_undo_clears_processing(client, maker, user_auth, acct, card, card2):
    tid = await sms(maker, user_auth, "Rs.9985.00 debited from a/c **1234 on 05-12-25 to CRED Club card XX4321 (UPI Ref No 1)", received="2025-12-05T10:00:00+00:00")
    await drain(maker)
    (tx,) = await all_txs(maker)
    assert tx.type == "transfer"
    assert (await client.post(f"/review/transfers/{tx.id}/undo", headers=H(user_auth))).status_code == 200
    assert (await get_tx(maker, tx.id)).type == "expense"
    shown = {i["id"]: i for i in (await client.get("/ai/tasks", headers=H(user_auth))).json()}[str(tid)]
    assert not (shown["reason"] or "").startswith("Paired as a transfer"), shown["reason"]
    assert "undo_transfer" not in shown["actions"], shown["actions"]


# A7: a card credit still waiting for review plus a confirmed bank debit: never paired automatically, so discarding the
# pending credit cannot take the confirmed debit with it (architect decision: a pending leg is suggestion only).
async def test_a7_a_pending_leg_is_never_auto_paired_so_discard_keeps_the_confirmed_debit(client, maker, user_auth, acct, card):
    h = H(user_auth)
    c, _ = await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received", status="pending_review")
    _, settled = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    assert settled.record is None and settled.suggested is not None
    assert await by_type(maker, "transfer") == []
    bal = D((await client.get(f"/accounts/{acct['id']}", headers=h)).json()["balance"])
    assert bal == D("100000.00") - D("9985.00")
    # and a transfer the user paired by hand cannot be discarded away: the pairing must be undone first
    sug = (await suggestions(maker))[0]
    assert (await client.post(f"/review/transfers/{sug.tx_id}/pair", headers=h)).status_code == 200
    (t,) = await by_type(maker, "transfer")
    assert (await client.post(f"/review/transactions/{t.id}/discard", headers=h)).status_code in (409, 400)
    assert len(await all_txs(maker)) == 2


# A8: two-level undo keeps balances right at each level.
async def test_a8_two_level_undo_balances(client, maker, user_auth, acct, card):
    h = H(user_auth)

    async def bal(a):
        return D((await client.get(f"/accounts/{a['id']}", headers=h)).json()["balance"])

    d, s1 = await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card", named="4321")
    assert s1.record["rule"] == "card_named"
    await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    assert (await bal(acct), await bal(card)) == (D("90015.00"), D("10000.00"))
    assert (await client.post(f"/review/transfers/{d}/undo", headers=h)).status_code == 200
    assert (await bal(acct), await bal(card)) == (D("90015.00"), D("19985.00"))  # transfer 9985 + income 10000 (both real books now)
    assert (await client.post(f"/review/transfers/{d}/undo", headers=h)).status_code == 200
    assert (await bal(acct), await bal(card)) == (D("90015.00"), D("10000.00"))
    assert (await client.post(f"/review/transfers/{d}/undo", headers=h)).status_code == 404


# A9: the debit names a last four that is the user's other savings account, with a CRED-like word.
async def test_a9_named_four_of_a_savings_account_is_not_a_card(maker, user_auth, acct, acct_b, card):
    _, settled = await book(maker, user_auth, acct, "debit", "5000.00", ist(5, 10), "Card payment", marker="card", named="5678")
    assert settled is None or settled.record is None


# A10: two cards with the same last four at different banks.
async def test_a10_same_last_four_two_cards_asks(client, maker, user_auth, acct, card):
    from tests.test_phase_16_2 import make_account
    await make_account(client, H(user_auth), type="credit_card", name="SBI Card", last_four_digits="4321", bank_name="SBI")
    _, settled = await book(maker, user_auth, acct, "debit", "5000.00", ist(5, 10), "CRED", marker="card", named="4321")
    assert settled.record is None and settled.suggested.rule == "card_pick"


# A11: a promo footer on the bank debit SMS end to end: never a card bill.
async def test_a11_footer_on_debit_end_to_end(maker, user_auth, acct, card):
    await sms(maker, user_auth, "Rs.9985.00 debited from a/c **1234 on 05-12-25 to VPA rahul@okicici (UPI Ref No 412345678901). Pay credit card bills on CRED card XX4321", received="2025-12-05T10:00:00+00:00")
    await drain(maker)
    (tx,) = await all_txs(maker)
    assert tx.type == "expense"
    assert await suggestions(maker) == []


# A12: deleting the paired transfer must not leave the reward income behind.
async def test_a12_delete_transfer_leaves_no_orphan_reward(client, maker, user_auth, acct, card):
    await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    (t,) = await by_type(maker, "transfer")
    assert (await client.delete(f"/transactions/{t.id}", headers=H(user_auth))).status_code in (200, 204)
    assert await by_type(maker, "income") == [], "reward income orphaned after the transfer was deleted"


# The reward goes with its transfer when the pairing is undone.
async def test_reward_goes_when_the_pairing_is_undone(client, maker, user_auth, acct, card):
    await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    (t,) = await by_type(maker, "transfer")
    assert (await client.post(f"/review/transfers/{t.id}/undo", headers=H(user_auth))).status_code == 200
    assert sorted((x.type, x.total_amount) for x in await all_txs(maker)) == [("expense", D("9985.00")), ("income", D("10000.00"))]


# A promo word in the footer of a credit never counts; only the counterparty or a statement line can carry CRED/BBPS.
def test_bare_words_count_only_in_the_counterparty_or_a_statement_line():
    assert mk("Rs 500 credited to a/c XX4321. Pay via CRED", None, "credit", "4321")[0] is None
    assert mk("CRED REWARD CREDIT", None, "credit", "4321")[0] is None
    assert transfers.read_markers("BBPS PAYMENT", None, "credit", ("4321",), whole=True)[0] == "received"
    assert transfers.read_markers("NEFT HDFC0001234 CREDIT CARD PAYMENT", None, "credit", ("4321",), whole=True)[0] == "received"
    assert mk("Rs 500 credited to a/c XX4321 from CRED Club.", "CRED Club", "credit", "4321")[0] == "received"


# An electricity bill through BBPS of the same size as a card payment is never an automatic card payment.
async def test_bbps_debit_never_auto_pairs_with_a_card_payment_received(maker, user_auth, acct, card):
    await book(maker, user_auth, card, "credit", "1800.00", ist(6, 9), "PAYMENT RECEIVED", marker="received")
    _, settled = await book(maker, user_auth, acct, "debit", "1800.00", ist(5, 10), "BBPS Electricity", marker="biller")
    assert settled is None or settled.record is None
from tests import test_release_prep as rp




async def test_mig_realistic(monkeypatch):
    monkeypatch.setattr(rp, "SCRATCH_DB", "paisa_migration_scratch_r191adv")
    db = await rp._scratch_db(create=True)
    try:
        p = rp._alembic(db, "upgrade", "0010"); assert p.returncode == 0, p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        u, b, k, t1, t2, t3 = (uuid.uuid4() for _ in range(6))
        await c.execute("INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1,'x','n','INR','u1')", u)
        for a, typ in ((b, 'bank'), (k, 'credit_card')):
            await c.execute("INSERT INTO accounts (id,user_id,name,type,currency,opening_balance,last_four_digits,is_active) VALUES ($1,$2,'A',$3,'INR',0,'1234',true)", a, u, typ)
        for t, typ, src, dst in ((t1, 'expense', b, None), (t2, 'income', None, k), (t3, 'expense', b, None)):
            await c.execute("INSERT INTO transactions (id,user_id,date,description,total_amount,currency,exchange_rate,type,source_account_id,destination_account_id,status,ai_source) VALUES ($1,$2,now(),'d',5,'INR',1,$3,$4,$5,'confirmed','sms')", t, u, typ, src, dst)
        await c.execute("INSERT INTO transaction_evidence (id,user_id,transaction_id,kind,link,amount,currency,direction,occurred_at,time_precision,rrn) VALUES (gen_random_uuid(),$1,$2,'sms','primary',5,'INR','debit',now(),'minute','123456789012')", u, t1)
        await c.execute("INSERT INTO transaction_evidence (id,user_id,transaction_id,kind,link,amount,currency,direction,occurred_at,time_precision,merge) VALUES (gen_random_uuid(),$1,$2,'email','duplicate',5,'INR','debit',now(),'minute','{\"snapshot\":{}}'::jsonb)", u, t1)
        await c.execute("INSERT INTO transaction_evidence (id,user_id,transaction_id,kind,amount,currency,direction,occurred_at,time_precision) VALUES (gen_random_uuid(),$1,$2,'sms',5,'INR','credit',now(),'day')", u, t2)
        await c.close()
        p = rp._alembic(db, "upgrade", "head"); assert p.returncode == 0, p.stderr
        p = rp._alembic(db, "check"); assert p.returncode == 0, p.stdout + p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        assert await c.fetchval("SELECT count(*) FROM transaction_evidence") == 3
        assert await c.fetchval("SELECT column_default FROM information_schema.columns WHERE table_name='transaction_evidence' AND column_name='link'") == "'primary'::character varying"
        await c.execute("UPDATE transaction_evidence SET link='transfer_leg', transaction_id=$1, merge='{\"rule\":\"x\"}' WHERE transaction_id=$2", t1, t2)
        await c.execute("UPDATE transactions SET type='transfer', destination_account_id=$2, pair_snapshot='{\"original\":{}}' WHERE id=$1", t1, k)
        await c.execute("INSERT INTO transfer_suggestions (id,user_id,tx_id,other_id,rule,reason) VALUES (gen_random_uuid(),$1,$2,$3,'equal_amount','r')", u, t3, t1)
        await c.close()
        p = rp._alembic(db, "downgrade", "0010"); assert p.returncode == 0, p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        links = sorted(r["link"] for r in await c.fetch("SELECT link FROM transaction_evidence"))
        assert links == ["duplicate", "duplicate", "primary"], links
        await c.close()
        p = rp._alembic(db, "upgrade", "head"); assert p.returncode == 0, p.stderr
        p = rp._alembic(db, "downgrade", "base"); assert p.returncode == 0, p.stderr
    finally:
        await rp._scratch_db(create=False)


# B2: pair, then a duplicate copy of the absorbed (credit) leg lands in the transfer, then undo.
async def test_b2_dup_after_pair_then_undo_goes_back_with_its_leg(client, maker, user_auth, acct, acct_b):
    await sms(maker, user_auth, DEBIT, received="2025-12-05T10:00:00+00:00")
    await sms(maker, user_auth, CREDIT, received="2025-12-05T10:01:00+00:00")
    await drain(maker)
    (tx,) = await all_txs(maker)
    copy = await sms(maker, user_auth, CREDIT, received="2025-12-05T10:01:30+00:00")
    await drain(maker)
    assert (await task_of(maker, copy)).linked_transaction_id == tx.id
    assert (await client.post(f"/review/transfers/{tx.id}/undo", headers=H(user_auth))).status_code == 200
    restored = next(t for t in await all_txs(maker) if t.type == "income")
    rows = await evidence(maker)
    on_keep = [(r.link, r.direction) for r in rows if r.transaction_id == tx.id]
    assert ("duplicate", "credit") not in on_keep, f"copy of the credit stayed on the debit: {on_keep}"
    assert (await task_of(maker, copy)).linked_transaction_id == restored.id


async def test_b4b_approve_pending_survivor(client, maker, user_auth, acct, card):
    h = H(user_auth)
    await book(maker, user_auth, card, "credit", "10000.00", ist(6, 9), "PAYMENT RECEIVED", marker="received", status="pending_review")
    await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    sug = (await suggestions(maker))[0]
    assert (await client.post(f"/review/transfers/{sug.tx_id}/pair", headers=h)).status_code == 200
    (t,) = await by_type(maker, "transfer")
    r = await client.post(f"/review/transactions/{t.id}/approve", headers=h)
    assert r.status_code == 200, r.text
    reward = next(x for x in await by_type(maker, "income"))
    assert (await get_tx(maker, t.id)).status == "confirmed"
    assert reward.status == "confirmed", f"reward left as {reward.status} after its transfer was approved"
    r = await client.delete(f"/transactions/{t.id}", headers=h)
    assert r.status_code in (200, 204) and await by_type(maker, "income") == []


# B5: a normal monthly card statement: 20 purchases, one payment, one refund; one CRED debit and a few friend credits on the bank.
async def test_b5_monthly_card_statement_suggestion_count(client, maker, user_auth, acct, card):
    h = H(user_auth)
    await book(maker, user_auth, acct, "debit", "9985.00", ist(5, 10), "CRED Club", marker="card")
    for day, amt in ((3, "500.00"), (8, "1200.00"), (15, "250.00")):
        await book(maker, user_auth, acct, "credit", amt, ist(day, 20), "UPI from friend")
    rows = [f"{d:02d}/12/2025,MERCHANT {i},{a},," for i, (d, a) in enumerate(
        [(1, "349.00"), (2, "1299.00"), (3, "500.00"), (4, "89.00"), (5, "2450.00"), (6, "120.00"), (7, "640.00"), (8, "1200.00"),
         (9, "75.00"), (10, "310.00"), (11, "999.00"), (12, "55.00"), (13, "4300.00"), (14, "180.00"), (15, "250.00"), (16, "720.00"),
         (17, "60.00"), (18, "1500.00"), (19, "230.00"), (20, "410.00")])]
    rows += ["06/12/2025,PAYMENT RECEIVED - THANK YOU,,10000.00", "21/12/2025,REFUND MERCHANT 4,,89.00"]
    body = await upload_ok(client, h, card["id"], "s.csv", csv_with(rows))
    assert (await client.post(f"/statements/imports/{body['id']}/apply", headers=h)).status_code == 200
    sugs = await suggestions(maker)
    rules = sorted(s.rule for s in sugs)
    assert len(sugs) <= 1, f"{len(sugs)} transfer suggestions from one normal card statement: {rules}"


# A wallet spend or a card purchase is never the sender of an equal-amount suggestion; a shared reference still pairs.
async def test_wallet_and_card_spends_never_suggest_against_friend_credits(maker, user_auth, acct, card, wallet):
    await book(maker, user_auth, wallet, "debit", "250.00", ist(5, 10), "Cafe")
    await book(maker, user_auth, card, "debit", "250.00", ist(5, 11), "Cafe card")
    _, settled = await book(maker, user_auth, acct, "credit", "250.00", ist(5, 20), "UPI from friend")
    assert settled is None and await suggestions(maker) == []
    await book(maker, user_auth, wallet, "debit", "900.00", ist(6, 10), "Wallet to bank", rrn="777000111222")
    _, settled = await book(maker, user_auth, acct, "credit", "900.00", ist(6, 11), "Wallet withdrawal", rrn="777000111222")
    assert settled.record["rule"] == "shared_ref"
