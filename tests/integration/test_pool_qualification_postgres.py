"""Same synthetic mixed workload with fresh connections and a bounded local pool."""

import asyncio
import json
import math
import uuid
from time import perf_counter

import pytest
from sqlalchemy import delete, event, select, text
from sqlalchemy.exc import TimeoutError as CheckoutTimeout
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import DatabaseConfig
from app.core.database import build_database_engine
from app.models.patient_records import TimelineEvent, Vitals
from app.services.provider_object_receipts import ARCHIVE, ObjectReceipt
from tests.helpers.provider_source import synthetic_pdf
from tests.helpers.round1_postgres import qualification_target
from tests.integration.test_provider_ingestion_reliability import flow as provider_flow
from tests.integration.test_provider_recovery import _recovery_events
from tests.integration.test_record_partition_load_postgres import _page, _seed

flow = provider_flow
pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def target():
    return DatabaseConfig(
        url=qualification_target().render_as_string(hide_password=False)
    )


async def test_reset_rollback_and_disconnect(target):
    engine = build_database_engine(target, local_pool_size=2)
    try:
        async with engine.begin() as db:
            pid = await db.scalar(text("SELECT pg_backend_pid()"))
            await db.execute(text("SET nexa.pool_test = 'previous'"))
            await db.execute(text("CREATE TEMP TABLE previous_session (id int)"))
            await db.execute(text("SELECT pg_advisory_lock(18051, 27062)"))
        async with engine.connect() as db:
            assert await db.scalar(text("SELECT pg_backend_pid()")) == pid
            assert not await db.scalar(
                text("SELECT current_setting('nexa.pool_test', true)")
            )
            assert (
                await db.scalar(text("SELECT to_regclass('pg_temp.previous_session')"))
                is None
            )
            assert not await db.scalar(
                text(
                    "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory')"
                )
            )
            patient = uuid.uuid4()
            await _seed(db, patient, 2)
            # Close without commit. A reused connection must not publish the rows.
        async with engine.connect() as db:
            assert await db.scalar(text("SELECT pg_backend_pid()")) == pid
            assert (
                await db.scalar(select(Vitals.id).where(Vitals.patient_id == patient))
                is None
            )
            driver = (await db.get_raw_connection()).driver_connection
        # Simulate a dropped idle socket and exercise pre-ping on the next checkout.
        await driver.close()
        async with engine.connect() as db:
            assert await db.scalar(text("SELECT pg_backend_pid()")) != pid
        assert not engine.pool.checkedout()
    finally:
        await engine.dispose()


async def test_saturation_never_approves_unaudited_cleanup(target, flow):
    engine = build_database_engine(target, local_pool_size=2)
    receipt = ObjectReceipt(ARCHIVE, flow.tenant, uuid.uuid4())
    try:
        async with AsyncSession(engine) as owner:
            await owner.connection()
            async with engine.connect():
                with pytest.raises(CheckoutTimeout):
                    await receipt.request_cleanup(owner, "archive_cleanup")
                assert not await _recovery_events(owner, flow.tenant)
            await receipt.request_cleanup(owner, "archive_cleanup")
            await owner.rollback()
        async with AsyncSession(engine) as observer:
            assert await _recovery_events(observer, flow.tenant) == [
                ("PROVIDER_OBJECT_RECOVERY_REQUESTED", "STARTED")
            ]
        assert not engine.pool.checkedout()
    finally:
        await engine.dispose()


def _percentiles(values):
    ordered = sorted(values)
    return {
        f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1], 2)
        for p in (50, 95, 99)
    }


@pytest.mark.parametrize("size", [0, 8], ids=["fresh", "bounded"])
async def test_mixed_workload(target, flow, size, capsys):
    histories = {}
    engine = build_database_engine(target, local_pool_size=size)
    original = flow.factory.kw["bind"]
    async with original.begin() as conn:
        for _ in range(4):
            patient = uuid.uuid4()
            histories[patient] = await _seed(conn, patient, 256)

    active = peak = opened = 0
    samples = {"read": [], "checkout": [], "upload": [], "journal": []}

    @event.listens_for(engine.sync_engine, "connect")
    def connected(*_):
        nonlocal opened
        opened += 1

    @event.listens_for(engine.sync_engine, "checkout")
    def checkout(*_):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)

    @event.listens_for(engine.sync_engine, "checkin")
    def checkin(*_):
        nonlocal active
        active -= 1

    async def reader(patient, history):
        for _ in range(25):
            start = perf_counter()
            async with flow.factory() as session:
                await session.connection()
                samples["checkout"].append((perf_counter() - start) * 1000)
                await _page(session, patient, None, history)
            samples["read"].append((perf_counter() - start) * 1000)

    async def writer():
        for i in range(8):
            payload = synthetic_pdf(f"mixed-{i}")
            start = perf_counter()
            result = await flow.upload(key=f"mixed-upload-{i}", data=payload)
            assert not result["duplicate"]
            samples["upload"].append((perf_counter() - start) * 1000)

    async def journal():
        # Simulate interruption after a committed cleanup request. No remote side effects.
        for _ in range(8):
            receipt = ObjectReceipt(ARCHIVE, flow.tenant, uuid.uuid4())
            start = perf_counter()
            async with flow.factory() as owner:
                await owner.connection()
                await receipt.request_cleanup(owner, "archive_cleanup")
                await owner.rollback()
            samples["journal"].append((perf_counter() - start) * 1000)

    flow.factory.configure(bind=engine)
    try:
        start = perf_counter()
        async with asyncio.TaskGroup() as group:
            for patient, history in histories.items():
                group.create_task(reader(patient, history))
            group.create_task(writer())
            group.create_task(journal())
        duration = perf_counter() - start
        measured_opened = opened
        assert active == 0 and 2 <= peak <= 8
        if size:
            assert opened <= size
        else:
            assert opened >= 100
        assert [len(s) for s in samples.values()] == [100, 100, 8, 8]
        assert await flow.counts() == (8, 8, 8, 8)
        assert len(flow.objects()) == 8
        async with flow.factory() as db:
            assert (
                await _recovery_events(db, flow.tenant)
                == [("PROVIDER_OBJECT_RECOVERY_REQUESTED", "STARTED")] * 8
            )
        with capsys.disabled():
            print(
                "POOL_MIX",
                json.dumps(
                    {
                        "limit": size,
                        "peak": peak,
                        "opened": measured_opened,
                        "ops_per_s": round(116 / duration, 2),
                        "ms": {k: _percentiles(v) for k, v in samples.items()},
                    }
                ),
            )
    finally:
        flow.factory.configure(bind=original)
        await engine.dispose()
        async with original.begin() as conn:
            for model in (TimelineEvent, Vitals):
                await conn.execute(delete(model).where(model.patient_id.in_(histories)))
