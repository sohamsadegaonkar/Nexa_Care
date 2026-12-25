"""Legacy disposition replay against disposable PostgreSQL and Redis."""

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import text, update

from app.api.v2 import pipeline_routes as routes
from app.models.pipeline import (
    DocumentStorage,
    ExtractionFailureQuarantineRecord,
    ExtractionJob,
)
from app.models.provider import ProviderHospitalAffiliation
from app.security.document_processing_policy import (
    DOCUMENT_PROCESSING_PURPOSE,
    DOCUMENT_PROCESSING_SCOPE,
)
from app.security.erasure_registry import ErasureRegistryUnavailable, create_tombstone
from app.services import failure_quarantine as quarantine
from app.services.approved_access_capability import (
    ApprovedAccessStoreUnavailable,
    invalidate_request,
    issue_from_approved_request,
)
from tests.helpers.provider_source import PDF, PDF_HASH
from tests.helpers.qualification_infra import (
    create_disposable_database,
    drop_disposable_database,
    migrate_database_to_head,
    seed_qualification_provider_trust,
)
from tests.integration.test_scenario_15_failure_quarantine_postgres import (
    _required_env,
    _review_request,
    _reviewer,
    local_scenario_15_services,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.postgres,
    pytest.mark.redis,
    pytest.mark.asyncio,
]
services = local_scenario_15_services


@pytest.fixture(scope="module", autouse=True)
def _replay_database():
    # Real concurrent commits must not fill the shared qualification outbox.
    base_url, _, _ = _required_env()
    name = f"nexa_qual_replay_{uuid.uuid4().hex}"
    url = asyncio.run(create_disposable_database(name, base_url))
    try:
        migrate_database_to_head(url, target_head="head")
        with pytest.MonkeyPatch.context() as env:
            env.setenv("TEST_DATABASE_URL", url)
            yield
    finally:
        asyncio.run(drop_disposable_database(name, base_url))


@pytest_asyncio.fixture
async def review(services, monkeypatch):
    factory, redis, _ = services
    monkeypatch.setattr(
        "app.services.provider_auth_service.get_redis_client", lambda: redis
    )
    tenant, patient, document, request_id = (uuid.uuid4() for _ in range(4))
    reviewer = _reviewer(tenant)
    now = datetime.now(timezone.utc)
    grant = {
        "request_id": str(request_id),
        "provider_id": reviewer.actor_uid,
        "hospital_id": str(tenant),
        "patient_id": str(patient),
        "status": "approved",
        "access_expires_at": (now + timedelta(minutes=20)).isoformat(),
        "purpose": DOCUMENT_PROCESSING_PURPOSE,
        "scope": DOCUMENT_PROCESSING_SCOPE,
    }
    async with factory.begin() as db:
        trust = await seed_qualification_provider_trust(
            db,
            provider_id=reviewer.provider.provider_id,
            hospital_id=tenant,
            facility_code=f"FQR-{tenant.hex[:10]}",
            issue_session=True,
            now=now,
        )
        await db.execute(
            text("INSERT INTO public.patients (patient_uuid) VALUES (:id)"),
            {"id": patient},
        )
        db.add(
            DocumentStorage(
                id=document,
                patient_id=patient,
                tenant_id=tenant,
                storage_ref=f"synthetic-{document}",
                content_type="application/pdf",
                size=len(PDF),
                content_hash=PDF_HASH,
                consent_session_id=str(request_id),
                uploaded_at=now,
            )
        )
        job = ExtractionJob(
            id=uuid.uuid4(),
            patient_id=patient,
            tenant_id=tenant,
            document_id=document,
            authorization_provider_id=reviewer.actor_uid,
            consent_request_id=str(request_id),
            document_type="application/pdf",
            status="quarantined",
            retryable=False,
            attempt_count=3,
            version=1,
            created_at=now,
        )
        db.add(job)
        await db.flush()
        case = await quarantine.create_retry_exhausted_quarantine(
            db, job=job, occurred_at=now
        )
        case.status, case.version, case.escalated_at = "ESCALATED", 2, now

    payload = routes.FailureQuarantineDispositionRequest(
        disposition="RETAIN_SOURCE_NO_CLINICAL_COMMIT",
        expected_version=2,
        idempotency_key=f"replay-{uuid.uuid4().hex}",
    )

    async def submit(
        *, provider=reviewer, headers=trust["headers"], decision=payload, db=None
    ):
        if db is None:
            async with factory() as session:
                return await submit(
                    provider=provider, headers=headers, decision=decision, db=session
                )
        return await routes.apply_failure_quarantine_terminal_disposition(
            request=_review_request(headers),
            provider=provider,
            db=db,
            case_id=str(case.id),
            payload=decision,
            x_consent_token=None,
        )

    try:
        await redis.set(f"consent_request:{request_id}", json.dumps(grant), ex=1200)
        await issue_from_approved_request(request_data=grant)
        yield SimpleNamespace(
            submit=submit,
            factory=factory,
            redis=redis,
            case=case,
            job=job,
            trust=trust,
            grant=grant,
            payload=payload,
        )
    finally:
        await invalidate_request(str(request_id))
        await redis.delete(
            f"consent_request:{request_id}", f"provider_session:{trust['token']}"
        )


