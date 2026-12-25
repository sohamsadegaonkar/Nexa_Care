"""Real PostgreSQL transactions, synthetic authority and local encrypted objects."""

import asyncio
import hashlib
import base64
import io
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from fastapi import BackgroundTasks, HTTPException, Request, UploadFile
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import Headers

from app.ai.extractor import DemoExtractionProvider, ProviderTimeoutError
from app.api.v2 import pipeline_routes as routes
from app.core.config import DocumentStorageConfig
from app.core.document_processing_gate import (
    DelegatedClinicalTrustError,
    DelegatedClinicalTrustQuarantineUnavailable,
    quarantine_delegated_clinical_trust_denial,
)
from app.models.provider import HospitalRegistry
from app.models.pipeline import (
    DocumentStorage,
    ExtractionJob,
    ExtractionFailureQuarantineRecord,
    ExtractionProviderJobRecord,
    ExtractionCandidateRecord,
)
from app.security.patient_source_malware_scanner import MalwareScanOutcome
from app.services import pipeline_orchestrator as pipeline
from app.services import provider_ingestion_worker as worker
from app.services.document_storage import LocalEncryptedDocumentStorage
from app.services.provider_job_lifecycle import (
    create_provider_attempt,
    begin_provider_submission,
    bind_submitted_provider_job,
    mark_provider_failed,
    transition_provider_attempt,
)
from tests.helpers.provider_source import (
    PDF,
    SyntheticScanner,
    scanner_patch,
    synthetic_pdf,
)

pytestmark = [pytest.mark.postgres, pytest.mark.integration]


