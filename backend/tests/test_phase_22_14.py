"""Phase 22.14 - the Review card that holds an FD's funding debit (or closure credit) is named in the deposit.

``funding_review_key`` is "<kind>:<id>" of the item Review lists for the funding debit: a plain pending transaction, a
possible transfer, or a possible duplicate. ``closure_review_key`` is the deposit's own closure card. Null once
answered. Owner-scoped."""

from sqlalchemy import update

from app.models import FixedDeposit, Transaction, TransactionEvidence, TransferSuggestion
from tests.test_phase_19_1 import H, all_txs
from tests.test_phase_19_2 import REAL_OCR, advice, bank, data_dir, fds, maker, pending  # noqa: F401
from tests.test_phase_16_2 import other_user
from tests.test_phase_22_7 import FD_ROW, statement

OTHER_ROW = "2026-10-05,SWIGGY,250.00,"


async def funded(client, maker, user_auth, bank, data_dir):
    """A deposit whose funding debit (a statement row) waits in Review, and one other pending row."""
    await advice(maker, user_auth, data_dir, REAL_OCR)
    await statement(client, user_auth, bank, [FD_ROW, OTHER_ROW])
    (fd,) = await fds(maker)
    other = next(t for t in await all_txs(maker) if t.id != fd.funding_tx_id)
    return fd, other


async def deposit(client, user_auth, fd):
    resp = await client.get(f"/deposits/{fd.id}", headers=H(user_auth))
    assert resp.status_code == 200, resp.text
    return resp.json()


async def listed_keys(client, user_auth):
    return {f"{i['kind']}:{i['id']}": i for i in await pending(client, user_auth)}


async def test_plain_pending_debit_resolves_to_a_transaction_item(client, maker, user_auth, bank, data_dir):
    fd, _ = await funded(client, maker, user_auth, bank, data_dir)
    out = await deposit(client, user_auth, fd)
    assert out["funding_pending"] is True
    assert out["funding_review_key"] == f"transaction:{fd.funding_tx_id}"
    assert out["funding_review_key"] in await listed_keys(client, user_auth)
    accounts = (await client.get("/accounts", headers=H(user_auth))).json()
    shown = next(a for a in accounts if a["id"] == str(fd.account_id))
    assert shown["deposit"]["funding_review_key"] == out["funding_review_key"]


async def test_debit_waiting_as_a_possible_transfer_resolves_to_that_item(client, maker, user_auth, bank, data_dir):
    fd, other = await funded(client, maker, user_auth, bank, data_dir)
    async with maker() as s:
        await s.execute(update(Transaction).where(Transaction.id == fd.funding_tx_id).values(pair_snapshot={"one_sided": True}))
        s.add(TransferSuggestion(user_id=fd.user_id, tx_id=fd.funding_tx_id, other_id=None, rule="card_pick", reason="r"))
        await s.commit()
    out = await deposit(client, user_auth, fd)
    assert out["funding_review_key"] == f"possible_transfer:{fd.funding_tx_id}"
    assert out["funding_review_key"] in await listed_keys(client, user_auth)


async def test_debit_waiting_as_a_possible_duplicate_resolves_to_that_item(client, maker, user_auth, bank, data_dir):
    fd, other = await funded(client, maker, user_auth, bank, data_dir)
    async with maker() as s:
        await s.execute(
            update(TransactionEvidence)
            .where(TransactionEvidence.transaction_id == fd.funding_tx_id, TransactionEvidence.link == "primary")
            .values(possible_of=other.id, possible_reason="Same amount")
        )
        await s.commit()
    out = await deposit(client, user_auth, fd)
    assert out["funding_review_key"] == f"possible_duplicate:{fd.funding_tx_id}"
    assert out["funding_review_key"] in await listed_keys(client, user_auth)


async def test_key_is_null_once_the_debit_is_approved(client, maker, user_auth, bank, data_dir):
    fd, _ = await funded(client, maker, user_auth, bank, data_dir)
    async with maker() as s:
        await s.execute(update(Transaction).where(Transaction.id == fd.funding_tx_id).values(status="confirmed"))
        await s.commit()
    out = await deposit(client, user_auth, fd)
    assert out["funding_pending"] is False and out["funding_review_key"] is None
    assert out["closure_review_key"] is None


async def test_closure_key_points_at_the_pending_credit(client, maker, user_auth, bank, data_dir):
    fd, other = await funded(client, maker, user_auth, bank, data_dir)
    assert (await deposit(client, user_auth, fd))["closure_review_key"] is None
    async with maker() as s:
        await s.execute(update(FixedDeposit).where(FixedDeposit.id == fd.id).values(closure_tx_id=other.id))
        await s.commit()
    out = await deposit(client, user_auth, fd)
    # The closure question is the deposit's own card, not the credit's plain one.
    assert out["closure_pending"] is True and out["closure_review_key"] == f"fixed_deposit:{fd.id}"
    assert out["closure_review_key"] in await listed_keys(client, user_auth)
    async with maker() as s:  # a confirmed credit still waits on that card
        await s.execute(update(Transaction).where(Transaction.id == other.id).values(status="confirmed"))
        await s.commit()
    out = await deposit(client, user_auth, fd)
    assert out["closure_review_key"] == f"fixed_deposit:{fd.id}" and out["closure_review_key"] in await listed_keys(client, user_auth)
    async with maker() as s:  # answered: no card any more
        await s.execute(update(FixedDeposit).where(FixedDeposit.id == fd.id).values(closure_tx_id=None))
        await s.commit()
    assert (await deposit(client, user_auth, fd))["closure_review_key"] is None


async def test_a_transaction_not_waiting_has_no_key(client, maker, user_auth, bank, data_dir):
    fd, _ = await funded(client, maker, user_auth, bank, data_dir)
    async with maker() as s:
        await s.execute(update(Transaction).where(Transaction.id == fd.funding_tx_id).values(status="discarded"))
        await s.commit()
    out = await deposit(client, user_auth, fd)
    assert out["funding_review_key"] is None


async def test_keys_are_owner_scoped(client, maker, user_auth, bank, data_dir):
    fd, _ = await funded(client, maker, user_auth, bank, data_dir)
    stranger = await other_user(client)
    assert (await client.get(f"/deposits/{fd.id}", headers=stranger)).status_code == 404
    accounts = (await client.get("/accounts", headers=stranger)).json()
    assert all(a.get("deposit") is None for a in accounts)
    assert not await pending(client, {"headers": stranger})
