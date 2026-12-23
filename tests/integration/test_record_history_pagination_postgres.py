"""Run record handlers on a migrated, disposable PostgreSQL database. Always roll back."""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi import HTTPException, Response
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.v2 import patient_record_routes as records
from app.models.patient_records import Allergy, DocumentReference, Medication, TimelineEvent, Vitals
from app.security.clinical_categories import ClinicalCategory
from app.services.emergency_summary_service import build_emergency_summary

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]
AT = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def history_db():
    value = os.getenv("TEST_DATABASE_URL")
    if not value:
        pytest.skip("Disposable PostgreSQL not configured")
    url = make_url(value)
    if (
        url.host not in {"localhost", "127.0.0.1", "::1"}
        or not (url.database or "").startswith("nexa_qual_")
        or url.query
        or os.getenv("NEXA_ALLOW_DISPOSABLE_TEST_DB") != "1"
    ):
        pytest.fail("Expected an explicitly disposable local qualification database")
    engine = create_async_engine(url.set(drivername="postgresql+asyncpg"))
    try:
        async with AsyncSession(engine) as db:
            try:
                yield db
            finally:
                await db.rollback()
    finally:
        await engine.dispose()


def document(pid, at, kind="LAB_REPORT"):
    return DocumentReference(
        patient_id=pid, id=uuid.uuid4(), document_type=kind,
        uploaded_at=at, storage_ref="synthetic-private-location",
    )


async def collect(handler, key, size=20, **kwargs):
    rows = []
    cursor = None
    seen = set()
    for _ in range(120):
        response = Response()
        result = await handler(response=response, cursor=cursor, limit=size, **kwargs)
        assert "no-store" in response.headers["Cache-Control"]
        assert "synthetic-private-location" not in str(result)
        assert "_stream" not in str(result)
        assert len(result[key]) <= min(size, 50)
        rows.extend(result[key])
        cursor = result["next_cursor"]
        if cursor is None:
            return rows
        assert len(result[key]) == min(size, 50)
        assert cursor not in seen
        seen.add(cursor)
    pytest.fail("History never terminated")


@pytest.mark.parametrize("count", [0, 1, 20, 21, 40, 41, 100])
@pytest.mark.parametrize("tied", [False, True])
async def test_reports_and_categories_reach_every_record(history_db, count, tied):
    pid = uuid.uuid4()
    docs = [
        document(pid, AT if tied else AT + timedelta(seconds=i))
        for i in range(count)
    ]
    history_db.add_all([*docs, document(uuid.uuid4(), AT + timedelta(days=1))])
    await history_db.flush()
    expected = [
        str(d.id) for d in sorted(docs, key=lambda d: (d.uploaded_at, d.id), reverse=True)
    ]
    args = dict(db=history_db, patient_id=str(pid))
    reports = await collect(records.get_my_reports, "reports", **args)
    category = await collect(
        records.get_my_records_by_category, "records", category="documents", **args
    )
    assert [d["report_id"] for d in reports] == expected
    assert [d["record_id"] for d in category] == expected
    assert all(d["source"] == "unknown" for d in reports)


async def test_mixed_prescriptions_have_one_global_cursor(history_db):
    pid = uuid.uuid4()
    meds = [
        Medication(id=uuid.uuid4(), patient_id=pid, name="Synthetic",
                   strength="fixture", frequency="fixture", prescribed_at=AT)
        for _ in range(19)
    ]
    docs = [document(pid, AT, "PRESCRIPTION") for _ in range(32)]
    history_db.add_all([*meds, *docs, document(uuid.uuid4(), AT, "PRESCRIPTION")])
    await history_db.flush()
    args = dict(db=history_db, patient_id=str(pid))
    mixed = await collect(records.get_my_prescriptions, "prescriptions", size=7, **args)
    assert [m["prescription_id"] for m in mixed] == sorted(
        [str(row.id) for row in meds + docs], reverse=True
    )
    typed = await collect(
        records.get_my_prescriptions, "prescriptions", include_external=False, **args
    )
    assert [m["prescription_id"] for m in typed] == sorted(
        [str(m.id) for m in meds], reverse=True
    )


async def test_patient_and_provider_timeline_share_exact_boundaries(history_db):
    pid = uuid.uuid4()
    vitals = [
        Vitals(id=uuid.uuid4(), patient_id=pid, type="HR", value="72",
               unit="bpm", recorded_at=AT, source="manual")
        for _ in range(41)
    ]
    markers = [
        TimelineEvent(patient_id=pid, event_type="VITALS", event_ref_id=v.id,
                      occurred_at=AT + timedelta(days=1), summary="linked marker")
        for v in vitals
    ]
    other = TimelineEvent(
        id=uuid.uuid4(), patient_id=pid, event_type="VITALS",
        occurred_at=AT, summary="independent event",
    )
    history_db.add_all([*vitals, *markers, other, document(uuid.uuid4(), AT)])
    await history_db.flush()
    expected = sorted([str(row.id) for row in [*vitals, other]], reverse=True)
    patient = await collect(
        records.get_my_timeline, "events", patient_id=str(pid), db=history_db
    )
    doctor = await collect(
        records.get_patient_timeline, "events", id=str(pid), page_cursor=None, db=history_db
    )
    for rows in (patient, doctor):
        assert [e["event_id"] for e in rows] == expected
    assert all(e["record_id"] is None for e in doctor)
    assert sum(e["summary"] == "independent event" for e in doctor) == 1