async def _assert_single_disposition(review, original):
    async with review.factory() as db:
        row = await db.get(ExtractionFailureQuarantineRecord, review.case.id)
        assert row.status == "DISPOSED" and row.version == 3
        assert row.disposed_at == original["disposed_at"]
        assert row.disposition == review.payload.disposition
        assert row.disposed_by_provider_id == review.trust["provider_id"]
        assert (
            await db.scalar(
                text(
                    "SELECT count(*) FROM public.audit_outbox WHERE tenant_id = :tenant "
                    "AND patient_id = :patient AND event_type = 'EXTRACTION_FAILURE_QUARANTINE_DISPOSITION_APPLIED'"
                ),
                {"tenant": str(row.tenant_id), "patient": str(row.patient_id)},
            )
            == 1
        )


async def test_concurrent_authorized_replays_do_not_repeat_the_decision(review):
    first, second = await asyncio.gather(review.submit(), review.submit())
    assert first == second == await review.submit()
    changed = review.payload.model_copy(
        update={"disposition": "REJECT_PROCESSING_RETAIN_AUDIT"}
    )
    with pytest.raises(HTTPException) as error:
        await review.submit(decision=changed)
    assert error.value.status_code == 409
    assert error.value.detail == {
        "error_code": "FAILURE_QUARANTINE_IDEMPOTENCY_KEY_REUSED"
    }
    await _assert_single_disposition(review, first)


