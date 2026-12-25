"""Patient-bound, fail-closed extraction job orchestration."""

from __future__ import annotations

from app.security.audit_context import AuditContext, AuditDomain

import asyncio
import logging
import re
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy import and_, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.extractor import (
    AwsTextractExtractionProvider,
    DemoExtractionProvider,
    DocumentExtractionError,
    ExtractionProviderResult,
    ProviderResponseError,
    ProviderConnectionError,
    ProviderThrottledError,
    RemoteExtractionProvider,
    get_medical_document_extractor,
)
from app.ai.azure_document_intelligence import AzureDocumentIntelligenceProvider
from app.ai.identity_decision import (
    IdentityDecision,
    IdentityDecisionState,
    IdentityFieldStatus,
    decide_identity_state,
)
from app.ai.candidate_eligibility import (
    CANDIDATE_ELIGIBILITY_POLICY_VERSION,
    CandidateEligibility,
    classify_semantic_candidate,
)
from app.core.config import get_document_extraction_config, get_document_storage_config
from app.core.document_processing_gate import (
    DELEGATED_PROCESSING_JOB_STATES,
    DelegatedClinicalTrustError,
    DelegatedClinicalTrustQuarantineUnavailable,
    quarantine_delegated_clinical_trust_denial,
    recheck_delegated_document_processing_trust,
)
from app.models.pipeline import DocumentStorage as DocumentStorageRecord
from app.models.ai_models import ExtractedMedicalDocument
from app.models.pipeline import (
    DocumentSourceRelationshipRecord,
    ExtractionCandidateRecord,
    ExtractionDecisionRecord,
    ExtractionJob,
)
from app.models.extraction_decision import ExtractionDecisionPolicy
from app.models.field_evidence import EvidenceIssue, SnapshotState
from app.models.shards import NexaVault
from app.services.provider_ocr_reconciliation import bind_sync_dispatch
from app.services.provider_ingestion_worker import (
    LEASE,
    SYNC_IN_FLIGHT,
    SYNC_UNCONFIRMED,
    LeaseLost,
    authorized_source_query,
    check_failure_ownership,
    check_lease,
    due_jobs,
)
from app.observability.safe_exceptions import log_safe_exception
from app.services.document_storage import DocumentStorageError, get_document_storage
from app.services.patient_external_record_source_safety import (
    PatientSourceSafetyError,
    qualify_patient_source_for_extraction,
)
from app.services.extraction_evidence_adapter import (
    CurrentExtractionBinding,
    adapt_current_extracted_field,
)
from app.services.approved_access_capability import (
    ApprovedAccessStoreUnavailable,
    validate_live_document_processing_request,
)
from app.security.erasure_registry import check_erasure_registry
from app.services.audit_outbox import enqueue_audit_event
from app.services.extraction_routing import evaluate_and_persist_lane
from app.services.clinical_evidence_integrity import (
    SourceRelationType,
    clinical_fact_key,
    persist_conflict_set,
)
from app.services.crypto_kms import (
    EncryptedField,
    EncryptionError,
    get_encryption_provider,
)
from app.services.extraction_attempt_history import (
    ExtractionAttemptEventCollision,
    persist_provider_attempt_events,
)
from app.services.failure_quarantine import create_retry_exhausted_quarantine
from app.services.textract_async_runtime import (
    async_multipage_eligible,
    prepare_and_create_provider_attempt,
    start_async_provider_attempt,
)
from app.services.textract_source_staging import (
    TextractSourceStager,
    TextractSourceStagingError,
    TextractStagingConfig,
)
from app.ai.async_textract import AsyncTextractProvider

logger = logging.getLogger("nexa_logger")

_IDENTITY_FIELDS = ("patient_name", "phone", "aadhaar_abha_id")
_IDENTITY_ERROR_CODES = {
    IdentityDecisionState.IDENTITY_DISCREPANCY: "EXTRACTED_IDENTITY_MISMATCH",
    IdentityDecisionState.IDENTITY_CONFLICTING: "EXTRACTED_IDENTITY_MISMATCH",
    IdentityDecisionState.IDENTITY_INSUFFICIENT: "EXTRACTED_IDENTITY_UNAVAILABLE",
}
_IDENTITY_REASON_CODES = {
    IdentityDecisionState.IDENTITY_DISCREPANCY: "IDENTITY_MISMATCH",
    IdentityDecisionState.IDENTITY_CONFLICTING: "IDENTITY_MISMATCH",
    IdentityDecisionState.IDENTITY_INSUFFICIENT: "IDENTITY_UNAVAILABLE",
}
_SUPPORTED_PRIOR_EXTRACTION_STATUSES = frozenset(
    {"source_only", "quarantined", "review_pending", "ready_for_commit", "committed"}
)
_APPROVED_PROVIDER_TYPES = {
    "aws_textract": AwsTextractExtractionProvider,
    "azure_document_intelligence": AzureDocumentIntelligenceProvider,
    "remote": RemoteExtractionProvider,
    "demo": DemoExtractionProvider,
}


def _is_postgresql_session(db: AsyncSession) -> bool:
    if not isinstance(db, AsyncSession):
        return False
    bind = db.get_bind()
    return getattr(getattr(bind, "dialect", None), "name", None) == "postgresql"


def _validated_provider_result(
    result: object,
    *,
    extractor: object,
    configured_provider: str,
    asynchronous: bool = False,
) -> ExtractionProviderResult:
    """Validate adapter execution provenance before clinical interpretation.

    A result envelope is ordinary constructible Python data.  Its authority is
    derived here from the configured checked-in adapter instance that the
    factory selected and actually invoked, never from a token or payload field.
    """

    expected_type = (
        AsyncTextractProvider
        if asynchronous and configured_provider == "aws_textract"
        else _APPROVED_PROVIDER_TYPES.get(configured_provider)
    )
    if (
        expected_type is None
        or not isinstance(extractor, expected_type)
        or not isinstance(result, ExtractionProviderResult)
        or result.response_complete is not True
        or result.provider_adapter != extractor.adapter_identity
        or result.provider_contract_version != extractor.contract_version
    ):
        raise ProviderResponseError("Extraction result failed adapter validation")

    if not isinstance(result.document, ExtractedMedicalDocument):
        raise ProviderResponseError("Extraction result failed adapter validation")
    traces = result.provider_attempt_traces
    if any(
        trace.provider_adapter != extractor.adapter_identity
        or trace.provider_contract_version != extractor.contract_version
        for trace in traces
    ) or (traces and traces[-1].outcome.value != "SUCCEEDED"):
        raise ProviderResponseError("Extraction result failed adapter validation")

    evidence_pairs = {
        (item.provider_name, item.provider_api_version)
        for item in result.document.field_evidence
    }
    if len(evidence_pairs) > 1:
        raise ProviderResponseError("Extraction result failed adapter validation")
    if evidence_pairs:
        provider_name, model_version = next(iter(evidence_pairs))
        if (
            extractor.adapter_identity != "demo"
            and provider_name != extractor.adapter_identity
        ):
            raise ProviderResponseError("Extraction result failed adapter validation")
        if model_version != result.provider_model_version:
            raise ProviderResponseError("Extraction result failed adapter validation")
    return result


