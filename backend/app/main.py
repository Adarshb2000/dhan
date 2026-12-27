"""FastAPI application entry point."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.config import settings
from app.database import engine, async_session_maker
from app.accounts.router import router as accounts_router
from app.ai.limits import EmailBodyLimitMiddleware
from app.ai.router import router as ai_router
from app.admin.router import router as admin_router
from app.auth.passkey_router import router as passkey_router
from app.auth.router import router as auth_router
from app.budgets.router import router as budgets_router
from app.categories.router import router as categories_router
from app.currency.router import router as currency_router
from app.dashboard.router import router as dashboard_router
from app.deposits.router import router as deposits_router
from app.investments.router import router as investments_router
from app.documents.router import router as documents_router
from app.mail.router import router as mail_router
from app.review.router import router as review_router
from app.secrets.router import router as secrets_router
from app.splits.router import router as splits_router
from app.statements.router import router as statements_router
from app.tags.router import router as tags_router
from app.transactions.router import router as transactions_router
from app.trusted.router import router as trusted_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Engine is created at import time (module-level in app.database).
    # No create_all() here — schema changes only via Alembic migrations.
    logger.info("Application starting up")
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
app.include_router(passkey_router, prefix="/auth/passkeys", tags=["passkeys"])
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
app.include_router(statements_router, prefix="/statements", tags=["statements"])
app.include_router(investments_router, prefix="/investments", tags=["investments"])
app.include_router(dashboard_router, prefix="/dashboard", tags=["dashboard"])
app.include_router(deposits_router, prefix="/deposits", tags=["deposits"])
app.include_router(secrets_router, prefix="/secrets", tags=["secrets"])
app.include_router(mail_router, prefix="/mail", tags=["mail"])
app.include_router(documents_router, prefix="/documents", tags=["documents"])
app.include_router(trusted_router, prefix="/trusted-senders", tags=["trusted-senders"])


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


@app.get("/setup-check")
async def setup_check(
    request: Request,
    response: Response,
    token: str = Query(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
) -> dict:
    """Public, unauthenticated probe used by `./setup.sh check` to test the public URL.

    Echoes the caller's token and the client address as uvicorn/nginx resolved it (the
    requester's own address), so setup can tell whether X-Forwarded-For survives the proxy.
    """
    response.headers["Cache-Control"] = "no-store"
    return {"service": "paisa", "token": token, "client_ip": request.client.host if request.client else ""}
