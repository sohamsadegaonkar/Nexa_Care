"""Bounded single-database probe with synthetic fixtures and no timing gates.

Latency includes NullPool connection, two erasure lookups, merged timeline
query and session teardown. Excludes HTTP, identity, consent and ledger writes.
Emit aggregate measurements only, never SQL, clinical values or identifiers.
"""

import asyncio
import json
import math
import os
import uuid
from datetime import datetime, timedelta, timezone
from time import perf_counter

import pytest
from sqlalchemy import delete, event, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.v2 import patient_record_routes as records
from app.models.patient_records import TimelineEvent, Vitals
from app.security.erasure_registry import check_erasure_registry
from tests.helpers.qualification_infra import require_disposable_database_name

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]
AT = datetime(2026, 1, 1, tzinfo=timezone.utc)
PAGE = 20


def _engine():
    value = os.getenv("TEST_DATABASE_URL")
    if not value:
        pytest.skip("Requires disposable PostgreSQL")
    url = make_url(value)
    if (
        os.getenv("NEXA_ALLOW_DISPOSABLE_TEST_DB") != "1"
        or url.host not in {"127.0.0.1", "localhost", "::1"}
        or url.drivername not in {"postgresql", "postgresql+asyncpg"}
        or url.query
    ):
        pytest.fail("Expected explicitly disposable loopback PostgreSQL")
    require_disposable_database_name(url.database)
    return create_async_engine(
        url.set(drivername="postgresql+asyncpg"), poolclass=NullPool,
        hide_parameters=True, connect_args={"command_timeout": 15},
    )


async def _seed(conn, patient, size):
    # Tied timestamps exercise the UUID tiebreaker and linked marker suppression.
    rows = [
        dict(id=uuid.uuid4(), patient_id=patient, recorded_at=AT + timedelta(seconds=i // 8),
             type="HR", value="72", unit="bpm", source="manual", risk_level="LOW_RISK")
        for i in range(size)
    ]
    markers = [
        dict(id=uuid.uuid4(), patient_id=patient, event_type="VITALS",
             event_ref_id=r["id"], occurred_at=r["recorded_at"],
             summary="synthetic", source="manual")
        for r in rows
    ]
    await conn.execute(insert(Vitals.__table__), rows)
    await conn.execute(insert(TimelineEvent.__table__), markers)
    return sorted(((r["recorded_at"], r["id"]) for r in rows), reverse=True)


async def _page(db, patient, cursor, expected):
    await check_erasure_registry(str(patient), db)
    items, following = await records._fetch_patient_longitudinal_timeline(
        str(patient), db, limit=PAGE, cursor=cursor, provider_view=True,
    )
    await check_erasure_registry(str(patient), db)
    assert [row["event_id"] for row in items] == [str(pk) for _, pk in expected[:PAGE]]
    assert all(row["record_id"] is None for row in items)
    assert bool(following) == (len(expected) > PAGE)
    return following


async def _probe(engine, label, patients, histories, depth, capsys):
    samples = []
    connections = []
    reads = []
    active = peak = queries = 0

    def checkout(*args):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)

    def checkin(*args):
        nonlocal active
        active -= 1

    def count_query(*args):
        nonlocal queries
        queries += 1

    hooks = {"checkout": checkout, "checkin": checkin, "before_cursor_execute": count_query}
    for name, fn in hooks.items():
        event.listen(engine.sync_engine, name, fn)

    async def reader(patient):
        history = histories[patient]
        cursor = records._encode_keyset_cursor(*history[depth - 1], "vital") if depth else None
        expected = history[depth:]
        for _ in range(100 // len(patients)):
            start = perf_counter()
            async with AsyncSession(engine) as db:
                await db.connection()
                connected = perf_counter()
                await _page(db, patient, cursor, expected)
                finished = perf_counter()
            connections.append((connected - start) * 1000)
            reads.append((finished - connected) * 1000)
            samples.append((perf_counter() - start) * 1000)

    try:
        start = perf_counter()
        async with asyncio.TaskGroup() as group:
            for patient in patients:
                group.create_task(reader(patient))
        duration = perf_counter() - start
    finally:
        for name, fn in hooks.items():
            event.remove(engine.sync_engine, name, fn)

    assert active == 0 and 1 <= peak <= len(patients)
    if len(patients) > 1:
        assert peak > 1
    assert len(samples) == 100
    # Five bounded streams plus two registry lookups. No per-vital lookup.
    assert queries <= 8 * len(samples)
    def percentile(values, p):
        return round(sorted(values)[math.ceil(len(values) * p / 100) - 1], 2)

    metrics = {
        "case": label, "n": len(samples), "peak_reader_connections": peak,
        "queries_per_read": queries / len(samples),
        "reads_per_second": round(len(samples) / duration, 1),
        "acquire_p95_ms": percentile(connections, 95),
        "read_p95_ms": percentile(reads, 95),
        **{f"p{p}_ms": percentile(samples, p) for p in (50, 95, 99)},
    }
    with capsys.disabled():
        print("NEXA_RECORD_LOAD", json.dumps(metrics, sort_keys=True), flush=True)


async def _plans(conn, patient, capsys):
    for label, stmt in (
        ("typed", records._window(
            select(Vitals).where(Vitals.patient_id == patient),
            Vitals.recorded_at, Vitals.id, None, PAGE, "vital",
        )),
        ("markers", records._window(
            records._unrepresented_events(patient, None),
            TimelineEvent.occurred_at, TimelineEvent.id, None, PAGE, "event",
        )),
    ):
        compiled = stmt.compile(dialect=conn.dialect, compile_kwargs={"render_postcompile": True})
        params = tuple(compiled.params[key] for key in compiled.positiontup)
        result = await conn.exec_driver_sql(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + str(compiled), params
        )
        raw = result.scalar_one()
        plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]
        root = plan["Plan"]
        assert root["Actual Rows"] == (PAGE + 1 if label == "typed" else 0)

        def nodes(node):
            yield node["Node Type"]
            for child in node.get("Plans", []):
                yield from nodes(child)

        with capsys.disabled():
            print("NEXA_RECORD_PLAN", json.dumps({
                "case": label, "nodes": sorted(set(nodes(root))),
                "execution_ms": plan["Execution Time"],
                "blocks_hit": root["Shared Hit Blocks"],
                "blocks_read": root["Shared Read Blocks"],
            }), flush=True)