async def test_filter_runs_before_limit_and_ties_cross_tables(history_db):
    pid = uuid.uuid4()
    older = document(pid, AT, "LAB_REPORT")
    twin = TimelineEvent(
        id=older.id, patient_id=pid, event_type="ALLERGY", occurred_at=AT,
        summary="independent cross-table UUID",
    )
    newer = [document(pid, AT + timedelta(days=1), "PRESCRIPTION") for _ in range(55)]
    history_db.add_all([older, twin, *newer])
    await history_db.flush()
    args = dict(patient_id=str(pid), db=history_db)
    labs = await collect(records.get_my_timeline, "events", category="labs", **args)
    assert [e["event_id"] for e in labs] == [str(older.id)]
    rows = await collect(records.get_my_timeline, "events", size=1, **args)
    assert len(rows) == 57
    assert [e["event_type"] for e in rows[-2:]] == ["ALLERGY", "DOCUMENT"]


async def test_doctor_cursor_header_matches_query_and_rejects_conflicts(history_db):
    pid = uuid.uuid4()
    history_db.add_all([document(pid, AT), document(pid, AT)])
    await history_db.flush()

    async def read(header=None, query=None):
        return await records.get_patient_timeline(
            id=str(pid), response=Response(), db=history_db,
            limit=1, cursor=query, page_cursor=header,
        )

    first = await read()
    cursor = first["next_cursor"]
    assert cursor
    older = await read(header=cursor)
    assert older == await read(query=cursor)
    assert older["next_cursor"] is None
    assert older["events"][0]["event_id"] != first["events"][0]["event_id"]
    with pytest.raises(HTTPException) as conflict:
        await read(header=cursor, query="different")
    assert conflict.value.status_code == 422


@pytest.mark.parametrize("count", [0, 11, 21])
async def test_summary_allergy_completeness_and_medication_history(history_db, count):
    pid, other = uuid.uuid4(), uuid.uuid4()
    allergies = [
        Allergy(patient_id=pid, allergen=f"Fixture {i:02}", severity="mild")
        for i in range(count)
    ]
    if allergies:
        allergies[-1].severity = "severe"
    meds = [
        Medication(patient_id=pid, name=f"History {i}", strength="fixture",
                   frequency="fixture", prescribed_at=AT + timedelta(days=i))
        for i in range(count)
    ]
    history_db.add_all([
        *allergies, *meds,
        Allergy(patient_id=other, allergen="Unrelated", severity="severe"),
        Medication(patient_id=other, name="Unrelated", strength="fixture",
                   frequency="fixture", prescribed_at=AT + timedelta(days=100)),
    ])
    await history_db.flush()
    patient = await records.get_my_summary(
        response=Response(), patient_id=str(pid), db=history_db
    )
    response = Response()
    doctor = (await records.get_patient_summary(
        id=str(pid), response=response, capability=None, db=history_db
    ))["clinical_summary"]
    assert "no-store" in response.headers["Cache-Control"]
    assert [a["allergen"] for a in patient["allergy_highlights"]] == [
        a.allergen for a in allergies
    ]
    assert doctor["allergies"] == [f"{a.allergen} ({a.severity})" for a in allergies]
    assert patient["counts"]["allergies"] == patient["counts"]["medications"] == count
    assert doctor["current_medications"] == []
    for summary in (doctor, patient):
        assert summary["active_medications"] == []
        assert summary["active_medication_status"] == "unknown"
        assert summary["medication_history_has_more"] == (count > 10)
        assert [m["name"] for m in summary["medication_history"]] == [
            m.name for m in reversed(meds[-10:])
        ]
        assert all(m["use_status"] == "unknown" for m in summary["medication_history"])

    emergency = await build_emergency_summary(
        pid, [ClinicalCategory.ACTIVE_MEDICATIONS], history_db
    )
    assert set(emergency.categories) == {"active_medications"}
    category = emergency.categories["active_medications"]
    assert category["items"] == [] and category["available"] is False
    assert category["verification_state"] == "unknown"
    assert "History" not in str(category)
    restricted = await build_emergency_summary(pid, [ClinicalCategory.ALLERGIES], history_db)
    assert set(restricted.categories) == {"allergies"}
    assert [a["allergen"] for a in restricted.categories["allergies"]["items"]] == [
        a.allergen for a in allergies
    ]
