"""Strict target check for direct local pooling and restore qualification."""

import os

import pytest
from sqlalchemy.engine import URL, make_url

from tests.helpers.qualification_infra import require_disposable_database_name


def qualification_target() -> URL:
    value = os.getenv("TEST_DATABASE_URL")
    if not value:
        pytest.skip("Requires disposable PostgreSQL")
    url = make_url(value)
    if (
        os.getenv("NEXA_ALLOW_DISPOSABLE_TEST_DB") != "1"
        or url.drivername not in {"postgresql+asyncpg", "postgresql"}
        or url.host != "127.0.0.1"
        or not url.username
        or not url.port
        or url.query
        or not url.database
        or url.database != url.database.strip()
    ):
        raise ValueError(
            "Round 1 requires explicit disposable IPv4 loopback PostgreSQL"
        )
    require_disposable_database_name(url.database)
    return url.set(drivername="postgresql+asyncpg")