async def test_single_database_patient_locality_and_connection_pressure(capsys):
    engine = _engine()
    short, *long = [uuid.uuid4() for _ in range(5)]
    patients = [short, *long]
    histories = {}
    seeded = False
    try:
        async with engine.begin() as conn:
            assert (await conn.scalar(text("SELECT current_database()"))) == engine.url.database
            for patient in patients:
                histories[patient] = await _seed(conn, patient, 40 if patient == short else 2000)
        seeded = True
        async with engine.connect() as conn:
            await _plans(conn, long[0], capsys)
        for label, readers, depth in (
            ("short_serial", [short], 0),
            ("long_serial", long[:1], 0),
            ("long_hot_four", [long[0]] * 4, 0),
            ("long_spread_four", long, 0),
            ("long_deep_four", long, 1800),
        ):
            await _probe(engine, label, readers, histories, depth, capsys)

        # The writer is outside the measured reader connections. A dirty
        # read would place its newer observation ahead of the expected page.
        async with AsyncSession(engine) as writer:
            writer.add(Vitals(
                patient_id=long[0], recorded_at=AT + timedelta(days=1),
                type="HR", value="72", unit="bpm", source="manual",
            ))
            await writer.flush()
            await _probe(engine, "long_hot_four_pending_write", [long[0]] * 4,
                         histories, 0, capsys)
            await writer.rollback()

        # Walk all pages independently using returned cursors.
        async with AsyncSession(engine) as db:
            cursor = None
            for i in range(0, len(histories[long[0]]), PAGE):
                cursor = await _page(db, long[0], cursor, histories[long[0]][i:])
            assert cursor is None
    finally:
        try:
            if seeded:
                async with engine.begin() as conn:
                    for table in (TimelineEvent, Vitals):
                        result = await conn.execute(
                            delete(table).where(table.patient_id.in_(patients))
                        )
                        assert result.rowcount == sum(map(len, histories.values()))
        finally:
            await engine.dispose()
