"""Disposable PostgreSQL drill only. Never accept an operator-supplied archive or target."""

import asyncio
import os
import re
import subprocess
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.helpers.qualification_infra import require_disposable_database_name
from tests.helpers.round1_postgres import qualification_target


@asynccontextmanager
async def empty_database():
    base = qualification_target()
    name = f"nexa_qual_restore_{uuid.uuid4().hex}"
    require_disposable_database_name(name)
    admin = create_async_engine(
        base.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    try:
        async with admin.connect() as conn:
            # Never pre-drop an existing database or force-disconnect a client.
            await conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
            try:
                engine = create_async_engine(
                    base.set(database=name), poolclass=NullPool, hide_parameters=True
                )
                try:
                    yield engine
                finally:
                    await engine.dispose()
            finally:
                await conn.execute(text(f'DROP DATABASE "{name}"'))
    finally:
        await admin.dispose()


async def snapshot(engine, path, *, restore=False):
    url = engine.url
    base = qualification_target()
    if (
        url == base
        or url != base.set(database=url.database)
        or not re.fullmatch("nexa_qual_restore_[a-f0-9]{32}", url.database or "")
    ):
        raise ValueError("Unexpected restore drill target")
    require_disposable_database_name(url.database)
    # No inherited service, hostaddr or connection options. No credentials on argv.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")}
    env.update(
        PGHOST=url.host,
        PGPORT=str(url.port),
        PGUSER=url.username,
        PGPASSWORD=url.password or "",
        PGDATABASE=url.database,
        PGCONNECT_TIMEOUT="5",
    )
    common = ["--no-owner", "--no-privileges", "--no-password"]
    if restore:
        command = [
            "pg_restore",
            *common,
            "--exit-on-error",
            "--single-transaction",
            "--dbname",
            url.database,
            str(path),
        ]
    else:
        command = ["pg_dump", *common, "--format=custom", "--file", str(path)]
    # Avoid picking a newer distro pg_wrapper default than CI's PostgreSQL 16.
    binary = Path("/usr/lib/postgresql/16/bin") / command[0]
    if os.name == "posix" and binary.is_file():
        command[0] = str(binary)
    start = perf_counter()
    result = await asyncio.to_thread(
        subprocess.run,
        command,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=90,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"{command[0]} failed ({result.returncode}), check client/server versions and privileges"
        )
    return round((perf_counter() - start) * 1000, 1)
