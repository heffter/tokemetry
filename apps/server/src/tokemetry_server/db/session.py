"""Async engine and session factory.

The application uses SQLAlchemy's async engine (asyncpg in production,
aiosqlite in development). Alembic migrations run separately with a sync
engine; see ``db/migrations/env.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from tokemetry_server.config import Settings, get_settings

#: How long a SQLite connection waits for another writer, in milliseconds.
#: Collectors on several machines, the cost worker and the alert loop all write.
SQLITE_BUSY_TIMEOUT_MS = 30_000


def _configure_sqlite(dbapi_connection: Any, _record: object) -> None:
    """Let readers and a writer work side by side, and writers queue up.

    Without write-ahead logging a dashboard query blocks an upload and the
    other way round, which fails with "database is locked" under load.
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA journal_mode=WAL")
    finally:
        cursor.close()


def create_engine(settings: Settings | None = None) -> AsyncEngine:
    """Create an async engine from settings (or the process singleton)."""
    resolved = settings if settings is not None else get_settings()
    engine = create_async_engine(resolved.database_url, future=True)
    if engine.dialect.name == "sqlite":
        event.listen(engine.sync_engine, "connect", _configure_sqlite)
    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create a session factory bound to ``engine``."""
    return async_sessionmaker(engine, expire_on_commit=False)


async def session_scope(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Yield a session, committing on success and rolling back on error.

    Intended for use as a FastAPI dependency and in background tasks.
    """
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