@pytest.mark.parametrize(
    ("change", "status", "code"),
    [
        ("logout", 401, "CLINICAL_SESSION_REQUIRED"),
        ("role", 403, "FAILURE_QUARANTINE_CLINICAL_REVIEWER_REQUIRED"),
        ("job_owner", 403, "FAILURE_QUARANTINE_ACCESS_DENIED"),
        ("consent", 403, "FAILURE_QUARANTINE_CONSENT_INACTIVE"),
        ("erased", 403, "FAILURE_QUARANTINE_ERASURE_ACCESS_BLOCKED"),
        ("grant_outage", 503, "FAILURE_QUARANTINE_CONSENT_UNAVAILABLE"),
        ("registry_outage", 503, "FAILURE_QUARANTINE_ERASURE_REGISTRY_UNAVAILABLE"),
    ],
)
async def test_replay_checks_live_access_even_with_cached_rows(
    review, change, status, code, monkeypatch
):
    first = await review.submit()
    async with review.factory() as db:
        # Retain identity-map entries loaded at admission while another transaction revokes access.
        job = await db.get(ExtractionJob, review.job.id)
        affiliation = await db.get(
            ProviderHospitalAffiliation, review.trust["affiliation_id"]
        )
        async with review.factory.begin() as writer:
            if change == "logout":
                await review.redis.delete(f"provider_session:{review.trust['token']}")
            elif change == "role":
                await writer.execute(
                    update(ProviderHospitalAffiliation)
                    .where(ProviderHospitalAffiliation.id == affiliation.id)
                    .values(roles=["clinician"])
                )
            elif change == "job_owner":
                await writer.execute(
                    update(ExtractionJob)
                    .where(ExtractionJob.id == job.id)
                    .values(authorization_provider_id=str(uuid.uuid4()))
                )
            elif change == "consent":
                await invalidate_request(review.grant["request_id"])
            elif change == "erased":
                await create_tombstone(
                    writer,
                    patient_ref=str(job.patient_id),
                    tenant_id=str(job.tenant_id),
                    wrapping_key_type="patient",
                )
            elif change == "grant_outage":
                monkeypatch.setattr(
                    quarantine,
                    "validate_live_document_processing_request",
                    AsyncMock(side_effect=ApprovedAccessStoreUnavailable()),
                )
            elif change == "registry_outage":
                monkeypatch.setattr(
                    quarantine,
                    "check_erasure_registry",
                    AsyncMock(side_effect=ErasureRegistryUnavailable()),
                )
        with pytest.raises(HTTPException) as error:
            await review.submit(db=db)
        assert error.value.status_code == status
        assert error.value.detail == {"error_code": code}
    await _assert_single_disposition(review, first)


async def test_new_authorized_job_owner_cannot_replay_original_reviewer_decision(
    review,
):
    first = await review.submit()
    # Start at a separate facility, then transfer the reviewer and grant to
    # the original tenant. Only the identity on the disposition stays fixed.
    other = _reviewer(review.case.tenant_id)
    async with review.factory.begin() as db:
        trust = await seed_qualification_provider_trust(
            db,
            provider_id=other.provider.provider_id,
            hospital_id=uuid.uuid4(),
            issue_session=True,
        )
        await db.execute(
            update(ProviderHospitalAffiliation)
            .where(ProviderHospitalAffiliation.id == trust["affiliation_id"])
            .values(hospital_id=other.hospital_id)
        )
        trust["headers"]["X-Hospital-Id"] = str(other.hospital_id)
        grant = dict(
            review.grant, provider_id=other.actor_uid, request_id=str(uuid.uuid4())
        )
        await db.execute(
            update(ExtractionJob)
            .where(ExtractionJob.id == review.job.id)
            .values(
                authorization_provider_id=other.actor_uid,
                consent_request_id=grant["request_id"],
            )
        )
    try:
        await review.redis.set(
            f"consent_request:{grant['request_id']}", json.dumps(grant), ex=1200
        )
        await issue_from_approved_request(request_data=grant)
        with pytest.raises(HTTPException) as error:
            await review.submit(provider=other, headers=trust["headers"])
        assert error.value.status_code == 403
        assert error.value.detail == {"error_code": "FAILURE_QUARANTINE_ACCESS_DENIED"}
        await _assert_single_disposition(review, first)
    finally:
        await invalidate_request(grant["request_id"])
        await review.redis.delete(
            f"consent_request:{grant['request_id']}",
            f"provider_session:{trust['token']}",
        )


async def test_session_revoked_while_replay_is_blocked_by_job_lock(review):
    first = await review.submit()
    async with review.factory() as waiter, review.factory() as holder:
        pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
        await holder.get(ExtractionJob, review.job.id, with_for_update=True)
        replay = asyncio.create_task(review.submit(db=waiter))
        try:
            async with asyncio.timeout(5):
                while not await holder.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                    {"pid": pid},
                ):
                    assert not replay.done()
                    await asyncio.sleep(0.01)
            await review.redis.delete(f"provider_session:{review.trust['token']}")
        finally:
            await holder.rollback()
            (result,) = await asyncio.gather(replay, return_exceptions=True)
    assert isinstance(result, HTTPException)
    assert result.status_code == 401
    assert result.detail == {"error_code": "CLINICAL_SESSION_REQUIRED"}
    await _assert_single_disposition(review, first)


