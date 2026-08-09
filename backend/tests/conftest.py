"""Shared pytest fixtures for the Paisa backend.

Tests run against a dedicated PostgreSQL database (paisa_test by default,
override with TEST_DATABASE_URL). The schema is created from
``Base.metadata`` once per session and wiped at the end — Alembic is not
involved; this is a throwaway test database.
"""

import os
import uuid

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.database import Base, get_db
from app.main import app

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://paisa:paisa@localhost:5432/paisa_test",
)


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
    async with AsyncClient(transport=transport, base_url="http://test") as http:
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
