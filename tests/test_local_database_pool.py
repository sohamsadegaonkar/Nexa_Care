"""Local qualification must never silently change hosted or migration pooling."""

from unittest.mock import Mock

import pytest
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool

from app.core import database
from app.core.config import ConfigError, DatabaseConfig
from tests.helpers.round1_postgres import qualification_target

LOCAL = "postgresql+asyncpg://127.0.0.1:5432/nexa_qual_local"


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(
        database, "get_database_config", lambda: DatabaseConfig(url=LOCAL)
    )
    database.get_async_engine.cache_clear()
    yield database.get_async_engine
    database.get_async_engine.cache_clear()


def test_default_is_unpooled(monkeypatch, engine):
    monkeypatch.delenv("NEXA_LOCAL_DB_POOL_SIZE", raising=False)
    assert isinstance(engine().pool, NullPool)


def test_explicit_bounded_pool(monkeypatch, engine):
    monkeypatch.setenv("NEXA_LOCAL_DB_POOL_SIZE", "8")
    assert isinstance(engine().pool, AsyncAdaptedQueuePool)
    assert engine().pool.size() == 8


@pytest.mark.parametrize(
    "environment", ["alpha", "preview", "pilot", "staging", "production"]
)
def test_no_hosted_opt_in_even_through_local_proxy(monkeypatch, environment):
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.setenv("ENVIRONMENT", environment)
    with pytest.raises(ConfigError, match="Pooling requires"):
        database.build_database_engine(DatabaseConfig(url=LOCAL), local_pool_size=4)


@pytest.mark.parametrize(
    "value", ["", "1", "-1", "33", "1.2", "auto", "１２", "0" * 5000]
)
def test_bad_limit_rejected(monkeypatch, engine, value):
    monkeypatch.setenv("NEXA_LOCAL_DB_POOL_SIZE", value)
    with pytest.raises(ConfigError):
        engine()


@pytest.mark.parametrize(
    "url",
    [
        LOCAL.replace("127.0.0.1", "example.pooler.supabase.com"),
        LOCAL.replace(":5432", ""),
        LOCAL.replace("+asyncpg", ""),
        LOCAL + "?host=external.example",
        LOCAL + "?ssl=disable",
    ],
)
def test_disallow_ambiguous_pool_targets(url):
    with pytest.raises(ConfigError):
        database.build_database_engine(DatabaseConfig(url=url), local_pool_size=4)


def test_reset_errors_propagate_to_pool_for_invalidation():
    connection = Mock()
    connection.run_async.side_effect = RuntimeError
    with pytest.raises(RuntimeError):
        database._reset_session(connection, None, Mock(terminate_only=False))
    connection.rollback.assert_called_once()
    database._reset_session(connection, None, Mock(terminate_only=True))
    connection.run_async.assert_called_once()


@pytest.mark.parametrize(
    "consent,url",
    [
        ("0", "postgresql://tester@127.0.0.1:5432/nexa_qual_local"),
        ("1", "postgresql://tester@127.0.0.1:5432/postgres"),
        ("1", "postgresql://tester@127.0.0.1:5432/nexa_qual_x?host=external.example"),
        ("1", "postgresql://tester@external.example:5432/nexa_qual_local"),
        ("1", "postgresql://tester@127.0.0.1/nexa_qual_local"),
        ("1", "postgresql://tester@127.0.0.1:5432/nexa_qual_x;drop"),
    ],
)
def test_restore_target_rejected_before_connection(monkeypatch, consent, url):
    monkeypatch.setenv("TEST_DATABASE_URL", url)
    monkeypatch.setenv("NEXA_ALLOW_DISPOSABLE_TEST_DB", consent)
    with pytest.raises(ValueError):
        qualification_target()
