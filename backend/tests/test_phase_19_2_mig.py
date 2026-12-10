import uuid
from tests import test_release_prep as rp


async def test_mig_0012_with_rows(monkeypatch):
    monkeypatch.setattr(rp, "SCRATCH_DB", "paisa_migration_scratch_r192adv")
    db = await rp._scratch_db(create=True)
    try:
        p = rp._alembic(db, "upgrade", "0011"); assert p.returncode == 0, p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        u, b, t1 = (uuid.uuid4() for _ in range(3))
        await c.execute("INSERT INTO users (id, password_hash, name, default_currency, username) VALUES ($1,'x','n','INR','u1')", u)
        await c.execute("INSERT INTO accounts (id,user_id,name,type,currency,opening_balance,last_four_digits,is_active) VALUES ($1,$2,'A','bank','INR',0,'1234',true)", b, u)
        await c.execute("INSERT INTO transactions (id,user_id,date,description,total_amount,currency,exchange_rate,type,source_account_id,status,ai_source) VALUES ($1,$2,now(),'FD',360000,'INR',1,'expense',$3,'confirmed','sms')", t1, u, b)
        await c.close()
        p = rp._alembic(db, "upgrade", "head"); assert p.returncode == 0, p.stderr
        p = rp._alembic(db, "check"); assert p.returncode == 0, p.stdout + p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        d = uuid.uuid4()
        await c.execute("INSERT INTO accounts (id,user_id,name,type,currency,opening_balance,is_active) VALUES ($1,$2,'HDFC FD','deposit','INR',0,true)", d, u)
        await c.execute("UPDATE transactions SET type='transfer', destination_account_id=$1, pair_snapshot='{\"rule\":\"deposit_funding\",\"fd_id\":\"x\",\"original\":{}}' WHERE id=$2", d, t1)
        await c.execute("INSERT INTO fixed_deposits (id,user_id,account_id,status,principal,funding_tx_id,source_account_id) VALUES (gen_random_uuid(),$1,$2,'open',360000,$3,$4)", u, d, t1, b)
        await c.close()
        p = rp._alembic(db, "downgrade", "0011"); assert p.returncode == 0, p.stderr
        c = await rp._admin_connect(rp.SCRATCH_DB)
        assert await c.fetchval("SELECT type::text FROM accounts WHERE id=$1", d) == "bank"
        assert await c.fetchval("SELECT count(*) FROM transactions") == 1
        assert await c.fetchval("SELECT to_regclass('fixed_deposits')") is None
        assert await c.fetchval("SELECT count(*) FROM pg_enum e JOIN pg_type t ON t.oid=e.enumtypid WHERE t.typname='account_type' AND e.enumlabel='deposit'") == 0
        await c.close()
        p = rp._alembic(db, "upgrade", "head"); assert p.returncode == 0, p.stderr
        p = rp._alembic(db, "check"); assert p.returncode == 0, p.stdout + p.stderr
        p = rp._alembic(db, "downgrade", "base"); assert p.returncode == 0, p.stderr
    finally:
        await rp._scratch_db(create=False)
