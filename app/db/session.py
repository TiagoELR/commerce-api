"""Async engine, session factory and request-scoped session dependency."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings, get_settings


def build_connect_args(settings: Settings) -> dict[str, Any]:
    """asyncpg/SQLAlchemy connect arguments (transaction-pooler safe when cache=0)."""
    cache_size = settings.db_prepared_statement_cache_size
    connect_args: dict[str, Any] = {
        # Consumed by SQLAlchemy's asyncpg dialect (its statement cache).
        "prepared_statement_cache_size": cache_size,
        # Consumed by asyncpg itself (named prepared statement cache).
        "statement_cache_size": cache_size,
    }
    server_settings: dict[str, str] = {}
    if settings.db_statement_timeout_ms > 0:
        server_settings["statement_timeout"] = str(settings.db_statement_timeout_ms)
    if settings.db_lock_timeout_ms > 0:
        server_settings["lock_timeout"] = str(settings.db_lock_timeout_ms)
    if settings.db_idle_in_transaction_timeout_ms > 0:
        server_settings["idle_in_transaction_session_timeout"] = str(
            settings.db_idle_in_transaction_timeout_ms
        )
    if server_settings:
        connect_args["server_settings"] = server_settings
    return connect_args


_settings = get_settings()

engine = create_async_engine(
    _settings.database_url,
    echo=_settings.db_echo,
    pool_pre_ping=True,
    pool_size=_settings.db_pool_size,
    max_overflow=_settings.db_max_overflow,
    pool_recycle=_settings.db_pool_recycle_seconds,
    connect_args=build_connect_args(_settings),
)

SessionFactory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionFactory() as session:
        yield session


async def dispose_engine() -> None:
    await engine.dispose()
