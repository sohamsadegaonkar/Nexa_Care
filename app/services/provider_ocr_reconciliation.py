"""Resolve a synchronous dispatch without ever restarting or publishing it."""

from __future__ import annotations

import json
import uuid
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import UUID4, BaseModel, ConfigDict, Field
from sqlalchemy import exists, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import enforce_current_clinical_capability
from app.core.document_processing_gate import (
    assert_job_authorization_binding,
    authorize_document_processing,
)
from app.models.pipeline import (
    AdjudicationCaseRecord,
    DocumentStorage,
    ExtractedFieldRecord,
    ExtractionCandidateRecord,
    ExtractionDecisionRecord,
    ExtractionFailureQuarantineRecord,
    ExtractionJob,
    ExtractionProviderJobRecord,
    ExtractionRoutingRecord,
)
from app.models.provider_context import ProviderContext
from app.security.audit_context import AuditContext, AuditDomain, derive_audit_partition
from app.security.document_processing_policy import DocumentProcessingOperation
from app.security.erasure_registry import _PatientErasedSignal, check_erasure_registry
from app.security.provider_capabilities import ClinicalCapability
from app.services.audit_outbox import enqueue_audit_event
from app.services.provider_ingestion_worker import (
    SYNC_HELD,
    SYNC_TERMINAL,
    SYNC_UNCONFIRMED,
)
from app.services.provider_object_receipts import namespace, receipts

DISPATCH = "provider.sync.dispatch.v1"
_EVENT = "EXTRACTION_FAILURE_QUARANTINE_DISPOSITION_APPLIED"


