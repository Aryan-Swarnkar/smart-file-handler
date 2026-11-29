"""Async engine + session factory.

- One session per request via the get_session dependency.
- expire_on_commit=False: after commit, ORM objects stay usable without a
  second SELECT (avoids implicit IO surprises inside async handlers).
- pool_pre_ping: survive DB restarts transparently.
- Phase 12 guardrails: the pool size, wait timeout and PostgreSQL
  `statement_timeout` are settings, not constants. A pool that can only wait
  forever and a query that can only run forever are both ways to turn one slow
  dependency into a dead API; each is now bounded and configurable per
  environment.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings

_settings = get_settings()

_connect_args: dict[str, Any] = {}
if _settings.DB_STATEMENT_TIMEOUT_MS > 0:
    # Server-side, not client-side: PostgreSQL cancels the statement itself, so
    # the connection comes back to the pool usable. `command_timeout` would
    # leave the server still working on a query nobody is waiting for.
    _connect_args["server_settings"] = {
        "statement_timeout": str(_settings.DB_STATEMENT_TIMEOUT_MS)
    }

engine: AsyncEngine = create_async_engine(
    _settings.DATABASE_URL,
    pool_size=_settings.DB_POOL_SIZE,
    max_overflow=_settings.DB_MAX_OVERFLOW,
    pool_timeout=_settings.DB_POOL_TIMEOUT_SECONDS,
    pool_pre_ping=True,
    pool_recycle=_settings.DB_POOL_RECYCLE_SECONDS,
    pool_use_lifo=_settings.DB_POOL_USE_LIFO,
    connect_args=_connect_args,
)

session_factory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    autoflush=False,
    expire_on_commit=False,
)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: exactly one session per request, always closed."""
    async with session_factory() as session:
        yield session