async def test_revocation_takes_precedence_over_key_conflicts(review):
    first = await review.submit()
    await invalidate_request(review.grant["request_id"])
    for change in ({"idempotency_key": "different-key"}, {"expected_version": 3}):
        with pytest.raises(HTTPException) as error:
            await review.submit(decision=review.payload.model_copy(update=change))
        assert error.value.status_code == 403
        assert error.value.detail == {
            "error_code": "FAILURE_QUARANTINE_CONSENT_INACTIVE"
        }
    await _assert_single_disposition(review, first)


async def test_other_tenant_cannot_discover_disposed_case(review):
    first = await review.submit()
    with pytest.raises(HTTPException) as error:
        await review.submit(provider=_reviewer(uuid.uuid4()))
    assert error.value.status_code == 404
    assert error.value.detail == {"error_code": "FAILURE_QUARANTINE_NOT_FOUND"}
    await _assert_single_disposition(review, first)


@pytest.mark.parametrize("lock", ["job", "audit"])
async def test_original_grant_revoked_during_replay_lock(review, lock):
    original = await review.submit()
    async with review.factory() as waiter, review.factory() as holder:
        pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
        if lock == "job":
            await holder.get(ExtractionJob, review.job.id, with_for_update=True)
        else:
            assert await holder.scalar(
                text("""SELECT id FROM public.audit_outbox
                        WHERE tenant_id=:tenant AND idempotency_key=:key FOR UPDATE"""),
                {
                    "tenant": str(review.job.tenant_id),
                    "key": f"failure-quarantine-disposed:{review.case.id}:3",
                },
            )
        replay = asyncio.create_task(review.submit(db=waiter))
        try:
            async with asyncio.timeout(10):
                while not await holder.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                    {"pid": pid},
                ):
                    assert not replay.done()
                    await asyncio.sleep(0.01)
            await invalidate_request(review.grant["request_id"])
        finally:
            await holder.rollback()
            (result,) = await asyncio.gather(replay, return_exceptions=True)
    assert isinstance(result, HTTPException)
    assert result.status_code == 403
    assert result.detail == {"error_code": "FAILURE_QUARANTINE_CONSENT_INACTIVE"}
    await _assert_single_disposition(review, original)


@pytest.mark.parametrize("replay", [False, True])
async def test_disposition_requires_matching_live_audit(review, monkeypatch, replay):
    original = await review.submit() if replay else None
    if replay:
        async with review.factory.begin() as db:
            result = await db.execute(
                text("""UPDATE public.audit_outbox SET status='dead_letter'
                        WHERE tenant_id=:tenant AND idempotency_key=:key"""),
                {
                    "tenant": str(review.job.tenant_id),
                    "key": f"failure-quarantine-disposed:{review.case.id}:3",
                },
            )
            assert result.rowcount == 1
    else:
        monkeypatch.setattr(quarantine, "enqueue_audit_event", AsyncMock())
    with pytest.raises(HTTPException) as error:
        await review.submit()
    assert error.value.status_code == 503
    assert error.value.detail == {"error_code": "FAILURE_QUARANTINE_AUDIT_UNAVAILABLE"}
    if replay:
        await _assert_single_disposition(review, original)
    else:
        async with review.factory() as db:
            row = await db.get(ExtractionFailureQuarantineRecord, review.case.id)
            assert (row.status, row.version, row.disposition) == ("ESCALATED", 2, None)
            assert not await db.scalar(
                text("""SELECT count(*) FROM public.audit_outbox
                        WHERE tenant_id=:tenant AND idempotency_key=:key"""),
                {
                    "tenant": str(review.job.tenant_id),
                    "key": f"failure-quarantine-disposed:{review.case.id}:3",
                },
            )
