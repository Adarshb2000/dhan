"""FastAPI application entry point."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.config import settings
from app.database import engine, async_session_maker
from app.auth.router import router as auth_router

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

# CORS — allow the frontend origin(s) from settings
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router, prefix="/auth", tags=["auth"])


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
