"""FastAPI application entry point."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.config import settings
from app.database import engine, async_session_maker
from app.accounts.router import router as accounts_router
from app.ai.limits import EmailBodyLimitMiddleware
from app.ai.router import router as ai_router
from app.admin.router import router as admin_router
from app.auth.router import router as auth_router
from app.budgets.router import router as budgets_router
from app.categories.router import router as categories_router
from app.currency.router import router as currency_router
from app.dashboard.router import router as dashboard_router
from app.investments.router import router as investments_router
from app.mail.router import router as mail_router
from app.review.router import router as review_router
from app.secrets.router import router as secrets_router
from app.splits.router import router as splits_router
from app.tags.router import router as tags_router
from app.transactions.router import router as transactions_router

logger = logging.getLogger(__name__)


def warn_if_proxy_settings_missing() -> None:
    if settings.proxy_mode == "legacy":
        logger.warning("Proxy settings are missing from .env; run ./setup.sh to set them.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Engine is created at import time (module-level in app.database).
    # No create_all() here — schema changes only via Alembic migrations.
    logger.info("Application starting up")
    warn_if_proxy_settings_missing()
    yield
    await engine.dispose()
    logger.info("Application shutting down")


app = FastAPI(title="Paisa API", version="0.1.0", lifespan=lifespan)

app.add_middleware(EmailBodyLimitMiddleware)

# CORS — allow the frontend origin(s) from settings
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router, prefix="/auth", tags=["auth"])
app.include_router(admin_router, prefix="/admin/users", tags=["admin"])
app.include_router(accounts_router, prefix="/accounts", tags=["accounts"])
app.include_router(transactions_router, prefix="/transactions", tags=["transactions"])
app.include_router(categories_router, prefix="/categories", tags=["categories"])
app.include_router(tags_router, prefix="/tags", tags=["tags"])
app.include_router(budgets_router, prefix="/budgets", tags=["budgets"])
app.include_router(currency_router, prefix="/currency", tags=["currency"])
app.include_router(splits_router, tags=["splits"])
app.include_router(ai_router, prefix="/ai", tags=["ai"])
app.include_router(review_router, prefix="/review", tags=["review"])
app.include_router(investments_router, prefix="/investments", tags=["investments"])
app.include_router(dashboard_router, prefix="/dashboard", tags=["dashboard"])
app.include_router(secrets_router, prefix="/secrets", tags=["secrets"])
app.include_router(mail_router, prefix="/mail", tags=["mail"])


@app.get("/health")
async def health() -> dict:
    """Health check — reports DB connectivity status."""
    db_status = "ok"
    try:
        async with async_session_maker() as session:
            await session.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 — report any failure as unhealthy
        logger.exception("Health check DB failure")
        db_status = f"error: {exc.__class__.__name__}"
    return {"status": "ok" if db_status == "ok" else "degraded", "database": db_status}
