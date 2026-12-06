"""Database engine and session helpers for the C application."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import Settings

DB_CONNECT_TIMEOUT_SECONDS = 5.0


def database_url(settings: Settings) -> str:
    """Return the required PostgreSQL DSN without exposing it in errors."""
    if settings.database_url is None:
        raise RuntimeError("DATABASE_URL is required for the C application")
    return settings.database_url.get_secret_value()


def create_engine(settings: Settings) -> AsyncEngine:
    """Create the async engine used by the API/worker processes."""
    url = database_url(settings)
    try:
        return create_async_engine(
            url,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=5,
            connect_args={"timeout": DB_CONNECT_TIMEOUT_SECONDS},
        )
    except Exception:
        # Never echo the DSN (it contains the database password) in startup logs.
        raise RuntimeError("DATABASE_URL is invalid for the C application") from None


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@asynccontextmanager
async def session_scope(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Yield a session and roll back on error; callers commit explicitly."""
    async with session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
