"""Tenant-scoped audit conflicts cannot stand in for a quarantine decision."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.v2 import pipeline_routes as routes
from app.security.audit_context import AuditContext, AuditDomain, derive_audit_partition
from app.security.document_processing_policy import DocumentProcessingOperation
from app.services import failure_quarantine as quarantine
from app.services.audit_outbox import tenant_audit_matches


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "valid",
        "wrong_partition",
        "wrong_actor",
        "wrong_status",
        "wrong_type",
        "patient",
        "missing",
        "tenant",
        "hospital",
        "domain",
        "extra",
        "numeric",
    ],
)
async def test_exact_quarantine_evidence(change):
    tenant = str(uuid4())
    context = AuditContext.for_tenant(tenant_id=tenant, domain=AuditDomain.PIPELINE)
    row = SimpleNamespace(
        actor_id="SYSTEM_PIPELINE",
        chain_partition=derive_audit_partition(context),
        event_type="EXTRACTION_JOB_FAILED",
        patient_id=None,
        status="pending",
        payload={
            "target_id": "opaque",
            "status": "FAILED",
            "tenant_id": tenant,
            "hospital_id": None,
            "audit_domain": context.domain.value,
            "metadata": {"attempt": 1, "retryable": False},
        },
    )
    if change == "wrong_partition":
        row.chain_partition = "tenant:other:pipeline"
    elif change == "wrong_actor":
        row.actor_id = "other"
    elif change == "wrong_status":
        row.status = "dead_letter"
    elif change == "wrong_type":
        row.event_type = "unrelated"
    elif change == "patient":
        row.patient_id = uuid4()
    elif change == "missing":
        row = None
    elif change == "tenant":
        row.payload["tenant_id"] = "other"
    elif change == "hospital":
        row.payload["hospital_id"] = tenant
    elif change == "domain":
        row.payload["audit_domain"] = "other"
    elif change == "extra":
        row.payload["extra"] = True
    elif change == "numeric":
        row.payload["metadata"]["retryable"] = 0
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: row))
    )
    match = await tenant_audit_matches(
        db,
        audit_context=context,
        idempotency_key="synthetic",
        actor_id="SYSTEM_PIPELINE",
        event_type="EXTRACTION_JOB_FAILED",
        target_id="opaque",
        patient_id=None,
        status="FAILED",
        metadata={"attempt": 1, "retryable": False},
    )
    assert match is (change == "valid")
    statement, params = db.execute.await_args.args
    assert params == {"tenant": tenant, "key": "synthetic"}
    assert "FOR UPDATE" in str(statement)


@pytest.mark.asyncio
@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize(
    "change", ["allowed", "session", "role", "consent", "erasure", "audit"]
)
async def test_legacy_route_revalidates_after_audit(monkeypatch, replay, change):
    tenant, actor = uuid4(), uuid4()
    reviewer = SimpleNamespace(
        actor_uid=str(actor),
        hospital_id=tenant,
        provider=SimpleNamespace(provider_id=actor),
        hospital=SimpleNamespace(hospital_id=tenant),
        affiliation=SimpleNamespace(roles=["clinical_reviewer"]),
    )
    payload = routes.FailureQuarantineDispositionRequest(
        disposition="RETAIN_SOURCE_NO_CLINICAL_COMMIT",
        expected_version=2,
        idempotency_key=uuid4().hex,
    )
    case = SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant,
        job_id=uuid4(),
        patient_id=uuid4(),
        source_document_id=uuid4(),
        reason_code=quarantine.RETRY_EXHAUSTED_REASON,
        review_deadline=None,
        escalated_at=None,
        disposed_at=None,
        disposition_idempotency_key=None,
        status=quarantine.ESCALATED,
        version=2,
    )
    if replay:
        case.status = quarantine.DISPOSED
        case.version = 3
        case.disposed_by_provider_id = actor
        case.disposition = payload.disposition
        case.disposition_idempotency_key = payload.idempotency_key
        case.disposition_request_hash = quarantine._request_hash(
            case_id=case.id, disposition=case.disposition, expected_version=2
        )
    job = SimpleNamespace(
        status="quarantined",
        retryable=False,
        tenant_id=tenant,
        patient_id=case.patient_id,
        document_id=case.source_document_id,
        authorization_provider_id=str(actor),
        consent_request_id=str(uuid4()),
    )
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(one_or_none=lambda: (job, case))
    monkeypatch.setattr(quarantine, "AsyncSession", MagicMock())
    grant = SimpleNamespace(
        allowed_operations=[DocumentProcessingOperation.REVIEW_EXTRACTED_FIELDS.value]
    )
    consent = AsyncMock(return_value=grant)
    erasure = AsyncMock()
    enqueue = AsyncMock()
    authority = AsyncMock(return_value=reviewer)

    async def checked_audit(*args, **kwargs):
        if change == "session":
            authority.side_effect = HTTPException(401)
        elif change == "role":
            authority.return_value = SimpleNamespace(
                affiliation=SimpleNamespace(roles=[])
            )
        elif change == "consent":
            consent.return_value = None
        elif change == "erasure":
            erasure.side_effect = quarantine._PatientErasedSignal
        return change != "audit"

    monkeypatch.setattr(
        quarantine, "validate_live_document_processing_request", consent
    )
    monkeypatch.setattr(quarantine, "check_erasure_registry", erasure)
    monkeypatch.setattr(quarantine, "tenant_audit_matches", checked_audit)
    monkeypatch.setattr(quarantine, "enqueue_audit_event", enqueue)
    monkeypatch.setattr(quarantine, "enforce_current_clinical_capability", authority)
    request = routes.apply_failure_quarantine_terminal_disposition(
        request=SimpleNamespace(),
        case_id=str(case.id),
        payload=payload,
        provider=reviewer,
        db=db,
    )
    if change == "allowed":
        assert (await request)["version"] == 3
        db.commit.assert_awaited_once()
        db.rollback.assert_not_awaited()
        assert consent.await_count == erasure.await_count == 2
    else:
        with pytest.raises(HTTPException) as exc:
            await request
        assert exc.value.status_code == {"session": 401, "audit": 503}.get(change, 403)
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()
    assert enqueue.await_count == int(not replay)
    assert authority.await_count == 1 + int(change != "audit")