@pytest_asyncio.fixture
async def flow(tmp_path, monkeypatch):
    url = os.getenv("TEST_DATABASE_URL")
    if not url or os.getenv("NEXA_ALLOW_DISPOSABLE_TEST_DB") != "1":
        pytest.skip("Explicit disposable PostgreSQL required")
    assert urlsplit(url).hostname in {"127.0.0.1", "localhost"}
    assert urlsplit(url).path.startswith("/nexa_qual_")
    engine = create_async_engine(
        url.replace("postgresql://", "postgresql+asyncpg://", 1)
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    tenant, patient, actor = uuid.uuid4(), uuid.uuid4(), str(uuid.uuid4())
    async with factory() as db:
        db.add(
            HospitalRegistry(
                id=tenant,
                facility_code=f"N2-{tenant.hex[:12]}",
                legal_name="Synthetic",
                display_name="Synthetic",
                country_code="IN",
                is_active=True,
            )
        )
        await db.execute(
            text("INSERT INTO public.patients (patient_uuid) VALUES (:id)"),
            {"id": patient},
        )
        await db.commit()
    provider = SimpleNamespace(
        actor_uid=actor,
        hospital_id=tenant,
        hospital=SimpleNamespace(hospital_id=tenant),
    )
    consent = SimpleNamespace(request_id=str(uuid.uuid4()), patient_id=str(patient))
    storage = LocalEncryptedDocumentStorage(
        DocumentStorageConfig(
            provider="local",
            environment="test",
            local_root=tmp_path,
            encryption_key=base64.urlsafe_b64encode(b"s" * 32).decode(),
        )
    )
    now = datetime.now(timezone.utc)
    assurance = SimpleNamespace(
        initiated_at=now,
        mfa_verified_at=now,
        authentication_method=SimpleNamespace(value="PROVIDER_SESSION"),
        assurance_policy_version="clinical-contact-email-and-phone/v1",
    )
    monkeypatch.setattr(
        routes,
        "capture_clinical_initiation_assurance",
        AsyncMock(return_value=assurance),
    )
    monkeypatch.setattr(
        routes, "enforce_current_clinical_capability", AsyncMock(return_value=provider)
    )
    monkeypatch.setattr(
        routes, "authorize_document_processing", AsyncMock(return_value=consent)
    )
    monkeypatch.setattr(routes, "get_document_storage", lambda: storage)
    monkeypatch.setattr(pipeline, "get_document_storage", lambda: storage)
    trust = AsyncMock(return_value=None)
    monkeypatch.setattr(pipeline, "recheck_delegated_document_processing_trust", trust)
    extractor = DemoExtractionProvider()
    extractor.extract_bytes = AsyncMock(side_effect=ProviderTimeoutError("synthetic"))
    monkeypatch.setattr(
        pipeline, "get_medical_document_extractor", lambda config: extractor
    )
    monkeypatch.setattr(
        pipeline,
        "get_document_extraction_config",
        lambda: SimpleNamespace(
            provider="demo",
            job_max_attempts=3,
        ),
    )
    # Narrow the real SKIP LOCKED query to rows belonging to this fixture.
    due = worker.due_jobs
    monkeypatch.setattr(
        worker, "due_jobs", lambda: due().where(ExtractionJob.tenant_id == tenant)
    )

    async def upload(key="synthetic-upload-key", data=PDF, *, commit_outcome=None):
        async with factory() as db:
            if commit_outcome is not None:
                commit = db.commit

                async def uncertain():
                    if commit_outcome == "committed":
                        await commit()
                    raise ConnectionError

                db.commit = uncertain
            # Intentionally discard BackgroundTasks to simulate death after 202.
            return await routes.upload_pipeline_document(
                request=Request({"type": "http", "method": "POST", "path": "/"}),
                background_tasks=BackgroundTasks(),
                patient_id=patient,
                file=UploadFile(
                    file=io.BytesIO(data),
                    filename="synthetic.pdf",
                    headers=Headers({"content-type": "application/pdf"}),
                ),
                source_system="test",
                related_document_id=None,
                source_relation_type=None,
                provider=provider,
                x_consent_token="synthetic",
                idempotency_key=key,
                db=db,
            )

    async def read(job_id):
        async with factory() as db:
            return await routes.get_extraction_job_document(
                request=Request({"type": "http", "method": "GET", "path": "/"}),
                job_id=job_id,
                provider=provider,
                x_consent_token="synthetic",
                db=db,
            )

    async def counts():
        async with factory() as db:
            return tuple(
                (
                    await db.execute(
                        text("""
                SELECT (SELECT count(*) FROM document_storage WHERE tenant_id::text=:tenant),
                       (SELECT count(*) FROM extraction_jobs WHERE tenant_id::text=:tenant),
                       (SELECT count(*) FROM mutation_idempotency WHERE tenant_id=:tenant AND operation='provider.upload.v1'),
                       (SELECT count(*) FROM audit_outbox WHERE tenant_id=:tenant AND event_type='DOCUMENT_UPLOADED')
            """),
                        {"tenant": str(tenant)},
                    )
                ).one()
            )

    scanner = SyntheticScanner()
    try:
        with scanner_patch(scanner):
            yield SimpleNamespace(
                factory=factory,
                tenant=tenant,
                patient=patient,
                upload=upload,
                counts=counts,
                scanner=scanner,
                ocr=extractor.extract_bytes,
                read=read,
                trust=trust,
                storage=storage,
                objects=lambda: list(tmp_path.rglob("*.bin")),
            )
    finally:
        # Synthetic outbox entries must not affect another suite's replay proof.
        async with factory.begin() as db:
            await db.execute(
                text("DELETE FROM public.audit_outbox WHERE tenant_id = :tenant"),
                {"tenant": str(tenant)},
            )
        await engine.dispose()


async def test_concurrent_dupes_replay_and_crash_before_dispatch(flow):
    a, b = await asyncio.gather(flow.upload(), flow.upload())
    assert a["job_id"] == b["job_id"] and a["duplicate"] != b["duplicate"]
    assert (await flow.upload("second-key"))["job_id"] == a["job_id"]
    with pytest.raises(HTTPException) as conflict:
        await flow.upload("second-key", synthetic_pdf("changed"))
    assert conflict.value.status_code == 409
    assert await flow.counts() == (1, 1, 2, 1)
    assert len(flow.objects()) == 1 and PDF not in flow.objects()[0].read_bytes()
    async with flow.factory() as one, flow.factory() as two:
        assert await one.scalar(worker.due_jobs()) is not None
        assert await two.scalar(worker.due_jobs()) is None
        await one.rollback()
        assert await worker.recover_one(two)
        assert not await worker.recover_one(one)  # backoff
    assert flow.ocr.await_count == 1
    assert flow.ocr.await_args.args[0] == PDF


async def test_failed_upload_audit_rolls_back_and_deletes_only_new_object(
    flow, monkeypatch
):
    await flow.upload()
    original = flow.objects()
    monkeypatch.setattr(
        routes, "enqueue_audit_event", AsyncMock(side_effect=RuntimeError("synthetic"))
    )
    with pytest.raises(HTTPException) as failure:
        await flow.upload("different-key", synthetic_pdf("different"))
    assert failure.value.status_code == 503
    assert await flow.counts() == (1, 1, 1, 1)
    assert flow.objects() == original


async def test_lost_commit_ack_preserves_durable_object(flow):
    with pytest.raises(HTTPException):
        await flow.upload(commit_outcome="committed")
    assert (await flow.upload())["duplicate"]
    assert len(flow.objects()) == 1
    assert await flow.counts() == (1, 1, 1, 1)


async def test_unconfirmed_rollback_removes_orphan_and_allows_retry(flow):
    with pytest.raises(HTTPException) as failure:
        await flow.upload(commit_outcome="rolled_back")
    assert failure.value.status_code == 503
    assert not flow.objects()
    assert await flow.counts() == (0, 0, 0, 0)
    assert not (await flow.upload())["duplicate"]
    assert len(flow.objects()) == 1
    assert await flow.counts() == (1, 1, 1, 1)


@pytest.mark.parametrize("late_error", [False, True])
async def test_reclaimed_attempt_fences_both_return_and_error(flow, late_error):
    job_id = uuid.UUID((await flow.upload())["job_id"])
    entered, resume = asyncio.Event(), asyncio.Event()

    async def paused(*args, **kwargs):
        entered.set()
        await resume.wait()
        if late_error:
            raise ProviderTimeoutError("late")
        return object()  # must never reach result interpretation

    flow.ocr.side_effect = paused
    async with flow.factory() as one, flow.factory() as two:
        first = asyncio.create_task(pipeline.process_extraction_job(str(job_id), one))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert not await worker.recover_one(two)
            job = await two.get(ExtractionJob, job_id)
            job.processing_started_at -= worker.LEASE + timedelta(seconds=1)
            await two.commit()
            flow.ocr.side_effect = ProviderTimeoutError("second")
            assert await worker.recover_one(two)
        finally:
            resume.set()
        assert (await first)["status"] == "lease_lost"
        await two.refresh(job)
        assert (job.attempt_count, job.status) == (2, "extraction_failed_retryable")
        assert job.error_code == "EXTRACTION_PROVIDER_TIMEOUT"
        assert (
            await two.scalar(
                select(func.count())
                .select_from(ExtractionCandidateRecord)
                .where(ExtractionCandidateRecord.job_id == job_id)
            )
            == 0
        )


async def test_expired_last_attempt_goes_to_single_failure_case(flow):
    job_id = uuid.UUID((await flow.upload())["job_id"])
    async with flow.factory() as db:
        job = await db.get(ExtractionJob, job_id)
        job.status = "extracting"
        job.attempt_count = 3
        job.processing_started_at = datetime.now(timezone.utc) - 2 * worker.LEASE
        await db.commit()
        assert await worker.recover_one(db)
        assert not await worker.recover_one(db)
        assert job.status == "quarantined"
        assert (
            await db.scalar(
                select(func.count())
                .select_from(ExtractionFailureQuarantineRecord)
                .where(ExtractionFailureQuarantineRecord.job_id == job_id)
            )
            == 1
        )
    flow.ocr.assert_not_awaited()


@pytest.mark.parametrize("state", ["SUBMITTED", "SUBMITTING", "FAILED_TERMINAL"])
async def test_active_provider_is_never_resubmitted_as_new_work(flow, state):
    job_id = uuid.UUID((await flow.upload())["job_id"])
    async with flow.factory() as db:
        job = await db.get(ExtractionJob, job_id)
        job.status = "extracting"
        job.attempt_count = 1
        job.processing_started_at = datetime.now(timezone.utc) - 2 * worker.LEASE
        await db.flush()
        row = await create_provider_attempt(
            db,
            job_id=job.id,
            tenant_id=job.tenant_id,
            patient_id=job.patient_id,
            source_document_id=job.document_id,
            job_attempt_number=1,
            provider_adapter="aws_textract",
            provider_contract_version="test",
            provider_model_version=None,
            client_request_token_digest=uuid.uuid4().hex * 2,
            provider_request_fingerprint="b" * 64,
            expected_page_count=2,
        )
        row = await begin_provider_submission(
            db,
            provider_attempt_id=row.id,
            expected_version=row.version,
            expected_page_count=2,
        )
        if state == "FAILED_TERMINAL":
            await mark_provider_failed(
                db,
                provider_attempt_id=row.id,
                expected_version=row.version,
                retryable=False,
            )
        if state == "SUBMITTED":
            await bind_submitted_provider_job(
                db,
                provider_attempt_id=row.id,
                expected_version=row.version,
                provider_job_id=uuid.uuid4().hex,
            )
        await db.commit()
        assert (await pipeline.process_extraction_job(str(job_id), db))["idempotent"]
        assert await worker.recover_one(db) is (state != "SUBMITTED")
        await db.refresh(row)
        assert row.status == ("LOCAL_WAIT_EXPIRED" if state == "SUBMITTING" else state)
        if state == "FAILED_TERMINAL":
            assert job.status == "quarantined"
            assert job.error_code == "ASYNC_FAILED_TERMINAL" and not job.retryable
            assert not await worker.recover_one(db)
        assert job.attempt_count == 1
        assert (
            await db.scalar(
                select(func.count())
                .select_from(ExtractionProviderJobRecord)
                .where(ExtractionProviderJobRecord.job_id == job_id)
            )
            == 1
        )
    flow.ocr.assert_not_awaited()


@pytest.mark.parametrize("committed", [False, True])
async def test_ambiguous_provider_binding_preserves_recovery(
    flow, monkeypatch, committed
):
    job_id = uuid.UUID((await flow.upload())["job_id"])
    config = SimpleNamespace(
        provider="aws_textract", job_max_attempts=3, async_multipage_enabled=True
    )
    staging = SimpleNamespace(
        provider="s3",
        s3_bucket="synthetic",
        s3_region="ap-south-1",
        s3_kms_key_id="alias/synthetic",
    )
    monkeypatch.setattr(pipeline, "get_document_extraction_config", lambda: config)
    monkeypatch.setattr(pipeline, "get_document_storage_config", lambda: staging)
    monkeypatch.setattr(pipeline, "async_multipage_eligible", lambda **kw: True)

    async def prepare(db, *, before_source_retrieval, **ids):
        await before_source_retrieval()
        return SimpleNamespace(
            **ids,
            page_count=2,
            content_hash=hashlib.sha256(PDF).hexdigest(),
            bucket="synthetic",
            key="synthetic/source.pdf",
            version_id="synthetic-version",
            etag=None,
        )

    async def stage(prepared, *, before_write, write_id):
        assert len(write_id) == 32
        await before_write()
        return prepared

    stager = SimpleNamespace(s3=object(), prepare_for_graph=prepare, stage=stage)
    provider = SimpleNamespace(
        start=AsyncMock(return_value=SimpleNamespace(provider_job_id=uuid.uuid4().hex))
    )
    monkeypatch.setattr(pipeline, "TextractSourceStager", lambda **kw: stager)
    monkeypatch.setattr(pipeline, "AsyncTextractProvider", lambda **kw: provider)
    async with flow.factory() as db:
        commit = db.commit

        async def uncertain():
            if provider.start.await_count == 0:
                return await commit()
            if committed:
                await commit()
            raise ConnectionError("synthetic lost provider binding acknowledgement")

        db.commit = uncertain
        assert (await pipeline.process_extraction_job(str(job_id), db))[
            "status"
        ] == "lease_lost"
    async with flow.factory() as db:
        job = await db.get(ExtractionJob, job_id)
        assert job.status == "extracting"
        job.processing_started_at -= 2 * worker.LEASE
        await db.commit()
        assert await worker.recover_one(db) is (not committed)
        row = await db.scalar(
            select(ExtractionProviderJobRecord).where(
                ExtractionProviderJobRecord.job_id == job_id
            )
        )
        assert row.status == ("SUBMITTED" if committed else "LOCAL_WAIT_EXPIRED")
        assert job.attempt_count == 1
        provider.start.assert_awaited_once()
        if not committed:
            row = await transition_provider_attempt(
                db,
                provider_attempt_id=row.id,
                expected_version=row.version,
                target_status="RECONCILING",
            )
            await db.commit()
            with pytest.raises(
                DelegatedClinicalTrustQuarantineUnavailable, match="SUPERSEDED"
            ):
                await quarantine_delegated_clinical_trust_denial(
                    db=db,
                    job_id=job_id,
                    error_code="SUPERSEDED_DENIAL",
                    expected_attempt=1,
                    reconciliation_claim=(row.id, row.version - 1),
                )
            await db.refresh(job)
            assert job.status == "extracting"


@pytest.mark.parametrize(
    "failure", ["malicious", "unavailable", "mismatch", "changed", "invalid"]
)
async def test_ocr_and_original_release_each_reject_unqualified_bytes(
    flow, failure, monkeypatch
):
    job_id = (await flow.upload())["job_id"]
    if failure == "changed":
        monkeypatch.setattr(
            flow.storage,
            "get_document_bytes",
            AsyncMock(return_value=synthetic_pdf("other")),
        )
    elif failure == "invalid":
        bad = b"%PDF-1.7\ntruncated"
        async with flow.factory() as db:
            job = await db.get(ExtractionJob, uuid.UUID(job_id))
            document = await db.get(DocumentStorage, job.document_id)
            document.content_hash = hashlib.sha256(bad).hexdigest()
            await db.commit()
        monkeypatch.setattr(
            flow.storage, "get_document_bytes", AsyncMock(return_value=bad)
        )
    elif failure == "mismatch":
        flow.scanner.mismatch = True
    else:
        flow.scanner.outcome = MalwareScanOutcome[failure.upper()]
    audit = AsyncMock()
    monkeypatch.setattr(routes, "append_audit_log_or_503", audit)
    with pytest.raises(HTTPException) as exc:
        await flow.read(job_id)
    assert exc.value.status_code == (
        503 if failure in {"unavailable", "mismatch"} else 422
    )
    audit.assert_not_awaited()
    async with flow.factory() as db:
        result = await pipeline.process_extraction_job(job_id, db)
    assert result["status"] == (
        "extraction_failed_retryable"
        if failure in {"unavailable", "mismatch"}
        else "quarantined"
    )
    flow.ocr.assert_not_awaited()


async def test_revocation_during_scan_prevents_both_operations(flow, monkeypatch):
    job_id = (await flow.upload())["job_id"]
    audit = AsyncMock()
    monkeypatch.setattr(routes, "append_audit_log_or_503", audit)
    real_scan = flow.scanner.scan

    async def revoke(*args, **kwargs):
        decision = await real_scan(*args, **kwargs)
        routes.enforce_current_clinical_capability.side_effect = HTTPException(403)
        flow.trust.side_effect = DelegatedClinicalTrustError("PROFESSIONAL_SUSPENDED")
        return decision

    monkeypatch.setattr(flow.scanner, "scan", revoke)
    with pytest.raises(HTTPException) as exc:
        await flow.read(job_id)
    assert exc.value.status_code == 403
    audit.assert_not_awaited()
    flow.trust.side_effect = None
    async with flow.factory() as db:
        assert (await pipeline.process_extraction_job(job_id, db))[
            "status"
        ] == "quarantined"
    flow.ocr.assert_not_awaited()


@pytest.mark.parametrize("failure", ["malicious", "unavailable", "mismatch", "invalid"])
async def test_upload_denies_before_storage_and_durable_acceptance(flow, failure):
    if failure == "mismatch":
        flow.scanner.mismatch = True
    elif failure != "invalid":
        flow.scanner.outcome = MalwareScanOutcome[failure.upper()]
    with pytest.raises(HTTPException) as denied:
        await flow.upload(data=b"%PDF-invalid" if failure == "invalid" else PDF)
    assert denied.value.status_code == (
        503 if failure in {"mismatch", "unavailable"} else 422
    )
    assert not flow.objects()
    assert await flow.counts() == (0, 0, 0, 0)


async def test_original_rechecks_erasure_and_requires_success_audit(flow, monkeypatch):
    from app.security.erasure_registry import _PatientErasedSignal

    job_id = (await flow.upload())["job_id"]
    audit = AsyncMock(side_effect=HTTPException(503))
    monkeypatch.setattr(routes, "append_audit_log_or_503", audit)
    with pytest.raises(HTTPException) as failure:
        await flow.read(job_id)
    assert failure.value.status_code == 503
    audit.assert_awaited_once()
    monkeypatch.setattr(
        routes,
        "check_erasure_registry",
        AsyncMock(side_effect=[None, _PatientErasedSignal(str(flow.patient))]),
    )
    with pytest.raises(HTTPException) as erased:
        await flow.read(job_id)
    assert erased.value.status_code == 410
    audit.assert_awaited_once()


@pytest.mark.parametrize(
    "change", ["lease", "consent", "digest", "late_denial", "rebound_denial"]
)
async def test_submit_checks_current_binding_after_slow_authorization(flow, change):
    job_id = uuid.UUID((await flow.upload())["job_id"])
    flow.scanner.calls.clear()
    changed = False

    async def authorize(**kwargs):
        nonlocal changed
        if not flow.scanner.calls or changed:
            return
        # Another transaction supersedes this authorization while it is in flight.
        async with flow.factory.begin() as other:
            job = await other.get(ExtractionJob, job_id)
            if change in {"lease", "late_denial"}:
                job.processing_started_at -= 2 * worker.LEASE
            elif change in {"consent", "rebound_denial"}:
                job.consent_request_id = str(uuid.uuid4())
            else:
                document = await other.get(DocumentStorage, job.document_id)
                document.content_hash = hashlib.sha256(synthetic_pdf("new")).hexdigest()
        changed = True
        if change in {"late_denial", "rebound_denial"}:
            raise DelegatedClinicalTrustError("PROFESSIONAL_SUSPENDED")

    flow.trust.side_effect = authorize
    async with flow.factory() as db:
        result = await pipeline.process_extraction_job(str(job_id), db)
    assert changed
    flow.ocr.assert_not_awaited()
    if change == "digest":
        assert result["status"] == "quarantined"
        assert result["error_code"] == "SOURCE_INTEGRITY_MISMATCH"
    else:
        assert result["status"] == "lease_lost"
        async with flow.factory() as db:
            job = await db.get(ExtractionJob, job_id)
            assert job.status == "extracting" and job.attempt_count == 1


@pytest.mark.parametrize(
    "change", ["none", "claim", "digest", "rebound_denial", "missing_stage"]
)
async def test_timeout_replay_fences_the_final_authorization(flow, monkeypatch, change):
    from app.services import textract_async_runtime as runtime
    from app.services.provider_job_lifecycle import ProviderReconciliationClaim
    from tests.ai_extraction.test_textract_source_staging import (
        _MemoryS3,
        _pdf,
        _stager,
    )

    source = _pdf(2)
    job_id = uuid.UUID((await flow.upload(data=source))["job_id"])
    s3 = _MemoryS3()
    stager = _stager(source, s3)
    remote_id = uuid.uuid4().hex
    provider = SimpleNamespace(
        start=AsyncMock(
            side_effect=[
                ProviderTimeoutError("synthetic"),
                SimpleNamespace(provider_job_id=remote_id),
            ]
        )
    )
    async with flow.factory() as db:
        job = await db.get(ExtractionJob, job_id)
        job.status = "extracting"
        job.attempt_count = 1
        job.processing_started_at = datetime.now(timezone.utc)
        document = await db.get(DocumentStorage, job.document_id)
        document.storage_ref = "s3://pilot-bucket/synthetic.bin"
        await db.flush()
        row, prepared = await runtime.prepare_and_create_provider_attempt(
            db,
            stager=stager,
            job_id=job_id,
            tenant_id=job.tenant_id,
            patient_id=job.patient_id,
            source_document_id=job.document_id,
            job_attempt_number=1,
            before_source_retrieval=flow.trust,
        )
        first = await runtime.start_async_provider_attempt(
            db,
            provider_attempt_id=row.id,
            prepared=prepared,
            stager=stager,
            provider=provider,
            before_provider_submission=flow.trust,
        )
        assert first.status == "LOCAL_WAIT_EXPIRED"
        row = await transition_provider_attempt(
            db,
            provider_attempt_id=row.id,
            expected_version=row.version,
            target_status="RECONCILING",
        )
        await db.commit()
        claim = ProviderReconciliationClaim(
            provider_attempt_id=row.id,
            job_id=job_id,
            provider_adapter=row.provider_adapter,
            provider_contract_version=row.provider_contract_version,
            provider_job_id=None,
            client_request_token_digest=row.client_request_token_digest,
            provider_request_fingerprint=row.provider_request_fingerprint,
            claimed_version=row.version,
            reconciliation_attempt_number=1,
            reconciliation_deadline_at=row.reconciliation_deadline_at,
        )
    flow.scanner.calls.clear()

    async def authorize(**kwargs):
        if not flow.scanner.calls or change == "none":
            return
        async with flow.factory.begin() as other:
            if change == "claim":
                await bind_submitted_provider_job(
                    other,
                    provider_attempt_id=claim.provider_attempt_id,
                    expected_version=claim.claimed_version,
                    provider_job_id=remote_id,
                )
            elif change == "rebound_denial":
                job = await other.get(ExtractionJob, job_id)
                job.consent_request_id = str(uuid.uuid4())
            else:
                doc = await other.get(DocumentStorage, prepared.source_document_id)
                doc.content_hash = hashlib.sha256(_pdf(3)).hexdigest()
        if change == "rebound_denial":
            raise DelegatedClinicalTrustError("PROFESSIONAL_SUSPENDED")

    monkeypatch.setattr(
        runtime, "recheck_delegated_document_processing_trust", authorize
    )
    replay = runtime.make_textract_reconciliation_callback(
        session_factory=flow.factory, provider=provider, stager=stager
    )
    if change == "missing_stage":
        del s3.objects[prepared.location]
        with pytest.raises(
            runtime.TextractSourceStagingError, match="STAGING_CONFLICT"
        ):
            await replay(claim)
        provider.start.assert_awaited_once()
        assert not s3.objects and s3.delete_calls == 0
    elif change in {"claim", "rebound_denial"}:
        with pytest.raises(worker.LeaseLost):
            await replay(claim)
        async with flow.factory() as db:
            parent = await db.get(ExtractionJob, job_id)
            assert parent.status == "extracting" and parent.error_code is None
        provider.start.assert_awaited_once()
        assert s3.delete_calls == 0
        assert prepared.location in s3.objects
    elif change == "digest":
        outcome = await replay(claim)
        assert outcome.outcome.value == "FAILED_TERMINAL"
        provider.start.assert_awaited_once()
        # The timed-out provider may still be reading this generation.
        assert s3.delete_calls == 0 and prepared.location in s3.objects
        async with flow.factory.begin() as db:
            from app.services.provider_object_receipts import ObjectReceipt, STAGE

            receipt = await ObjectReceipt(
                STAGE, flow.tenant, claim.provider_attempt_id
            ).read(db)
            assert receipt.response_payload["hold"] is True
            failed = await transition_provider_attempt(
                db,
                provider_attempt_id=claim.provider_attempt_id,
                expected_version=claim.claimed_version,
                target_status="FAILED_TERMINAL",
            )
            failed.updated_at = datetime.now(timezone.utc) - timedelta(hours=1)
        async with flow.factory.begin() as db:
            assert await stager.cleanup_terminal_attempts(db) == 0
            assert s3.delete_calls == 0 and prepared.location in s3.objects
            parent = await db.get(ExtractionJob, job_id)
            assert parent.status == "quarantined"
            assert parent.error_code == "SOURCE_INTEGRITY_MISMATCH"
    else:
        outcome = await replay(claim)
        assert outcome.provider_job_id == remote_id
        original, retried = provider.start.await_args_list
        assert original.kwargs == retried.kwargs
        assert s3.delete_calls == 0
    assert flow.scanner.calls == [source]
    assert s3.put_calls == 1


@pytest.mark.parametrize("outcome", ["return", "failure"])
async def test_ocr_cannot_publish_or_retry_under_a_replaced_grant(flow, outcome):
    job_id = uuid.UUID((await flow.upload())["job_id"])
    replacement = str(uuid.uuid4())

    async def replace_grant(*args, **kwargs):
        async with flow.factory.begin() as other:
            job = await other.get(ExtractionJob, job_id)
            job.consent_request_id = replacement
        if outcome == "failure":
            raise ProviderTimeoutError("synthetic")
        return object()  # must be rejected before result interpretation

    flow.ocr.side_effect = replace_grant
    async with flow.factory() as db:
        result = await pipeline.process_extraction_job(str(job_id), db)
        assert result["status"] == "lease_lost"
        job = await db.get(ExtractionJob, job_id)
        assert job.consent_request_id == replacement
        assert job.status == "extracting"
        assert not job.retryable and job.error_code is None
        assert not await db.scalar(
            select(ExtractionCandidateRecord.id).where(
                ExtractionCandidateRecord.job_id == job_id
            )
        )
    flow.ocr.assert_awaited_once()