class SyncDecision(BaseModel):
    """An operator attestation, never a result, retry instruction or source."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["SYNC_OCR"]
    expected_attempt: int = Field(strict=True, ge=1)
    expected_version: int = Field(strict=True, ge=1)
    disposition: Literal["CONFIRMED_PROCESSED", "CONFIRMED_NOT_PROCESSED"]
    evidence_id: UUID4
    idempotency_key: UUID4


def _binding(job, source, version, case_id):
    # Compare the original dispatch and grant even if both live rows have
    # since been rebound together. Never store a storage address in the ledger.
    return namespace(
        json.dumps(
            [
                DISPATCH,
                case_id,
                job.tenant_id,
                job.id,
                job.attempt_count,
                version,
                job.extractor_provider,
                job.request_id,
                job.processing_started_at,
                job.authorization_provider_id,
                job.uploader_id,
                job.consent_request_id,
                job.authorization_initiated_at,
                job.authorization_mfa_verified_at,
                job.authorization_authentication_method,
                job.authorization_assurance_policy_version,
                job.patient_id,
                job.document_id,
                source.tenant_id,
                source.patient_id,
                source.uploader_id,
                source.consent_session_id,
                source.storage_ref,
                source.content_type,
                source.size,
                source.content_hash,
            ],
            default=str,
            separators=(",", ":"),
        )
    )


async def bind_sync_dispatch(db, job, source):
    """Same transaction as SYNC_IN_FLIGHT. A duplicate must never start OCR."""
    case_id = uuid.uuid4()
    await db.execute(
        insert(receipts).values(
            id=case_id,
            tenant_id=str(job.tenant_id),
            actor_id=job.authorization_provider_id,
            operation=DISPATCH,
            resource_id=str(job.id),
            idempotency_key=f"{job.id}:{job.attempt_count}",
            request_hash=_binding(job, source, job.version, case_id),
            response_status=202,
            response_payload={"version": job.version},
        )
    )


async def pending_sync_case(db, job):
    """Only server-issued, unresolved dispatches can be presented for review."""
    return await db.scalar(
        select(receipts.c.id).where(
            receipts.c.operation == DISPATCH,
            receipts.c.tenant_id == str(job.tenant_id),
            receipts.c.actor_id == job.authorization_provider_id,
            receipts.c.resource_id == str(job.id),
            receipts.c.idempotency_key == f"{job.id}:{job.attempt_count}",
            receipts.c.response_status == 202,
        )
    )


def _conflict():
    return HTTPException(409, detail={"error_code": "SYNC_RECONCILIATION_CONFLICT"})


async def _authorize(db, job, request, provider, token):
    current = await enforce_current_clinical_capability(
        db=db,
        request=request,
        provider=provider,
        capability=ClinicalCapability.DOCUMENTS_REVIEW,
    )
    if (
        current.actor_uid != provider.actor_uid
        or current.actor_uid != job.authorization_provider_id
        or current.hospital.hospital_id != job.tenant_id
        or "clinical_reviewer" not in (current.affiliation.roles or ())
    ):
        raise HTTPException(403, detail={"error_code": "SYNC_RECONCILIATION_DENIED"})
    capability = await authorize_document_processing(
        token=token,
        patient_id=str(job.patient_id),
        provider=current,
        operation=DocumentProcessingOperation.REVIEW_EXTRACTED_FIELDS,
        consent_request_id=job.consent_request_id,
    )
    assert_job_authorization_binding(job=job, capability=capability, provider=current)
    try:
        await check_erasure_registry(str(job.patient_id), db)
    except _PatientErasedSignal:
        raise HTTPException(
            410, detail={"error_code": "PATIENT_ACCESS_ERASED"}
        ) from None


async def _audit(db, job, decision, *, replay):
    tenant = str(job.tenant_id)
    context = AuditContext(
        tenant_id=tenant, hospital_id=tenant, domain=AuditDomain.PIPELINE
    )
    target = "sync-ocr:" + namespace(f"{tenant}:{job.id}:{job.attempt_count}")
    metadata = {
        "operation": DISPATCH,
        "disposition": decision.disposition,
        "attempt": job.attempt_count,
    }
    if not replay:
        await enqueue_audit_event(
            db,
            audit_context=context,
            idempotency_key=target,
            actor_id=job.authorization_provider_id,
            event_type=_EVENT,
            target_id=target,
            patient_id=None,
            metadata=metadata,
        )
    # The shared enqueue operation ignores unique-key collisions.
    row = (
        await db.execute(
            text("""
        SELECT actor_id, event_type, chain_partition, patient_id, payload, status
        FROM public.audit_outbox WHERE tenant_id=:tenant AND idempotency_key=:key
        FOR UPDATE
    """),
            {"tenant": tenant, "key": target},
        )
    ).one_or_none()
    if (
        row is None
        or row.status not in ("pending", "processing", "processed")
        or row.actor_id != job.authorization_provider_id
        or row.event_type != _EVENT
        or row.patient_id is not None
        or row.chain_partition != derive_audit_partition(context)
        or row.payload
        != {
            "target_id": target,
            "tenant_id": tenant,
            "hospital_id": tenant,
            "audit_domain": context.domain.value,
            "status": "SUCCESS",
            "metadata": metadata,
        }
    ):
        raise HTTPException(
            503, detail={"error_code": "SYNC_RECONCILIATION_AUDIT_UNAVAILABLE"}
        )


async def reconcile_sync_ocr(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    request: Request,
    provider: ProviderContext,
    token: str | None,
    decision: SyncDecision,
):
    """Caller commits once. Both a replay and a new decision require live authority."""
    actor = provider.actor_uid
    resource = await db.scalar(
        select(receipts.c.resource_id).where(
            receipts.c.id == case_id,
            receipts.c.operation == DISPATCH,
            receipts.c.tenant_id == str(provider.hospital.hospital_id),
            receipts.c.actor_id == actor,
        )
    )
    if not resource:
        raise HTTPException(404, detail={"error_code": "SYNC_RECONCILIATION_NOT_FOUND"})
    job = await db.scalar(
        select(ExtractionJob)
        .where(
            ExtractionJob.id == uuid.UUID(resource),
            ExtractionJob.tenant_id == provider.hospital.hospital_id,
            ExtractionJob.authorization_provider_id == actor,
            ExtractionJob.uploader_id == actor,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if job is None:
        raise HTTPException(404, detail={"error_code": "SYNC_RECONCILIATION_NOT_FOUND"})
    await _authorize(db, job, request, provider, token)
    if (
        job.status != "quarantined"
        or job.retryable
        or job.completed_at is None
        or job.processing_started_at is None
        or job.attempt_count != decision.expected_attempt
        or job.error_code not in SYNC_HELD
    ):
        raise _conflict()
    source = await db.scalar(
        select(DocumentStorage)
        .where(
            DocumentStorage.id == job.document_id,
            DocumentStorage.tenant_id == job.tenant_id,
            DocumentStorage.patient_id == job.patient_id,
            DocumentStorage.uploader_id == actor,
            DocumentStorage.consent_session_id == job.consent_request_id,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    row = (
        await db.execute(
            select(receipts)
            .where(
                receipts.c.id == case_id,
                receipts.c.tenant_id == str(job.tenant_id),
                receipts.c.operation == DISPATCH,
                receipts.c.actor_id == actor,
                receipts.c.resource_id == str(job.id),
                receipts.c.idempotency_key == f"{job.id}:{job.attempt_count}",
            )
            .with_for_update()
        )
    ).one_or_none()
    version = decision.expected_version
    if (
        source is None
        or row is None
        or row.request_hash != _binding(job, source, version, case_id)
        or await db.scalar(
            select(
                or_(
                    *(
                        exists().where(model.job_id == job.id)
                        for model in (
                            ExtractionCandidateRecord,
                            ExtractedFieldRecord,
                            ExtractionDecisionRecord,
                            ExtractionRoutingRecord,
                            ExtractionProviderJobRecord,
                            ExtractionFailureQuarantineRecord,
                            AdjudicationCaseRecord,
                        )
                    )
                )
            )
        )
    ):
        raise _conflict()

    terminal = SYNC_TERMINAL[decision.disposition]
    # Scope retries to this exact operation. No operator notes, raw keys,
    # identifiers of evidence tickets or clinical results enter the outbox.
    resolved = {
        "version": version + 1,
        "disposition": decision.disposition,
        "key_hash": namespace(str(decision.idempotency_key)),
        "evidence_hash": namespace(str(decision.evidence_id)),
    }
    replay = job.error_code != SYNC_UNCONFIRMED
    if replay:
        if (
            job.error_code != terminal
            or job.version != version + 1
            or row.response_status != 200
            or row.response_payload != resolved
        ):
            raise _conflict()
    else:
        if (
            job.version != version
            or row.response_status != 202
            or row.response_payload != {"version": version}
        ):
            raise _conflict()
        result = await db.execute(
            update(receipts)
            .where(receipts.c.id == row.id, receipts.c.response_status == 202)
            .values(response_status=200, response_payload=resolved)
        )
        if result.rowcount != 1:
            raise _conflict()
        job.error_code = terminal
        job.version += 1
        await db.flush()
    await _audit(db, job, decision, replay=replay)
    await _authorize(db, job, request, provider, token)
    return {
        "case_id": str(case_id),
        "job_id": str(job.id),
        "attempt": job.attempt_count,
        "version": job.version,
        "status": job.status,
        "disposition": decision.disposition,
        "retryable": False,
    }
