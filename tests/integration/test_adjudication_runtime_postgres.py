"""Real PostgreSQL adjudication ordering, retry, and commit contracts."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from tests.helpers.provider_source import PDF, PDF_HASH, scanner_patch
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.adjudication import AdjudicationOutcome, AdjudicationReasonCode
from app.models.patient_records import TimelineEvent, Vitals
from app.models.pipeline import (
    AdjudicationCaseRecord,
    AdjudicationSubmissionRecord,
    DocumentStorage,
    ExtractionJob,
)
from app.models.provider import AffiliationType, HospitalRegistry
from app.models.provider_context import (
    AffiliationContext,
    HospitalContext,
    ProviderContext,
    ProviderIdentityContext,
)
from app.security.document_processing_policy import DocumentProcessingOperation
from app.security.erasure_registry import (
    ErasureRegistryUnavailable,
    _PatientErasedSignal,
)
from app.services.adjudication import (
    AdjudicationError,
    _existing_vital,
    _live_access,
    commit_submission,
    create_case,
    read_source_document,
    rotate_review_session,
    submit_case,
)

pytestmark = pytest.mark.postgres


def _url() -> str:
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not configured")
    return url.replace("postgresql://", "postgresql+asyncpg://", 1)


def _provider(tenant: uuid.UUID) -> ProviderContext:
    return ProviderContext(
        provider=ProviderIdentityContext(
            provider_id=uuid.uuid4(),
            display_name="Qualification reviewer",
            contact_email="qualification@example.test",
        ),
        hospital=HospitalContext(
            hospital_id=tenant,
            facility_code="M52",
            display_name="Qualification facility",
        ),
        affiliation=AffiliationContext(
            affiliation_id=uuid.uuid4(),
            affiliation_type=AffiliationType.PERMANENT,
            roles=["clinician"],
            is_primary=True,
        ),
    )


async def _case(factory):
    tenant, patient, document, job = (uuid.uuid4() for _ in range(4))
    provider = _provider(tenant)
    review_session = f"review-{uuid.uuid4().hex}"
    async with factory() as db:
        db.add(
            HospitalRegistry(
                id=tenant,
                facility_code=f"M52-{uuid.uuid4().hex[:12]}",
                legal_name="Qualification facility",
                display_name="Qualification facility",
                country_code="IN",
                is_active=True,
            )
        )
        await db.flush()
        await db.execute(
            text("INSERT INTO public.patients (patient_uuid) VALUES (:id)"),
            {"id": patient},
        )
        db.add(
            DocumentStorage(
                id=document,
                patient_id=patient,
                tenant_id=tenant,
                uploader_id=provider.actor_uid,
                storage_ref=f"qualification-{uuid.uuid4().hex}",
                content_type="application/pdf",
                size=len(PDF),
                content_hash=PDF_HASH,
                original_filename=None,
                upload_purpose="qualification",
                consent_session_id=str(uuid.uuid4()),
                source_system="qualification",
                uploaded_at=datetime.now(timezone.utc),
            )
        )
        db.add(
            ExtractionJob(
                id=job,
                patient_id=patient,
                tenant_id=tenant,
                uploader_id=provider.actor_uid,
                authorization_provider_id=provider.actor_uid,
                consent_request_id=str(uuid.uuid4()),
                document_id=document,
                document_type="qualification",
                status="source_only",
                request_id=f"m52-{uuid.uuid4().hex}",
                attempt_count=1,
                retryable=False,
                version=1,
                created_at=datetime.now(timezone.utc),
            )
        )
        await db.flush()
        with patch("app.services.adjudication._live_access", AsyncMock()):
            case = await create_case(
                db,
                provider=provider,
                idempotency_key=f"case-{uuid.uuid4().hex}",
                review_session_id=review_session,
                job_id=job,
            )
        case_id = case.id
        await db.commit()
    return provider, patient, case_id, review_session


def _payload(effective_at: datetime, value: float = 72.0):
    return [
        {
            "kind": "VITAL",
            "vital_type": "HEART_RATE",
            "reviewer_entered_value": value,
            "normalized_value": value,
            "unit": "beats/min",
            "effective_at": effective_at,
            "page_number": 0,
            "provenance_type": "HUMAN_TRANSCRIBED",
        }
    ]


async def _submit(factory, provider, case_id, session_id, key, payload):
    async with factory() as db:
        try:
            with patch("app.services.adjudication._live_access", AsyncMock()):
                row = await submit_case(
                    db,
                    case_id=case_id,
                    provider=provider,
                    review_session_id=session_id,
                    outcome=AdjudicationOutcome.ACCEPTED,
                    fields=payload,
                    reason_codes=[AdjudicationReasonCode.SOURCE_VERIFIED],
                    idempotency_key=key,
                )
                await db.commit()
                return row.id
        except AdjudicationError as exc:
            await db.rollback()
            return exc.code


@pytest.mark.asyncio
async def test_jsonb_commit_retry_collision_and_concurrency():
    engine = create_async_engine(_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    patient = None
    try:
        provider, patient, case_id, session_id = await _case(factory)
        frozen = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)
        payload = _payload(frozen)
        keys = [f"submit-{uuid.uuid4().hex}", f"submit-{uuid.uuid4().hex}"]
        with patch("app.services.adjudication._live_access", AsyncMock()):
            results = await asyncio.gather(
                *(
                    _submit(factory, provider, case_id, session_id, key, payload)
                    for key in keys
                )
            )
        accepted = [value for value in results if isinstance(value, uuid.UUID)]
        assert len(accepted) == 1
        assert results.count("ADJUDICATION_ALREADY_RESOLVED") == 1
        submission_id = accepted[0]
        accepted_key = keys[results.index(submission_id)]
        assert (
            await _submit(factory, provider, case_id, session_id, accepted_key, payload)
            == submission_id
        )
        assert (
            await _submit(
                factory,
                provider,
                case_id,
                session_id,
                accepted_key,
                _payload(frozen.replace(minute=1)),
            )
            == "ADJUDICATION_IDEMPOTENCY_COLLISION"
        )

        async def commit():
            async with factory() as db:
                with patch("app.services.adjudication._live_access", AsyncMock()):
                    case = await commit_submission(
                        db,
                        submission_id=submission_id,
                        provider=provider,
                        review_session_id=session_id,
                        before_clinical_mutation=AsyncMock(return_value=provider),
                    )
                    await db.commit()
                    return case.id

        with patch("app.services.adjudication._live_access", AsyncMock()):
            assert await asyncio.gather(commit(), commit()) == [case_id, case_id]
        async with factory() as db:
            case = (
                await db.execute(
                    select(AdjudicationCaseRecord).where(
                        AdjudicationCaseRecord.id == case_id
                    )
                )
            ).scalar_one()
            assert case.accepted_submission_id == submission_id
            assert (
                await db.execute(
                    select(func.count(AdjudicationSubmissionRecord.id)).where(
                        AdjudicationSubmissionRecord.case_id == case_id
                    )
                )
            ).scalar_one() == 1
            assert (
                await db.execute(
                    select(func.count(Vitals.id)).where(Vitals.patient_id == patient)
                )
            ).scalar_one() == 1
            assert (
                await db.execute(
                    select(func.count(TimelineEvent.id)).where(
                        TimelineEvent.patient_id == patient
                    )
                )
            ).scalar_one() == 1
    finally:
        if patient is not None:
            async with factory() as db:
                await db.execute(
                    text("DELETE FROM public.audit_outbox WHERE patient_id = :patient"),
                    {"patient": str(patient)},
                )
                await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_human_commit_final_reauthentication_denial_writes_no_clinical_facts():
    """Admission access cannot authorize the later human clinical mutation."""
    engine = create_async_engine(_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    patient = None
    try:
        provider, patient, case_id, session_id = await _case(factory)
        submission_id = await _submit(
            factory,
            provider,
            case_id,
            session_id,
            f"submit-final-denial-{uuid.uuid4().hex}",
            _payload(datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)),
        )
        assert isinstance(submission_id, uuid.UUID)
        async with factory() as db:
            with (
                patch("app.services.adjudication._live_access", AsyncMock()),
                patch(
                    "app.services.adjudication._existing_vital",
                    wraps=_existing_vital,
                ) as existing_lookup,
            ):

                async def deny_after_existing_fact_preflight():
                    assert existing_lookup.await_count == 1
                    raise AdjudicationError("ADJUDICATION_ACCESS_DENIED")

                final_gate = AsyncMock(side_effect=deny_after_existing_fact_preflight)
                with pytest.raises(AdjudicationError) as denial:
                    await commit_submission(
                        db,
                        submission_id=submission_id,
                        provider=provider,
                        review_session_id=session_id,
                        before_clinical_mutation=final_gate,
                    )
                assert denial.value.code == "ADJUDICATION_ACCESS_DENIED"
                await db.rollback()
            final_gate.assert_awaited_once()

        async with factory() as db:
            case = (
                await db.execute(
                    select(AdjudicationCaseRecord).where(
                        AdjudicationCaseRecord.id == case_id
                    )
                )
            ).scalar_one()
            assert case.clinical_committed_at is None
            assert (
                await db.execute(
                    select(func.count(Vitals.id)).where(Vitals.patient_id == patient)
                )
            ).scalar_one() == 0
            assert (
                await db.execute(
                    select(func.count(TimelineEvent.id)).where(
                        TimelineEvent.patient_id == patient
                    )
                )
            ).scalar_one() == 0
    finally:
        if patient is not None:
            async with factory() as db:
                await db.execute(
                    text("DELETE FROM public.audit_outbox WHERE patient_id = :patient"),
                    {"patient": str(patient)},
                )
                await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "denial_code",
    ["ADJUDICATION_CONSENT_INACTIVE", "ADJUDICATION_ERASURE_ACCESS_BLOCKED"],
)
async def test_human_commit_patient_authority_denial_at_mutation_writes_nothing(
    denial_code: str,
):
    engine = create_async_engine(_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    patient = None
    try:
        provider, patient, case_id, session_id = await _case(factory)
        submission_id = await _submit(
            factory,
            provider,
            case_id,
            session_id,
            f"submit-patient-denial-{uuid.uuid4().hex}",
            _payload(datetime(2026, 9, 1, 12, 1, tzinfo=timezone.utc)),
        )
        assert isinstance(submission_id, uuid.UUID)
        final_gate = AsyncMock(return_value=provider)
        live_access = AsyncMock(side_effect=[None, AdjudicationError(denial_code)])
        async with factory() as db:
            with patch("app.services.adjudication._live_access", live_access):
                with pytest.raises(AdjudicationError) as denial:
                    await commit_submission(
                        db,
                        submission_id=submission_id,
                        provider=provider,
                        review_session_id=session_id,
                        before_clinical_mutation=final_gate,
                    )
                assert denial.value.code == denial_code
                await db.rollback()
            final_gate.assert_awaited_once()
            assert live_access.await_count == 2

        async with factory() as db:
            case = (
                await db.execute(
                    select(AdjudicationCaseRecord).where(
                        AdjudicationCaseRecord.id == case_id
                    )
                )
            ).scalar_one()
            assert case.clinical_committed_at is None
            assert (
                await db.execute(
                    select(func.count(Vitals.id)).where(Vitals.patient_id == patient)
                )
            ).scalar_one() == 0
            assert (
                await db.execute(
                    select(func.count(TimelineEvent.id)).where(
                        TimelineEvent.patient_id == patient
                    )
                )
            ).scalar_one() == 0
    finally:
        if patient is not None:
            async with factory() as db:
                await db.execute(
                    text("DELETE FROM public.audit_outbox WHERE patient_id = :patient"),
                    {"patient": str(patient)},
                )
                await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_human_commit_uses_fresh_provider_context_for_patient_binding():
    engine = create_async_engine(_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    patient = None
    try:
        provider, patient, case_id, session_id = await _case(factory)
        submission_id = await _submit(
            factory,
            provider,
            case_id,
            session_id,
            f"submit-provider-binding-{uuid.uuid4().hex}",
            _payload(datetime(2026, 9, 1, 12, 2, tzinfo=timezone.utc)),
        )
        assert isinstance(submission_id, uuid.UUID)
        different_provider = _provider(provider.hospital_id)
        live_calls = 0

        async def live_access_dispatcher(db, *, job, provider, operation):
            nonlocal live_calls
            live_calls += 1
            if live_calls == 1:
                return None
            return await _live_access(
                db,
                job=job,
                provider=provider,
                operation=operation,
            )

        async with factory() as db:
            with patch(
                "app.services.adjudication._live_access",
                AsyncMock(side_effect=live_access_dispatcher),
            ):
                with pytest.raises(AdjudicationError) as denial:
                    await commit_submission(
                        db,
                        submission_id=submission_id,
                        provider=provider,
                        review_session_id=session_id,
                        before_clinical_mutation=AsyncMock(
                            return_value=different_provider
                        ),
                    )
                assert denial.value.code == "ADJUDICATION_ACCESS_DENIED"
                await db.rollback()

        async with factory() as db:
            case = (
                await db.execute(
                    select(AdjudicationCaseRecord).where(
                        AdjudicationCaseRecord.id == case_id
                    )
                )
            ).scalar_one()
            assert case.clinical_committed_at is None
            assert (
                await db.execute(
                    select(func.count(Vitals.id)).where(Vitals.patient_id == patient)
                )
            ).scalar_one() == 0
            assert (
                await db.execute(
                    select(func.count(TimelineEvent.id)).where(
                        TimelineEvent.patient_id == patient
                    )
                )
            ).scalar_one() == 0
    finally:
        if patient is not None:
            async with factory() as db:
                await db.execute(
                    text("DELETE FROM public.audit_outbox WHERE patient_id = :patient"),
                    {"patient": str(patient)},
                )
                await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_human_commit_precommit_reauthentication_denial_rolls_back_staged_facts():
    engine = create_async_engine(_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    patient = None
    try:
        provider, patient, case_id, session_id = await _case(factory)
        submission_id = await _submit(
            factory,
            provider,
            case_id,
            session_id,
            f"submit-precommit-denial-{uuid.uuid4().hex}",
            _payload(datetime(2026, 9, 1, 12, 3, tzinfo=timezone.utc)),
        )
        assert isinstance(submission_id, uuid.UUID)
        final_gate = AsyncMock(
            side_effect=[
                provider,
                AdjudicationError("ADJUDICATION_ACCESS_DENIED"),
            ]
        )
        async with factory() as db:
            with patch("app.services.adjudication._live_access", AsyncMock()):
                with pytest.raises(AdjudicationError) as denial:
                    await commit_submission(
                        db,
                        submission_id=submission_id,
                        provider=provider,
                        review_session_id=session_id,
                        before_clinical_mutation=final_gate,
                    )
                assert denial.value.code == "ADJUDICATION_ACCESS_DENIED"
                await db.rollback()
            assert final_gate.await_count == 2

        async with factory() as db:
            case = (
                await db.execute(
                    select(AdjudicationCaseRecord).where(
                        AdjudicationCaseRecord.id == case_id
                    )
                )
            ).scalar_one()
            assert case.clinical_committed_at is None
            assert (
                await db.execute(
                    select(func.count(Vitals.id)).where(Vitals.patient_id == patient)
                )
            ).scalar_one() == 0
            assert (
                await db.execute(
                    select(func.count(TimelineEvent.id)).where(
                        TimelineEvent.patient_id == patient
                    )
                )
            ).scalar_one() == 0
    finally:
        if patient is not None:
            async with factory() as db:
                await db.execute(
                    text("DELETE FROM public.audit_outbox WHERE patient_id = :patient"),
                    {"patient": str(patient)},
                )
                await db.commit()
        await engine.dispose()


async def _expect_code(awaitable, code):
    with pytest.raises(AdjudicationError) as exc:
        await awaitable
    assert exc.value.code == code


@pytest.mark.asyncio
@scanner_patch()
async def test_source_recovery_consent_erasure_and_audit_privacy():
    engine = create_async_engine(_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    patient = None
    try:
        provider, patient, case_id, old_session = await _case(factory)

        async def recover(value):
            async with factory() as db:
                case = await rotate_review_session(
                    db,
                    case_id=case_id,
                    provider=provider,
                    new_review_session_id=value,
                )
                await db.commit()
                return case.review_session_id

        sessions = [
            f"recovered-{uuid.uuid4().hex}",
            f"recovered-{uuid.uuid4().hex}",
        ]
        with patch("app.services.adjudication._live_access", AsyncMock()):
            assert set(
                await asyncio.gather(*(recover(value) for value in sessions))
            ) == set(sessions)
        async with factory() as db:
            case = (
                await db.execute(
                    select(AdjudicationCaseRecord).where(
                        AdjudicationCaseRecord.id == case_id
                    )
                )
            ).scalar_one()
            assert case.version == 3
            current = case.review_session_id
            storage = SimpleNamespace(get_document_bytes=AsyncMock(return_value=PDF))
            with (
                patch("app.services.adjudication._live_access", AsyncMock()),
                patch(
                    "app.services.adjudication.get_document_storage",
                    return_value=storage,
                ),
            ):
                await _expect_code(
                    read_source_document(
                        db,
                        reauthenticate=AsyncMock(return_value=provider),
                        case_id=case_id,
                        provider=provider,
                        review_session_id=old_session,
                    ),
                    "ADJUDICATION_SESSION_MISMATCH",
                )
                content, kind = await read_source_document(
                    db,
                    reauthenticate=AsyncMock(return_value=provider),
                    case_id=case_id,
                    provider=provider,
                    review_session_id=current,
                )
                assert content == PDF
                assert kind == "application/pdf"
            job = (
                await db.execute(
                    select(ExtractionJob).where(ExtractionJob.id == case.job_id)
                )
            ).scalar_one()
            with patch(
                "app.services.adjudication.validate_live_document_processing_request",
                AsyncMock(return_value=None),
            ):
                await _expect_code(
                    _live_access(
                        db,
                        job=job,
                        provider=provider,
                        operation=DocumentProcessingOperation.READ_DOCUMENT_SOURCE,
                    ),
                    "ADJUDICATION_CONSENT_INACTIVE",
                )
            capability = SimpleNamespace(
                allowed_operations=[
                    DocumentProcessingOperation.READ_DOCUMENT_SOURCE.value
                ]
            )
            for failure, code in (
                (
                    _PatientErasedSignal("opaque-reference"),
                    "ADJUDICATION_ERASURE_ACCESS_BLOCKED",
                ),
                (
                    ErasureRegistryUnavailable("internal-detail"),
                    "ADJUDICATION_ERASURE_REGISTRY_UNAVAILABLE",
                ),
            ):
                with (
                    patch(
                        "app.services.adjudication.validate_live_document_processing_request",
                        AsyncMock(return_value=capability),
                    ),
                    patch(
                        "app.services.adjudication.check_erasure_registry",
                        AsyncMock(side_effect=failure),
                    ),
                ):
                    await _expect_code(
                        _live_access(
                            db,
                            job=job,
                            provider=provider,
                            operation=DocumentProcessingOperation.READ_DOCUMENT_SOURCE,
                        ),
                        code,
                    )
            await db.commit()
            payloads = "\n".join(
                str(value)
                for value in (
                    await db.execute(
                        text(
                            "SELECT payload FROM public.audit_outbox "
                            "WHERE tenant_id = :tenant"
                        ),
                        {"tenant": str(case.tenant_id)},
                    )
                ).scalars()
            )
            for protected in (
                old_session,
                current,
                "qualification-source",
                "opaque-reference",
                "internal-detail",
            ):
                assert protected not in payloads
    finally:
        if patient is not None:
            async with factory() as db:
                await db.execute(
                    text("DELETE FROM public.audit_outbox WHERE patient_id = :patient"),
                    {"patient": str(patient)},
                )
                await db.commit()
        await engine.dispose()


@pytest.mark.parametrize(
    "failure", ["malicious", "unavailable", "mismatch", "changed", "revoked"]
)
async def test_review_source_revalidates_before_disclosure(failure):
    from app.security.patient_source_malware_scanner import MalwareScanOutcome
    from tests.helpers.provider_source import SyntheticScanner, synthetic_pdf

    engine = create_async_engine(_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    patient = None
    try:
        provider, patient, case_id, session = await _case(factory)
        scanner = SyntheticScanner(mismatch=failure == "mismatch")
        if failure in {"unavailable", "malicious"}:
            scanner.outcome = MalwareScanOutcome[failure.upper()]
        storage = AsyncMock()
        storage.get_document_bytes.return_value = (
            synthetic_pdf("other") if failure == "changed" else PDF
        )
        access = AsyncMock(
            side_effect=[None, AdjudicationError("ADJUDICATION_CONSENT_INACTIVE")]
        )
        with (
            scanner_patch(scanner),
            patch(
                "app.services.adjudication.get_document_storage", return_value=storage
            ),
            patch("app.services.adjudication._live_access", access),
            patch(
                "app.services.adjudication.enqueue_audit_event", AsyncMock()
            ) as audit,
        ):
            async with factory() as db:
                await _expect_code(
                    read_source_document(
                        db,
                        case_id=case_id,
                        provider=provider,
                        review_session_id=session,
                        reauthenticate=AsyncMock(return_value=provider),
                    ),
                    "ADJUDICATION_CONSENT_INACTIVE"
                    if failure == "revoked"
                    else "ADJUDICATION_SOURCE_UNAVAILABLE"
                    if failure in {"unavailable", "mismatch"}
                    else "ADJUDICATION_SOURCE_UNSAFE",
                )
            assert access.await_count == (2 if failure == "revoked" else 1)
            audit.assert_not_awaited()
    finally:
        if patient is not None:
            async with factory.begin() as db:
                await db.execute(
                    text("DELETE FROM public.audit_outbox WHERE patient_id = :patient"),
                    {"patient": str(patient)},
                )
        await engine.dispose()