class ExtractionEvidenceInstanceCollision(RuntimeError):
    """A persisted evidence ID is bound to a different immutable instance."""


def _is_candidate_evidence_unique_violation(exc: BaseException) -> bool:
    """Recognize only the PostgreSQL evidence-ID uniqueness violation.

    SQLAlchemy may wrap the asyncpg exception, while asyncpg exposes the
    constraint directly (and some adapters expose it through ``diag``).
    Reconciliation is permitted only when both structured PostgreSQL markers
    are present; human-readable exception text is intentionally ignored.
    """
    candidates: list[BaseException] = []
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending and len(candidates) < 4:
        current = pending.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        candidates.append(current)
        pending.extend(
            getattr(current, name, None)
            for name in ("orig", "__cause__", "__context__")
        )
    for candidate in candidates:
        sqlstate = next(
            (
                getattr(candidate, name, None)
                for name in ("sqlstate", "pgcode", "code")
                if getattr(candidate, name, None) is not None
            ),
            None,
        )
        diagnostic = getattr(candidate, "diag", None)
        constraint_name = getattr(candidate, "constraint_name", None) or getattr(
            diagnostic, "constraint_name", None
        )
        if (
            sqlstate == "23505"
            and constraint_name == "extraction_candidates_evidence_id_key"
        ):
            return True
    return False


_CANDIDATE_BINDING_FIELDS = (
    "evidence_id",
    "job_id",
    "source_document_id",
    "patient_id",
    "tenant_id",
    "authorization_provider_id",
    "field_name",
    "clinical_fact_key",
    "provider_name",
    "provider_version",
    "lane",
    "routing_eligible",
    "eligibility_reason_code",
    "eligibility_policy_version",
)


def _candidate_binding_matches(
    existing: ExtractionCandidateRecord,
    candidate: ExtractionCandidateRecord,
) -> bool:
    return all(
        getattr(existing, field, None) == getattr(candidate, field, None)
        for field in _CANDIDATE_BINDING_FIELDS
    )


