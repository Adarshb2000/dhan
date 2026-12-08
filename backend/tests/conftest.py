"""Shared pytest fixtures for the Paisa backend.

Tests run against a dedicated PostgreSQL database (paisa_test by default,
override with TEST_DATABASE_URL). The schema is created from
``Base.metadata`` once per session and wiped at the end — Alembic is not
involved; this is a throwaway test database.
"""

import os
import uuid

# Must precede any app import: Settings requires JWT_SECRET and there may be no .env.
os.environ.setdefault("JWT_SECRET", "test-secret")

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth import ratelimit as _ratelimit
from app.config import settings as _settings
from app.currency import service as _currency_service
from app.investments import prices as _prices
from app.database import Base, get_db
from app.main import app

REAL_FETCH_LATEST_RATES = _currency_service.fetch_latest_rates


@pytest.fixture(autouse=True)
def _no_network_rates(monkeypatch):
    """No test may reach the FX API. Tests that need rates monkeypatch
    ``app.currency.service.fetch_latest_rates`` themselves (that overrides this)."""

    async def unreachable(base):
        raise _currency_service.RateFetchError("network disabled in tests")

    monkeypatch.setattr(_currency_service, "fetch_latest_rates", unreachable)

@pytest.fixture(autouse=True)
def _no_network_prices(monkeypatch):
    """No test may reach AMFI/NSE. Tests stub ``app.investments.prices._get`` themselves."""

    async def unreachable(url):
        raise _prices.PriceFetchError("network disabled in tests")

    monkeypatch.setattr(_prices, "_get", unreachable)


@pytest.fixture(autouse=True)
def _fast_mail_kdf(monkeypatch):
    """The real PBKDF2 cost (600k iterations) would add about a quarter of a second to every user
    created in a test. Tests that care about the production value say so explicitly."""
    from app.mail import crypto as _mail_crypto

    monkeypatch.setattr(_mail_crypto, "KDF_ITERATIONS", 1000)


@pytest.fixture(autouse=True)
def _signup_on_and_clean_limiter(monkeypatch):
    """Existing fixtures create users through /auth/register, which is off by default
    in production. Also start every test with an empty login rate limiter."""
    monkeypatch.setattr(_settings, "allow_signup", True)
    _ratelimit.reset()
    yield
    _ratelimit.reset()


class _TestClient(AsyncClient):
    """Adds a unique ``username`` to /auth/register bodies that omit one, so tests
    written before usernames existed keep working unchanged."""

    async def request(self, method, url, **kwargs):
        body = kwargs.get("json")
        if method == "POST" and str(url).endswith("/auth/register") and isinstance(body, dict) and "username" not in body:
            kwargs["json"] = {**body, "username": f"u{uuid.uuid4().hex[:14]}"}
        return await super().request(method, url, **kwargs)


TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://paisa:paisa@localhost:5432/paisa_test",
)

# The component_net_amounts view is created by raw SQL in the Alembic migration
# (0001_initial), which Base.metadata.create_all knows nothing about. Re-create
# it here, verbatim, or every aggregation query fails with
# 'relation "component_net_amounts" does not exist'.
VIEW_DDL = """
CREATE VIEW component_net_amounts AS
SELECT
  tc.id AS component_id,
  tc.transaction_id,
  tc.category_id,
  tc.amount - COALESCE(s.owed_sum, 0) AS net_amount,
  tc.amount AS gross_amount
FROM transaction_components tc
LEFT JOIN (
  SELECT component_id, SUM(amount) AS owed_sum
  FROM splits
  WHERE type = 'owed_to_me'
  GROUP BY component_id
) s ON s.component_id = tc.id
"""


@pytest_asyncio.fixture
async def test_engine():
    """Engine for the throwaway test DB; schema recreated per test.

    Function-scoped on purpose: pytest-asyncio 0.24 runs every async
    test on its own event loop, so the engine and its connections must
    live and die inside that same loop (NullPool prevents a pooled
    connection from crossing loop boundaries).
    """
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    async with engine.begin() as conn:
        # Wipe everything — tables, enums, and the component_net_amounts view.
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
        await conn.run_sync(Base.metadata.create_all)
        # create_all does not know about the view — create it explicitly.
        await conn.execute(text(VIEW_DDL))
    yield engine
    async with engine.begin() as conn:
        # Leave a clean schema behind. (drop_all() can't sort the
        # transactions <-> ai_tasks FK cycle, so wipe it the same way.)
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()


@pytest_asyncio.fixture
async def session(test_engine):
    """Plain async session for direct DB reads/asserts."""
    maker = async_sessionmaker(test_engine, expire_on_commit=False)
    async with maker() as db:
        yield db


@pytest_asyncio.fixture
async def client(test_engine):
    """HTTP client against the real app, with DB access pointed at the test DB."""
    maker = async_sessionmaker(test_engine, expire_on_commit=False)

    async def override_get_db():
        async with maker() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)
    async with _TestClient(transport=transport, base_url="http://test") as http:
        yield http
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def user_auth(client):
    """Register a fresh user through the API.

    Returns {"headers": dict, "token": str, "user": dict}.
    """
    email = f"user-{uuid.uuid4().hex[:10]}@example.com"
    resp = await client.post(
        "/auth/register",
        json={
            "email": email,
            "password": "password123",
            "name": "Test User",
            "default_currency": "INR",
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    return {
        "headers": {"Authorization": f"Bearer {data['access_token']}"},
        "token": data["access_token"],
        "user": data["user"],
    }
