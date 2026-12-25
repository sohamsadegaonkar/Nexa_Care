"""Async SQLAlchemy engine and session factory for the provider layer."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from functools import lru_cache
import os
import ssl
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import (
    ConfigError,
    DatabaseConfig,
    get_database_config,
    runtime_environment,
)


def create_database_ssl_context(ca_path: Path | str | None) -> ssl.SSLContext | None:
    """Create a strictly verified SSLContext for Amazon RDS connections.

    Enforces CERT_REQUIRED and check_hostname = True using the authoritative CA bundle.
    Returns None if ca_path is None (used for local development and unit tests).
    """
    if ca_path is None:
        return None
    path = Path(ca_path).expanduser().resolve()
    if not path.is_file():
        raise ConfigError(f"DATABASE_SSL_CA_PATH not found: {path}")
    try:
        context = ssl.create_default_context(cafile=str(path))
    except (ssl.SSLError, OSError) as exc:
        raise ConfigError("DATABASE_SSL_CA_PATH contains invalid certificates") from exc
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def build_database_connect_args(
    config: DatabaseConfig | None = None,
) -> dict[str, Any]:
    """Build shared asyncpg connection arguments for API and migrations.

    Ensures application engine and Alembic migration runner share the identical
    caching and TLS verification contract.
    """
    if config is None:
        config = get_database_config()

    parsed = urlsplit(config.url)
    query_params = parse_qs(parsed.query)
    conflicting_keys = {"ssl", "sslmode", "sslrootcert", "sslcert", "sslkey"} & set(
        query_params.keys()
    )
    if conflicting_keys:
        raise ConfigError(
            f"DATABASE_URL query contains conflicting TLS parameters: {', '.join(sorted(conflicting_keys))}. "
            "TLS configuration must be controlled via DATABASE_SSL_CA_PATH."
        )

    connect_args: dict[str, Any] = {
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
        "prepared_statement_name_func": lambda: f"__nexa_{uuid4().hex}__",
    }
    ssl_context = create_database_ssl_context(config.ssl_ca_path)
    if ssl_context is not None:
        connect_args["ssl"] = ssl_context

    return connect_args


def _reset_session(connection, _record, state) -> None:
    # A rollback alone leaves role, GUCs, temp tables and session locks behind.
    # Run outside a transaction. SQLAlchemy invalidates on any reset failure.
    if not state.terminate_only:
        connection.rollback()
        connection.run_async(lambda raw: raw.execute("DISCARD ALL", timeout=2))


def build_database_engine(
    config: DatabaseConfig, *, local_pool_size: int = 0
) -> AsyncEngine:
    """Round 1 is limited to direct loopback asyncpg. Never stack on a hosted pooler."""
    if type(local_pool_size) is not int or (
        local_pool_size != 0 and not 2 <= local_pool_size <= 32
    ):
        raise ConfigError("NEXA_LOCAL_DB_POOL_SIZE must be 0 or 2 through 32")
    options: dict[str, Any] = {"poolclass": NullPool}
    if local_pool_size:
        url = make_url(config.url)
        if (
            runtime_environment() not in {"local", "test", "development"}
            or url.drivername != "postgresql+asyncpg"
            or url.host not in {"127.0.0.1", "::1"}
            or url.query
            or not url.port
        ):
            raise ConfigError(
                "Pooling requires a local, test or development runtime and direct loopback asyncpg URL with port and no query"
            )
        # The independent cleanup journal needs a second checkout inside 5s.
        options = dict(
            pool_size=local_pool_size,
            max_overflow=0,
            pool_timeout=1,
            pool_reset_on_return=None,
        )
    engine = create_async_engine(
        config.url,
        echo=config.echo_sql,
        pool_pre_ping=True,
        connect_args=build_database_connect_args(config),
        **options,
    )
    if local_pool_size:
        event.listen(engine.sync_engine, "reset", _reset_session)
    return engine


@lru_cache
def get_async_engine() -> AsyncEngine:
    """Create a cached engine. Keep NullPool unless explicitly qualifying locally."""
    value = os.getenv("NEXA_LOCAL_DB_POOL_SIZE", "0")
    if not (value.isascii() and value.isdecimal() and len(value) <= 2):
        raise ConfigError("Invalid NEXA_LOCAL_DB_POOL_SIZE")
    return build_database_engine(get_database_config(), local_pool_size=int(value))


@lru_cache
def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return a cached session factory for dependency injection."""

    return async_sessionmaker(
        bind=get_async_engine(),
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Yield a request-scoped async database session."""

    session_factory = get_session_factory()
    async with session_factory() as session:
        try:
            yield session
        finally:
            await session.close()


async def get_provider_contact_mutation_session() -> AsyncGenerator[AsyncSession, None]:
    """Yield a distinct request-scoped async database session for contact mutations.

    Separates contact mutation transactions from authentication read transactions,
    ensuring provider_contact_assurance_service enters with a clean session and
    retains sole ownership of its transaction boundary.
    """

    session_factory = get_session_factory()
    async with session_factory() as session:
        try:
            yield session
        finally:
            await session.close()