async def _persist_candidate_idempotently(
    db: AsyncSession, candidate: ExtractionCandidateRecord
) -> bool:
    """Persist one candidate, accepting only an exact same-instance replay.

    The insert occurs inside a savepoint so PostgreSQL's unique constraint is
    the concurrency authority. Only its specific evidence-ID conflict is
    reloaded and compared; all other integrity failures remain failures.
    """
    # Minimal in-memory contract doubles used by pure orchestration tests do
    # not expose SQLAlchemy savepoints; retain their pre-existing append/flush
    # behavior while real AsyncSession instances use the guarded path below.
    if not hasattr(db, "begin_nested"):
        db.add(candidate)
        await db.flush()
        return False

    try:
        async with db.begin_nested():
            db.add(candidate)
            await db.flush()
    except IntegrityError as exc:
        if not _is_candidate_evidence_unique_violation(exc):
            raise
        existing = (
            await db.execute(
                select(ExtractionCandidateRecord)
                .where(ExtractionCandidateRecord.evidence_id == candidate.evidence_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if existing is None:
            raise
        if not _candidate_binding_matches(existing, candidate):
            raise ExtractionEvidenceInstanceCollision("EVIDENCE_INSTANCE_ID_COLLISION")
        return True
    return False


async def _assess_extracted_identity(
    extracted: Any, patient_id: uuid.UUID, db: AsyncSession
) -> IdentityDecision | None:
    """Compare authentic document assertions without retaining their values."""
    assertions: dict[str, list[str]] = {}
    field_evidence = getattr(extracted, "field_evidence", ()) or ()
    for field_name in _IDENTITY_FIELDS:
        authentic_values = [
            str(item.raw_value).strip()
            for item in field_evidence
            if item.canonical_field_name == field_name and str(item.raw_value).strip()
        ]
        if authentic_values:
            assertions[field_name] = authentic_values
            continue
        summary_value = str(getattr(extracted, field_name, None) or "").strip()
        if summary_value:
            assertions[field_name] = [summary_value]
    if not assertions:
        return None

    row = (
        await db.execute(
            select(NexaVault)
            .where(NexaVault.masked_internal_id == str(patient_id))
            .limit(1)
        )
    ).scalar_one_or_none()

    field_statuses: dict[str, IdentityFieldStatus] = {}
    kms = None
    for field_name, extracted_values in assertions.items():
        stored = getattr(row, field_name, None) if row is not None else None
        if not stored:
            field_statuses[field_name] = IdentityFieldStatus.MISSING
            continue
        if kms is None:
            kms = get_encryption_provider()
        canonical = await kms.decrypt_field(
            str(patient_id),
            field_name,
            EncryptedField.deserialize(stored, field_name),
            db,
        )
        normalized_canonical = re.sub(r"[^a-z0-9]", "", canonical.casefold())
        if not normalized_canonical:
            field_statuses[field_name] = IdentityFieldStatus.MISSING
            continue
        comparisons = [
            secrets.compare_digest(
                normalized_canonical,
                re.sub(r"[^a-z0-9]", "", value.casefold()),
            )
            for value in extracted_values
        ]
        if all(comparisons):
            field_statuses[field_name] = IdentityFieldStatus.EXACT
        elif any(comparisons):
            field_statuses[field_name] = IdentityFieldStatus.CONFLICTING
        else:
            field_statuses[field_name] = IdentityFieldStatus.NONMATCHING

    return decide_identity_state(
        authoritative_context_present=True,
        field_statuses=field_statuses,
    )


def _candidate_fields(document: Any) -> list[dict[str, Any]]:
    """Convert clinical arrays only; OCR identity is never a chart candidate."""

    if document.field_evidence:
        from app.ai.semantic_evidence import group_semantic_candidates

        candidates: list[dict[str, Any]] = []
        for candidate in group_semantic_candidates(document.field_evidence):
            if candidate.representative.canonical_field_name in {
                "patient_name",
                "phone",
                "aadhaar_abha_id",
            }:
                continue
            try:
                classification = classify_semantic_candidate(candidate)
                classification_failed = False
            except Exception:
                classification = CandidateEligibility.INELIGIBLE_CLASSIFICATION_FAILED
                classification_failed = True
            eligible = classification is CandidateEligibility.ELIGIBLE
            candidates.append(
                {
                    "field_name": candidate.representative.canonical_field_name,
                    "raw_value": candidate.representative.raw_value,
                    "provider_evidence": candidate.representative,
                    "semantic_candidate": candidate,
                    "clinical_fact_key": clinical_fact_key(
                        candidate.representative.canonical_field_name,
                        candidate.representative.trusted_clinical_fact_id,
                    ),
                    "routing_eligible": eligible,
                    "eligibility_reason_code": (
                        None if eligible else classification.value
                    ),
                    "eligibility_policy_version": CANDIDATE_ELIGIBILITY_POLICY_VERSION,
                    "eligibility_classification_failed": classification_failed,
                }
            )
        return candidates

    candidates = []
    candidates.extend(
        {"field_name": "diagnosis", "raw_value": str(value)}
        for value in document.diagnoses
    )
    candidates.extend(
        {"field_name": "lab_result", "raw_value": str(value)}
        for value in document.lab_results
    )
    candidates.extend(
        {"field_name": "medication", "raw_value": str(value)}
        for value in document.prescriptions
    )
    return candidates


def _eligibility_counts(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    ineligible = [item for item in candidates if not item.get("routing_eligible", True)]
    by_reason: dict[str, int] = {}
    for item in ineligible:
        reason = item.get("eligibility_reason_code")
        if isinstance(reason, str):
            by_reason[reason] = by_reason.get(reason, 0) + 1
    return {
        "eligible_candidate_count": len(candidates) - len(ineligible),
        "ineligible_candidate_count": len(ineligible),
        "ineligible_count_by_reason": dict(sorted(by_reason.items())),
    }


def _candidate_fact_value(item: dict[str, Any]) -> tuple[str, str | None]:
    """Compare only exact provider assertions; never infer clinical equivalence."""
    evidence = item.get("provider_evidence")
    if evidence is None:
        return (str(item["raw_value"]), None)
    value = evidence.normalized_value or evidence.raw_value
    unit = evidence.normalized_unit or evidence.raw_unit
    return (value, unit)


def _mark_conflicting_evidence(
    candidates: list[dict[str, Any]], evidence_records: list[Any]
) -> dict[str, list[int]]:
    groups: dict[str, list[int]] = {}
    for index, item in enumerate(candidates):
        key = item.get("clinical_fact_key")
        if key:
            groups.setdefault(key, []).append(index)
    conflicts: dict[str, list[int]] = {}
    for key, indexes in groups.items():
        if len({_candidate_fact_value(candidates[index]) for index in indexes}) < 2:
            continue
        conflicts[key] = indexes
        for index in indexes:
            evidence = evidence_records[index]
            issues = set(evidence.clinical_value.issues)
            issues.add(EvidenceIssue.CLINICAL_VALUE_AMBIGUOUS)
            evidence_records[index] = evidence.model_copy(
                update={
                    "clinical_value": evidence.clinical_value.model_copy(
                        update={"issues": frozenset(issues)}
                    )
                }
            )
    # Different same-field assertions without one shared explicit fact key are
    # review ambiguity, not a proven durable conflict. Mark every observation
    # without guessing that repeated measurements represent the same fact.
    by_field: dict[str, list[int]] = {}
    for index, item in enumerate(candidates):
        by_field.setdefault(str(item["field_name"]), []).append(index)
    conflict_member_indexes = {
        index for indexes in conflicts.values() for index in indexes
    }
    for indexes in by_field.values():
        if len({_candidate_fact_value(candidates[index]) for index in indexes}) < 2:
            continue
        keys = {candidates[index].get("clinical_fact_key") for index in indexes}
        if len(keys) == 1 and None not in keys:
            continue
        for index in indexes:
            if index in conflict_member_indexes:
                continue
            evidence = evidence_records[index]
            issues = set(evidence.clinical_value.issues)
            issues.add(EvidenceIssue.CLINICAL_VALUE_AMBIGUOUS)
            evidence_records[index] = evidence.model_copy(
                update={
                    "clinical_value": evidence.clinical_value.model_copy(
                        update={"issues": frozenset(issues)}
                    )
                }
            )
    return conflicts


async def _resolve_source_predecessors(
    db: AsyncSession,
    *,
    job: ExtractionJob,
    candidates: list[dict[str, Any]],
) -> list[
    tuple[
        str | None,
        str | None,
        str | None,
        frozenset[EvidenceIssue],
        ExtractionCandidateRecord | None,
    ]
]:
    # Pure orchestration doubles do not implement relational source graphs.
    if not hasattr(db, "begin_nested"):
        return [(None, None, None, frozenset(), None) for _ in candidates]
    relation = (
        await db.execute(
            select(DocumentSourceRelationshipRecord).where(
                DocumentSourceRelationshipRecord.source_document_id == job.document_id
            )
        )
    ).scalar_one_or_none()
    empty = [(None, None, None, frozenset(), None) for _ in candidates]
    if relation is None:
        return empty
    if relation.tenant_id != job.tenant_id or relation.patient_id != job.patient_id:
        return [
            (None, None, None, frozenset({EvidenceIssue.SUPERSESSION_UNRESOLVED}), None)
            for _ in candidates
        ]

    resolved = []
    for item in candidates:
        key = item.get("clinical_fact_key")
        prior_graph = []
        if key:
            prior_graph = (
                await db.execute(
                    select(ExtractionCandidateRecord, ExtractionDecisionRecord)
                    .join(
                        ExtractionJob,
                        ExtractionJob.id == ExtractionCandidateRecord.job_id,
                    )
                    .join(
                        ExtractionDecisionRecord,
                        and_(
                            ExtractionDecisionRecord.evidence_id
                            == ExtractionCandidateRecord.evidence_id,
                            ExtractionDecisionRecord.job_id
                            == ExtractionCandidateRecord.job_id,
                            ExtractionDecisionRecord.source_document_id
                            == ExtractionCandidateRecord.source_document_id,
                            ExtractionDecisionRecord.tenant_id
                            == ExtractionCandidateRecord.tenant_id,
                            ExtractionDecisionRecord.patient_id
                            == ExtractionCandidateRecord.patient_id,
                        ),
                    )
                    .where(
                        ExtractionCandidateRecord.source_document_id
                        == relation.related_document_id,
                        ExtractionCandidateRecord.tenant_id == job.tenant_id,
                        ExtractionCandidateRecord.patient_id == job.patient_id,
                        ExtractionCandidateRecord.clinical_fact_key == key,
                        ExtractionJob.document_id == relation.related_document_id,
                        ExtractionJob.tenant_id == job.tenant_id,
                        ExtractionJob.patient_id == job.patient_id,
                        ExtractionJob.status.in_(_SUPPORTED_PRIOR_EXTRACTION_STATUSES),
                        ExtractionDecisionRecord.organization_id == job.tenant_id,
                        ExtractionDecisionRecord.lane == ExtractionCandidateRecord.lane,
                        ExtractionDecisionRecord.auto_commit_feature_enabled.is_(False),
                    )
                )
            ).all()
        if len(prior_graph) != 1:
            resolved.append(
                (
                    None,
                    None,
                    None,
                    frozenset({EvidenceIssue.SUPERSESSION_UNRESOLVED}),
                    None,
                )
            )
            continue
        prior_candidate, prior_decision = prior_graph[0]
        earlier_decision_id = None
        supersedes_id = None
        addendum_id = None
        if relation.relation_type == SourceRelationType.SUPERSEDES.value:
            supersedes_id = str(prior_candidate.evidence_id)
            earlier_decision_id = str(prior_decision.id)
        elif relation.relation_type == SourceRelationType.ADDENDUM_TO.value:
            addendum_id = str(prior_candidate.evidence_id)
        else:
            resolved.append(
                (
                    None,
                    None,
                    None,
                    frozenset({EvidenceIssue.SUPERSESSION_UNRESOLVED}),
                    None,
                )
            )
            continue
        resolved.append(
            (
                supersedes_id,
                addendum_id,
                earlier_decision_id,
                frozenset(),
                prior_candidate,
            )
        )
    if _is_postgresql_session(db):
        await enqueue_audit_event(
            db,
            audit_context=AuditContext.for_tenant(
                tenant_id=str(job.tenant_id), domain=AuditDomain.PIPELINE
            ),
            idempotency_key=f"source-relation-processing:{job.id}:{job.attempt_count}",
            actor_id=str(job.authorization_provider_id),
            event_type="SOURCE_RELATION_PROCESSING_DECISION",
            target_id=str(job.id),
            patient_id=str(job.patient_id),
            metadata={
                "relation_type": relation.relation_type,
                "candidate_count": len(candidates),
                "linked_count": sum(not item[3] for item in resolved),
                "unresolved_count": sum(bool(item[3]) for item in resolved),
            },
        )
    return resolved


async def process_extraction_job(job_id: str, db: AsyncSession) -> dict[str, Any]:
    try:
        job_uuid = uuid.UUID(str(job_id))
    except (TypeError, ValueError):
        return {"status": "extraction_failed_terminal", "error_code": "INVALID_JOB_ID"}

    try:
        async with asyncio.timeout(LEASE.total_seconds()):
            return await _process_attempt(job_uuid, db)
    except (LeaseLost, TimeoutError):
        await db.rollback()
        return {"job_id": str(job_uuid), "status": "lease_lost"}


async def _hold_unconfirmed(
    db: AsyncSession, job: ExtractionJob, now: datetime
) -> None:
    job.status = "quarantined"
    job.retryable = False
    job.completed_at = now
    job.error_code = SYNC_UNCONFIRMED
    key = f"extraction:{job.id}:{job.attempt_count}:unconfirmed"
    await enqueue_audit_event(
        db,
        audit_context=AuditContext.for_tenant(
            tenant_id=str(job.tenant_id), domain=AuditDomain.PIPELINE
        ),
        idempotency_key=key,
        actor_id="SYSTEM_PIPELINE",
        event_type="EXTRACTION_JOB_FAILED",
        target_id=str(job.id),
        patient_id=str(job.patient_id),
        status="FAILED",
        metadata={
            "error_code": job.error_code,
            "attempt_count": job.attempt_count,
            "retryable": False,
        },
    )
    # An ignored outbox conflict must not consume the durable in-flight
    # marker. A later lease owner can finish quarantine without dispatch.
    audit = (
        await db.execute(
            text("""SELECT patient_id, payload FROM public.audit_outbox
                WHERE tenant_id=:tenant AND idempotency_key=:key
                  AND actor_id='SYSTEM_PIPELINE' AND event_type='EXTRACTION_JOB_FAILED'
                  AND status IN ('pending','processing','processed') FOR UPDATE"""),
            {"tenant": str(job.tenant_id), "key": key},
        )
    ).one_or_none()
    if (
        audit is None
        or str(audit.patient_id) != str(job.patient_id)
        or audit.payload.get("target_id") != str(job.id)
        or audit.payload.get("status") != "FAILED"
        or audit.payload.get("metadata")
        != {
            "error_code": SYNC_UNCONFIRMED,
            "attempt_count": job.attempt_count,
            "retryable": False,
        }
    ):
        raise LeaseLost
    await db.commit()


async def _process_attempt(job_uuid: uuid.UUID, db: AsyncSession) -> dict[str, Any]:
    job = (
        await db.execute(
            select(ExtractionJob)
            .where(ExtractionJob.id == job_uuid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if job is None:
        return {"status": "extraction_failed_terminal", "error_code": "JOB_NOT_FOUND"}
    if job.status not in DELEGATED_PROCESSING_JOB_STATES or (
        _is_postgresql_session(db)
        and await db.scalar(due_jobs().where(ExtractionJob.id == job_uuid)) is None
    ):
        return {"job_id": str(job.id), "status": job.status, "idempotent": True}
    audit_context = AuditContext.for_tenant(
        tenant_id=str(job.tenant_id),
        domain=AuditDomain.PIPELINE,
    )
    config = get_document_extraction_config()
    now = (
        await db.scalar(select(func.clock_timestamp()))
        if _is_postgresql_session(db)
        else datetime.now(timezone.utc)
    )
    if _is_postgresql_session(db) and job.error_code == SYNC_IN_FLIGHT:
        # The previous owner may have sent bytes before losing its lease or
        # commit acknowledgement. There is no safe remote lookup for this API.
        await _hold_unconfirmed(db, job, now)
        return {
            "job_id": str(job_uuid),
            "status": job.status,
            "error_code": job.error_code,
        }
    if int(job.attempt_count or 0) >= config.job_max_attempts:
        # Includes a process dying during its last permitted execution.
        job.status = "quarantined"
        job.error_code = "PROVIDER_RETRY_EXHAUSTED"
        job.retryable = False
        job.completed_at = now
        await create_retry_exhausted_quarantine(db, job=job, occurred_at=now)
        await db.commit()
        return {
            "job_id": str(job_uuid),
            "status": job.status,
            "error_code": job.error_code,
        }

    try:
        await recheck_delegated_document_processing_trust(job=job, db=db)
    except DelegatedClinicalTrustError as exc:
        quarantined = await quarantine_delegated_clinical_trust_denial(
            db=db,
            job_id=job.id,
            error_code=exc.code,
            expected_attempt=job.attempt_count,
        )
        return {
            "job_id": str(quarantined.id),
            "status": quarantined.status,
            "error_code": quarantined.error_code,
        }

    job.status = "extracting"
    job.processing_started_at = now
    job.completed_at = None
    job.attempt_count = int(job.attempt_count or 0) + 1
    job.error_code = None
    job.retryable = False
    job.extractor_provider = config.provider
    attempt_number = job.attempt_count
    await enqueue_audit_event(
        db,
        audit_context=audit_context,
        patient_id=str(job.patient_id),
        idempotency_key=f"extraction:{job.id}:{attempt_number}:started",
        actor_id=job.uploader_id or "SYSTEM_PIPELINE",
        event_type="EXTRACTION_JOB_STARTED",
        target_id=str(job.id),
        status="STARTED",
        metadata={
            "document_id": str(job.document_id),
            "patient_id": str(job.patient_id),
            "tenant_id": str(job.tenant_id) if job.tenant_id else None,
            "request_id": job.request_id,
            "attempt_count": job.attempt_count,
        },
    )

    await db.commit()

    # Bind query parameters once, before an error rollback expires ORM state.
    source_query = (
        authorized_source_query(job, attempt_number).where(
            ExtractionJob.processing_started_at > func.clock_timestamp() - LEASE
        )
        if _is_postgresql_session(db)
        else None
    )

    async def verify_ownership() -> None:
        if source_query is not None:
            await check_failure_ownership(db, job_uuid, attempt_number, source_query)

    async def reload_for_failure() -> ExtractionJob:
        await db.rollback()
        await verify_ownership()
        return (
            await db.execute(
                select(ExtractionJob)
                .where(ExtractionJob.id == job_uuid)
                .with_for_update()
            )
        ).scalar_one()

    try:
        document = (
            await db.execute(
                select(DocumentStorageRecord).where(
                    DocumentStorageRecord.id == job.document_id
                )
            )
        ).scalar_one_or_none()
        if (
            document is None
            or job.tenant_id is None
            or document.tenant_id != job.tenant_id
            or document.patient_id != job.patient_id
            or document.id != job.document_id
        ):
            raise DocumentStorageError("Document metadata unavailable")
        original = (document.storage_ref, document.content_type, document.content_hash)

        async def authorize_attempt(*, lock: bool = False) -> None:
            if source_query is not None:
                await check_lease(db, job_uuid, attempt_number)
            await recheck_delegated_document_processing_trust(job=job, db=db)
            if source_query is not None:
                # Trust evaluation can await. Fence the operation after it returns.
                query = source_query.with_for_update() if lock else source_query
                current = (await db.execute(query)).one_or_none()
                if current is None:
                    raise LeaseLost
                if tuple(current) != original:
                    raise PatientSourceSafetyError(
                        "SOURCE_INTEGRITY_MISMATCH", retryable=False
                    )

        if async_multipage_eligible(
            provider=config.provider,
            enabled=getattr(config, "async_multipage_enabled", False),
            content_type=document.content_type,
            storage_ref=document.storage_ref,
        ):
            storage = get_document_storage()
            storage_config = get_document_storage_config()
            if storage_config.provider != "s3":
                raise TextractSourceStagingError(
                    "ASYNC_PROVIDER_STORAGE_PROVIDER_UNSUPPORTED"
                )
            stager = TextractSourceStager(
                config=TextractStagingConfig(
                    bucket=storage_config.s3_bucket or "",
                    region=storage_config.s3_region
                    or getattr(config, "aws_region", "ap-south-1"),
                    kms_key_id=storage_config.s3_kms_key_id or "",
                ),
                storage=storage,
                s3_client=getattr(storage, "client", None),
                io_timeout_seconds=getattr(config, "timeout_seconds", 30.0),
            )
            if stager.s3 is None:
                raise TextractSourceStagingError(
                    "ASYNC_PROVIDER_STAGING_CONFIG_INVALID"
                )
            attempt, prepared = await prepare_and_create_provider_attempt(
                db,
                stager=stager,
                job_id=job.id,
                tenant_id=job.tenant_id,
                patient_id=job.patient_id,
                source_document_id=job.document_id,
                job_attempt_number=job.attempt_count,
                before_source_retrieval=authorize_attempt,
            )
            # create_provider_attempt locks the parent. Fence a slow preflight
            # before SUBMITTING can become durable.
            await authorize_attempt(lock=True)
            start_result = await start_async_provider_attempt(
                db,
                provider_attempt_id=attempt.id,
                prepared=prepared,
                stager=stager,
                provider=AsyncTextractProvider(
                    region=getattr(config, "aws_region", "ap-south-1"),
                    timeout_seconds=getattr(config, "timeout_seconds", 30.0),
                ),
                before_provider_submission=authorize_attempt,
            )
            return {
                "job_id": str(job.id),
                "status": "extracting",
                "async_provider_attempt_id": str(start_result.provider_attempt_id),
                "provider_status": start_result.status,
                "provider_job_id": start_result.provider_job_id,
                "expected_page_count": start_result.expected_page_count,
            }
        storage = get_document_storage()
        # The preceding lifecycle and metadata work may await.  Reauthorize at
        # the actual PHI boundary, with no unrelated await before decryption.
        await authorize_attempt()
        document_bytes = await storage.get_document_bytes(
            document.storage_ref,
            tenant_id=str(job.tenant_id),
            patient_id=str(job.patient_id),
        )
        await qualify_patient_source_for_extraction(
            document_bytes,
            mime_type=document.content_type,
            expected_hash=document.content_hash or "",
        )
        extractor = get_medical_document_extractor(config)
        retry_guard = {}
        if isinstance(
            extractor, (AwsTextractExtractionProvider, RemoteExtractionProvider)
        ):

            async def safe_retry(data: bytes = document_bytes) -> None:
                await qualify_patient_source_for_extraction(
                    data,
                    mime_type=document.content_type,
                    expected_hash=document.content_hash or "",
                )
                await authorize_attempt()

            retry_guard["before_retry"] = safe_retry
        external = source_query is not None and config.provider != "demo"
        if external:
            # The locked, durable (job, request, provider, attempt) identity is
            # the fence even if this process dies before observing the reply.
            await authorize_attempt(lock=True)
            await bind_sync_dispatch(db, job, document)
            job.error_code = SYNC_IN_FLIGHT
            await db.commit()
        # Source retrieval and extractor selection may await.  The protected
        # provider submission therefore needs a separate current checkpoint.
        await authorize_attempt()
        try:
            provider_result = await extractor.extract_bytes(
                document_bytes,
                mime_type=document.content_type,
                request_id=str(job.id) if external else (job.request_id or str(job.id)),
                **retry_guard,
            )
        except (DelegatedClinicalTrustError, PatientSourceSafetyError, LeaseLost):
            raise
        except Exception as exc:
            if (
                not external
                or isinstance(exc, (ProviderConnectionError, ProviderThrottledError))
                or (
                    isinstance(exc, DocumentExtractionError)
                    and (
                        exc.upstream_status == 429
                        or (
                            not exc.retryable
                            and config.provider != "azure_document_intelligence"
                        )
                    )
                )
            ):
                raise
            try:
                job = await reload_for_failure()
                if isinstance(exc, DocumentExtractionError):
                    await persist_provider_attempt_events(
                        db, job=job, traces=exc.provider_attempt_traces
                    )
                await _hold_unconfirmed(
                    db, job, await db.scalar(select(func.clock_timestamp()))
                )
            except Exception:
                # Quarantine writes and audit are atomic. Preserve the earlier
                # dispatch fence on rollback or an unknown commit outcome.
                raise LeaseLost from None
            return {
                "job_id": str(job.id),
                "status": job.status,
                "error_code": job.error_code,
                "retryable": False,
            }
        await authorize_attempt(lock=True)
        provider_result = _validated_provider_result(
            provider_result,
            extractor=extractor,
            configured_provider=config.provider,
        )
        del document_bytes
        return await _route_provider_result(
            db,
            job=job,
            document=document,
            provider_result=provider_result,
            audit_context=audit_context,
            authorize_attempt=authorize_attempt,
            asynchronous=False,
        )
    except LeaseLost:
        raise
    except DelegatedClinicalTrustError as exc:
        quarantined = await quarantine_delegated_clinical_trust_denial(
            db=db,
            job_id=job_uuid,
            error_code=exc.code,
            expected_attempt=attempt_number,
            verify_ownership=verify_ownership,
        )
        return {
            "job_id": str(quarantined.id),
            "status": quarantined.status,
            "error_code": quarantined.error_code,
            "retryable": False,
        }
    except DelegatedClinicalTrustQuarantineUnavailable:
        # The outbox is part of the fail-closed denial boundary.  A caller may
        # retry the worker, but it must never continue protected processing.
        raise
    except PatientSourceSafetyError as exc:
        job = await reload_for_failure()
        job.retryable = exc.retryable and job.attempt_count < config.job_max_attempts
        job.status = "extraction_failed_retryable" if job.retryable else "quarantined"
        job.error_code = exc.code
        if exc.retryable and not job.retryable:
            await create_retry_exhausted_quarantine(
                db, job=job, occurred_at=datetime.now(timezone.utc)
            )
    except EncryptionError:
        job = await reload_for_failure()
        job.status = "validation_failed"
        job.error_code = "IDENTITY_VALIDATION_UNAVAILABLE"
        job.retryable = False
    except DocumentExtractionError as exc:
        job = await reload_for_failure()
        await persist_provider_attempt_events(
            db,
            job=job,
            traces=exc.provider_attempt_traces,
        )
        exhausted = exc.retryable and job.attempt_count >= config.job_max_attempts
        job.status = (
            "quarantined"
            if exhausted
            else "extraction_failed_retryable"
            if exc.retryable
            else "extraction_failed_terminal"
        )
        job.error_code = exc.error_code
        job.retryable = exc.retryable and not exhausted
        if exhausted:
            await create_retry_exhausted_quarantine(
                db, job=job, occurred_at=datetime.now(timezone.utc)
            )
    except DocumentStorageError:
        job = await reload_for_failure()
        job.status = "extraction_failed_terminal"
        job.error_code = "DOCUMENT_STORAGE_UNAVAILABLE"
        job.retryable = False
    except TextractSourceStagingError as exc:
        job = await reload_for_failure()
        job.status = "extraction_failed_terminal"
        job.error_code = exc.code
        job.retryable = False
    except ExtractionEvidenceInstanceCollision:
        job = await reload_for_failure()
        job.status = "extraction_failed_terminal"
        job.error_code = "EVIDENCE_INSTANCE_ID_COLLISION"
        job.retryable = False
    except ExtractionAttemptEventCollision:
        job = await reload_for_failure()
        job.status = "extraction_failed_terminal"
        job.error_code = "EXTRACTION_ATTEMPT_EVENT_COLLISION"
        job.retryable = False
    except Exception as exc:
        job = await reload_for_failure()
        log_safe_exception(
            logger,
            exc,
            subsystem="extraction",
            operation="extraction_job_processing",
            fields={"job_id": str(job.id), "request_id": job.request_id},
        )
        job.status = "extraction_failed_terminal"
        job.error_code = "EXTRACTION_INTERNAL_ERROR"
        job.retryable = False

    job.completed_at = (
        await db.scalar(select(func.clock_timestamp()))
        if _is_postgresql_session(db)
        else datetime.now(timezone.utc)
    )
    await enqueue_audit_event(
        db,
        audit_context=audit_context,
        patient_id=str(job.patient_id),
        idempotency_key=f"extraction:{job.id}:{attempt_number}:failed",
        actor_id=job.uploader_id or "SYSTEM_PIPELINE",
        event_type="EXTRACTION_JOB_FAILED",
        target_id=str(job.id),
        status="FAILED",
        metadata={
            "patient_id": str(job.patient_id),
            "tenant_id": str(job.tenant_id) if job.tenant_id else None,
            "request_id": job.request_id,
            "error_code": job.error_code,
            "retryable": job.retryable,
            "attempt_count": job.attempt_count,
        },
    )
    await db.commit()
    return {
        "job_id": str(job.id),
        "status": job.status,
        "error_code": job.error_code,
        "retryable": job.retryable,
    }


async def publish_async_result(
    db: AsyncSession,
    *,
    job: ExtractionJob,
    document: DocumentStorageRecord,
    provider: AsyncTextractProvider,
    result: ExtractionProviderResult,
    authorize_attempt,
) -> None:
    """Called only under the current retrieval claim and parent row lock."""
    result = _validated_provider_result(
        result,
        extractor=provider,
        configured_provider="aws_textract",
        asynchronous=True,
    )
    await _route_provider_result(
        db,
        job=job,
        document=document,
        provider_result=result,
        authorize_attempt=authorize_attempt,
        audit_context=AuditContext.for_tenant(
            tenant_id=str(job.tenant_id), domain=AuditDomain.PIPELINE
        ),
        asynchronous=True,
    )


async def _route_provider_result(
    db: AsyncSession,
    *,
    job: ExtractionJob,
    document: DocumentStorageRecord,
    provider_result: ExtractionProviderResult,
    audit_context: AuditContext,
    authorize_attempt,
    asynchronous: bool,
) -> dict[str, Any]:
    """One evidence, identity, consent, adjudication and audit path for both adapters."""
    extracted = provider_result.document
    await persist_provider_attempt_events(
        db,
        job=job,
        traces=provider_result.provider_attempt_traces,
    )
    job.extractor_provider = provider_result.provider_adapter
    job.extractor_version = provider_result.provider_model_version
    if not asynchronous:
        # Async completion, evidence and parent must share a single commit.
        await db.commit()
        if _is_postgresql_session(db):
            await authorize_attempt(lock=True)
    identity_decision = await _assess_extracted_identity(extracted, job.patient_id, db)
    identity_state = identity_decision.state if identity_decision else None
    identity_quarantine = (
        identity_state is not None
        and identity_state is not IdentityDecisionState.IDENTITY_CONFIRMED
    )
    identity_error_code = (
        _IDENTITY_ERROR_CODES.get(identity_state) if identity_state else None
    )
    identity_reason_code = (
        _IDENTITY_REASON_CODES.get(identity_state) if identity_state else None
    )

    consent_active = False
    try:
        if all(
            (
                job.consent_request_id,
                job.authorization_provider_id,
                job.tenant_id,
            )
        ):
            consent_active = (
                await validate_live_document_processing_request(
                    request_id=str(job.consent_request_id),
                    patient_id=str(job.patient_id),
                    provider_id=str(job.authorization_provider_id),
                    hospital_id=str(job.tenant_id),
                )
                is not None
            )
    except ApprovedAccessStoreUnavailable:
        consent_active = False

    erasure_clear = False
    try:
        await check_erasure_registry(str(job.patient_id), db)
        erasure_clear = True
    except Exception:
        erasure_clear = False

    await recheck_delegated_document_processing_trust(job=job, db=db)

    # Keep the parent in its leased state until the routing transaction
    # is ready to publish. Intermediate work is never a completed result.
    candidates = _candidate_fields(extracted)
    eligibility_counts = _eligibility_counts(candidates)
    extracted_at = datetime.now(timezone.utc)
    source_predecessors = await _resolve_source_predecessors(
        db, job=job, candidates=candidates
    )
    evidence_records = []
    earlier_decision_ids: list[str | None] = []
    prior_candidates: list[ExtractionCandidateRecord | None] = []
    for item, predecessor in zip(candidates, source_predecessors, strict=True):
        (
            supersedes_id,
            addendum_id,
            earlier_decision_id,
            lifecycle_issues,
            prior_candidate,
        ) = predecessor
        earlier_decision_ids.append(earlier_decision_id)
        prior_candidates.append(prior_candidate)
        evidence_records.append(
            adapt_current_extracted_field(
                document=extracted,
                field_name=item["field_name"],
                raw_value=item["raw_value"],
                provider_evidence=item.get("provider_evidence"),
                binding=CurrentExtractionBinding(
                    patient_id=str(job.patient_id),
                    tenant_id=str(job.tenant_id),
                    organization_id=str(job.tenant_id),
                    source_document_id=str(job.document_id),
                    source_document_hash=document.content_hash,
                    ingestion_id=str(document.id),
                    job_id=str(job.id),
                    workflow_id=job.consent_request_id,
                    request_id=job.request_id,
                    attempt_number=job.attempt_count,
                    attempt_id=f"{job.id}:{job.attempt_count}",
                    created_at=job.created_at,
                    extracted_at=extracted_at,
                    source_received_at=document.uploaded_at,
                    provider_name=provider_result.provider_adapter,
                    model_name=None,
                    model_version=job.extractor_version,
                    consent_reference=job.consent_request_id,
                    consent_state=(
                        SnapshotState.ACTIVE
                        if consent_active
                        else SnapshotState.INACTIVE
                    ),
                    erasure_state=(
                        SnapshotState.NOT_REQUESTED
                        if erasure_clear
                        else SnapshotState.IN_PROGRESS
                    ),
                    document_identity_state=identity_state,
                    supersedes_evidence_id=supersedes_id,
                    addendum_to_evidence_id=addendum_id,
                    lifecycle_issues=lifecycle_issues,
                ),
            )
        )

    conflict_groups = _mark_conflicting_evidence(candidates, evidence_records)
    kms = get_encryption_provider()
    cross_source_conflicts: dict[str, tuple[int, ExtractionCandidateRecord]] = {}
    for index, prior_candidate in enumerate(prior_candidates):
        if prior_candidate is None:
            continue
        prior_raw = await kms.decrypt_field(
            str(job.patient_id),
            f"extraction_candidate_value:{prior_candidate.evidence_id}",
            EncryptedField.deserialize(
                prior_candidate.encrypted_raw_value,
                f"extraction_candidate_value:{prior_candidate.evidence_id}",
            ),
            db,
        )
        if prior_raw == evidence_records[index].clinical_value.raw_value:
            continue
        key = candidates[index].get("clinical_fact_key")
        if key:
            cross_source_conflicts[key] = (index, prior_candidate)
            evidence = evidence_records[index]
            issues = set(evidence.clinical_value.issues)
            issues.add(EvidenceIssue.CLINICAL_VALUE_AMBIGUOUS)
            evidence_records[index] = evidence.model_copy(
                update={
                    "clinical_value": evidence.clinical_value.model_copy(
                        update={"issues": frozenset(issues)}
                    )
                }
            )

    if not evidence_records:
        await authorize_attempt()
        job.status = (
            "quarantined"
            if identity_quarantine
            else ("source_only" if consent_active and erasure_clear else "quarantined")
        )
        job.error_code = None
        if job.status == "quarantined":
            job.error_code = (
                identity_error_code or "LIVE_PROCESSING_AUTHORIZATION_BLOCKED"
            )
        job.completed_at = datetime.now(timezone.utc)
        await enqueue_audit_event(
            db,
            audit_context=audit_context,
            idempotency_key=f"extraction:{job.id}:{job.attempt_count}:empty-source",
            actor_id=job.uploader_id or "SYSTEM_PIPELINE",
            event_type="EXTRACTION_JOB_ROUTED",
            target_id=str(job.id),
            patient_id=str(job.patient_id),
            metadata={
                "job_id": str(job.id),
                "document_id": str(job.document_id),
                "lane": (
                    "SOURCE_ONLY" if job.status == "source_only" else "QUARANTINE"
                ),
                "reason_code": identity_reason_code,
                "identity_state": identity_state.value if identity_state else None,
                "candidate_count": 0,
                "eligible_candidate_count": eligibility_counts[
                    "eligible_candidate_count"
                ],
                "ineligible_candidate_count": eligibility_counts[
                    "ineligible_candidate_count"
                ],
                "ineligible_count_by_reason": eligibility_counts[
                    "ineligible_count_by_reason"
                ],
            },
        )
        await db.commit()
        return {
            "job_id": str(job.id),
            "status": job.status,
            "source_only_count": 0,
            **eligibility_counts,
        }

    results = []
    routed_at = datetime.now(timezone.utc)
    for item, evidence, earlier_decision_id in zip(
        candidates, evidence_records, earlier_decision_ids, strict=True
    ):
        policy = ExtractionDecisionPolicy(
            patient_id=str(job.patient_id),
            tenant_id=str(job.tenant_id),
            organization_id=str(job.tenant_id),
            source_document_id=str(job.document_id),
            evidence_id=evidence.evidence_id,
            job_id=str(job.id),
            workflow_id=str(job.consent_request_id),
            request_id=str(job.request_id),
            attempt_id=f"{job.id}:{job.attempt_count}",
            force_quarantine=item.get("eligibility_classification_failed", False),
        )
        results.append(
            await evaluate_and_persist_lane(
                db,
                evidence=evidence,
                policy=policy,
                job=job,
                audit_context=audit_context,
                actor_id=job.uploader_id or "SYSTEM_PIPELINE",
                evaluated_at=routed_at,
                quarantine_review_deadline=(
                    routed_at
                    if identity_quarantine or not consent_active or not erasure_clear
                    else None
                ),
                earlier_decision_id=earlier_decision_id,
            )
        )

    persisted_candidates: dict[int, ExtractionCandidateRecord] = {}
    for index, (item, evidence, result) in enumerate(
        zip(candidates, evidence_records, results, strict=True)
    ):
        if item.get("provider_evidence") is None:
            continue
        evidence_uuid = uuid.UUID(evidence.evidence_id)
        value_context = f"extraction_candidate_value:{evidence.evidence_id}"
        source_context = f"extraction_candidate_source:{evidence.evidence_id}"
        encrypted_value = await kms.encrypt_field(
            str(job.patient_id),
            value_context,
            evidence.clinical_value.raw_value,
            db,
        )
        encrypted_source = None
        if evidence.visual.source_text:
            encrypted_source = await kms.encrypt_field(
                str(job.patient_id),
                source_context,
                evidence.visual.source_text,
                db,
            )
        bbox = evidence.visual.bounding_box
        candidate_row = ExtractionCandidateRecord(
            id=uuid.uuid4(),
            evidence_id=evidence_uuid,
            job_id=job.id,
            source_document_id=job.document_id,
            patient_id=job.patient_id,
            tenant_id=job.tenant_id,
            authorization_provider_id=str(job.authorization_provider_id),
            field_name=evidence.clinical_value.field_name,
            clinical_fact_key=item.get("clinical_fact_key"),
            encrypted_raw_value=encrypted_value.serialize(),
            encrypted_source_text=(
                encrypted_source.serialize() if encrypted_source else None
            ),
            source_page=evidence.visual.page_number,
            source_bbox=(
                [bbox.left, bbox.top, bbox.right, bbox.bottom] if bbox else None
            ),
            field_confidence=evidence.model.field_confidence,
            document_confidence=evidence.model.document_confidence,
            provider_name=evidence.model.provider_name or "unknown",
            provider_version=evidence.model.model_version or "unknown",
            extracted_at=evidence.model.extracted_at,
            evidence_complete=evidence.visual_evidence_complete,
            lane=result.routing.lane,
            reason_codes=list(result.decision.reason_codes),
            routing_eligible=item.get("routing_eligible", True),
            eligibility_reason_code=item.get("eligibility_reason_code"),
            eligibility_policy_version=item.get(
                "eligibility_policy_version",
                CANDIDATE_ELIGIBILITY_POLICY_VERSION,
            ),
            created_at=routed_at,
        )
        idempotent_candidate = await _persist_candidate_idempotently(
            db,
            candidate_row,
        )
        if idempotent_candidate:
            candidate_row = (
                await db.execute(
                    select(ExtractionCandidateRecord).where(
                        ExtractionCandidateRecord.evidence_id == evidence_uuid
                    )
                )
            ).scalar_one()
        persisted_candidates[index] = candidate_row

    for fact_key, indexes in conflict_groups.items():
        member_rows = [persisted_candidates[index] for index in indexes]
        await persist_conflict_set(
            db,
            tenant_id=job.tenant_id,
            patient_id=job.patient_id,
            job_id=job.id,
            source_document_id=job.document_id,
            field_name=member_rows[0].field_name,
            fact_key=fact_key,
            candidates=member_rows,
            created_at=routed_at,
        )
    for fact_key, (index, prior_candidate) in cross_source_conflicts.items():
        current_candidate = persisted_candidates[index]
        await persist_conflict_set(
            db,
            tenant_id=job.tenant_id,
            patient_id=job.patient_id,
            job_id=job.id,
            source_document_id=job.document_id,
            field_name=current_candidate.field_name,
            fact_key=fact_key,
            candidates=[prior_candidate, current_candidate],
            created_at=routed_at,
            related_document_id=prior_candidate.source_document_id,
        )

    quarantine_count = sum(result.routing.lane == "QUARANTINE" for result in results)
    source_only_count = sum(result.routing.lane == "SOURCE_ONLY" for result in results)
    await authorize_attempt()
    job.status = "quarantined" if quarantine_count else "source_only"
    job.error_code = (
        identity_error_code
        if identity_quarantine
        else "EXTRACTION_EVIDENCE_QUARANTINED"
        if quarantine_count
        else None
    )
    job.completed_at = routed_at
    await enqueue_audit_event(
        db,
        audit_context=audit_context,
        idempotency_key=f"extraction:{job.id}:{job.attempt_count}:routed",
        actor_id=job.uploader_id or "SYSTEM_PIPELINE",
        event_type="EXTRACTION_JOB_ROUTED",
        target_id=str(job.id),
        patient_id=str(job.patient_id),
        metadata={
            "job_id": str(job.id),
            "document_id": str(job.document_id),
            "status": job.status,
            "lane": "QUARANTINE" if quarantine_count else "SOURCE_ONLY",
            "candidate_count": len(candidates),
            "source_only_count": source_only_count,
            "quarantine_count": quarantine_count,
            "identity_state": identity_state.value if identity_state else None,
            "reason_code": identity_reason_code,
            **eligibility_counts,
        },
    )
    await db.commit()
    return {
        "job_id": str(job.id),
        "status": job.status,
        "source_only_count": source_only_count,
        "quarantine_count": quarantine_count,
        **eligibility_counts,
    }
