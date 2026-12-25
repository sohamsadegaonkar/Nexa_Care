"""Consent-scoped patient reconstruction routes for Nexa Care V2."""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, JsonValue
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v2.patient_external_record_routes import (
    router as patient_external_record_router,
)
from app.core.consent_gate import require_record_access_active
from app.core.database import get_db_session
from app.core.dependencies import (
    require_clinical_capability,
    require_role,
)
from app.models.provider_context import ProviderContext
from app.models.shards import NexaClinical, NexaVault
from app.observability.audit_ledger import append_audit_log_or_503
from app.observability.safe_exceptions import log_safe_exception
from app.security.audit_context import AuditDomain, current_audit_context
from app.security.clinical_categories import (
    UnsupportedClinicalCategoryError,
    parse_clinical_categories,
)
from app.security.provider_capabilities import ClinicalCapability
import app.services.consent_engine as consent_engine
from app.services.consent_engine import get_consent_redis_client
from app.services.consent_gated_crypto import EncryptionProvider, consent_gated_decrypt
from app.services.crypto_kms import get_encryption_provider
from app.services.emergency_summary_service import build_emergency_summary
from app.services.patient_external_record_lifecycle import (
    PatientExternalSourceErasureUnavailable,
    delete_patient_external_record_sources,
)
from app.services.sharding import decrypt_vault_field

logger = logging.getLogger("nexa_logger")

router = APIRouter(prefix="/api/v2/patient", tags=["patient"])
router.include_router(patient_external_record_router)


async def get_kms_provider() -> EncryptionProvider:
    """Resolve the same configured envelope-encryption provider used elsewhere."""
    return get_encryption_provider()


class ErasureRequest(BaseModel):
    confirmation: str
    reason: str


class ErasureResponse(BaseModel):
    status: str
    patient_id: str
    assurance_level: str
    wrapping_key_type: str
    operator_action_required: bool
    historical_backup_irrecoverability_proven: bool


def _merge_non_null_fields(
    base: dict[str, Any], values: dict[str, Any]
) -> dict[str, Any]:
    """Return a copy containing only non-null shard fields."""

    merged = dict(base)
    for key, value in values.items():
        if value is not None:
            merged[key] = value
    return merged


def _pii_payload(row: NexaVault) -> dict[str, Any]:
    """Build an identity-only payload without clinical fields."""

    return _merge_non_null_fields(
        {},
        {
            "patient_name": row.patient_name,
            "phone": row.phone,
            "aadhaar_abha_id": row.aadhaar_abha_id,
        },
    )


def _clinical_payload(row: NexaClinical) -> dict[str, Any]:
    """Build a clinical-only payload without identity fields."""

    clinical_data = row.clinical_data if isinstance(row.clinical_data, dict) else {}
    return _merge_non_null_fields(
        clinical_data,
        {
            "diagnoses": row.diagnoses,
            "lab_results": row.lab_results,
            "prescriptions": row.prescriptions,
        },
    )


async def _fetch_pii_shard(patient_id: str, db: AsyncSession) -> dict[str, Any]:
    """Fetch the vault shard for one masked patient identifier."""

    try:
        result = await db.execute(
            select(NexaVault).where(NexaVault.masked_internal_id == patient_id).limit(1)
        )
    except SQLAlchemyError as exc:
        log_safe_exception(
            logger, exc, subsystem="database", operation="patient_vault_fetch"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Patient identity shard is temporarily unavailable.",
        ) from exc

    row = result.scalars().first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Patient record not found."
        )

    return {
        "patient_name": await decrypt_vault_field(
            patient_id, "patient_name", row.patient_name, db
        ),
        "phone": await decrypt_vault_field(patient_id, "phone", row.phone, db),
        "aadhaar_abha_id": await decrypt_vault_field(
            patient_id, "aadhaar_abha_id", row.aadhaar_abha_id, db
        ),
    }


async def _fetch_clinical_shard(patient_id: str, db: AsyncSession) -> dict[str, Any]:
    """Fetch the clinical shard for one masked patient identifier."""

    try:
        result = await db.execute(
            select(NexaClinical)
            .where(NexaClinical.masked_internal_id == patient_id)
            .limit(1)
        )
    except SQLAlchemyError as exc:
        log_safe_exception(
            logger, exc, subsystem="database", operation="patient_clinical_fetch"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Patient clinical shard is temporarily unavailable.",
        ) from exc

    row = result.scalars().first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Patient record not found."
        )

    return _clinical_payload(row)


def _consent_error(exc: consent_engine.ConsentEngineUnavailable) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Consent service is temporarily unavailable.",
    )


@router.get("/{patient_id}/record", response_model=dict[str, JsonValue])
async def reconstruct_patient_record(
    patient_id: UUID,
    consent_token: str | None = Header(default=None, alias="X-Consent-Token"),
    purpose: str | None = Header(default=None, alias="X-Consent-Purpose"),
    provider: ProviderContext = Depends(
        require_clinical_capability(ClinicalCapability.RECORD_READ)
    ),
    db: AsyncSession = Depends(get_db_session),
    kms: EncryptionProvider = Depends(get_kms_provider),
) -> dict[str, JsonValue]:
    """Reconstruct a patient record only through a scoped Redis capability.

    Atomic consent-gated decryption: Step 1 of Sprint 2 integration.
    """

    patient_id_text = str(patient_id)
    clinician_id = provider.actor_uid
    normalized_purpose = purpose.strip() if purpose else ""

    if not consent_token or not normalized_purpose:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Active consent token and access purpose are required.",
        )

    response = await consent_gated_decrypt(
        patient_id=patient_id_text,
        consent_token=consent_token,
        purpose=normalized_purpose,
        requested_scope="*",
        provider_id=clinician_id,
        hospital_id=str(provider.hospital_id),
        db=db,
        redis=get_consent_redis_client(),
        kms=kms,
        session_binding=provider.session_binding,
    )

    return response


class EmergencySummaryResponse(BaseModel):
    patient_id: str
    categories: dict[str, JsonValue]
    retrieved_at: str


@router.get("/{patient_id}/emergency-summary", response_model=EmergencySummaryResponse)
async def get_emergency_summary(
    patient_id: UUID,
    consent_token: str | None = Header(default=None, alias="X-Consent-Token"),
    provider: ProviderContext = Depends(
        require_clinical_capability(ClinicalCapability.EMERGENCY_ATTEMPT)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> EmergencySummaryResponse:
    """Return only categories authorized by a live break-glass capability."""

    if not consent_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "BREAK_GLASS_TOKEN_REQUIRED"},
        )

    try:
        capability = await consent_engine.validate(
            token=consent_token,
            patient_id=str(patient_id),
            clinician_id=provider.actor_uid,
            purpose="EMERGENCY",
            hospital_id=str(provider.hospital_id),
            session_binding=provider.session_binding,
        )
    except consent_engine.ConsentEngineUnavailable as exc:
        raise _consent_error(exc) from exc

    if capability is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": "BREAK_GLASS_CAPABILITY_INVALID_OR_EXPIRED"},
        )

    if not capability.is_break_glass:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "BREAK_GLASS_CAPABILITY_REQUIRED"},
        )

    try:
        categories = parse_clinical_categories(capability.scope)
    except UnsupportedClinicalCategoryError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": exc.error_code, "category": exc.category},
        ) from exc

    if not categories:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "BREAK_GLASS_CAPABILITY_REQUIRED"},
        )

    await require_record_access_active(db, str(patient_id), provider.actor_uid)
    summary = await build_emergency_summary(patient_id, categories, db)
    response = EmergencySummaryResponse(
        patient_id=summary.patient_id,
        categories=summary.categories,
        retrieved_at=summary.retrieved_at.isoformat(),
    )
    await require_record_access_active(db, str(patient_id), provider.actor_uid)
    # This helper returns None on success and raises on durability failure.
    await append_audit_log_or_503(
        audit_context=current_audit_context(AuditDomain.PATIENT_RECORD),
        actor_uid=provider.actor_uid,
        event_type="BREAK_GLASS_EMERGENCY_SUMMARY_ACCESSED",
        target_id=str(patient_id),
        status="SUCCESS",
        metadata={
            "hospital_id": str(provider.hospital_id),
            "patient_id": str(patient_id),
            "reason_code": capability.reason_code,
            "reason_code_version": capability.reason_code_version,
            "category_protocol_version": capability.category_protocol_version,
            "categories": [c.value for c in categories],
        },
    )
    return response


@router.post("/{patient_id}/erase", response_model=ErasureResponse)
async def erase_patient_data(
    patient_id: UUID,
    payload: ErasureRequest,
    provider: ProviderContext = Depends(require_role("admin")),
    db: AsyncSession = Depends(get_db_session),
    kms: EncryptionProvider = Depends(get_kms_provider),
) -> ErasureResponse:
    """Trigger cryptographic erasure for a patient (Right to be Forgotten)."""
    patient_id_str = str(patient_id)
    expected_conf = f"ERASE-{patient_id_str}"

    if payload.confirmation != expected_conf:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Erasure confirmation mismatch.",
        )

    from app.observability.audit_ledger import append_audit_log_or_503

    await append_audit_log_or_503(
        audit_context=current_audit_context(AuditDomain.PATIENT_RECORD),
        actor_uid=provider.actor_uid,
        event_type="CRYPTOGRAPHIC_ERASURE_REQUESTED",
        target_id=patient_id_str,
        status="STARTED",
        metadata={"reason_provided": bool(payload.reason.strip())},
    )

    # Establish the canonical erasure tombstone / DEK access block first.
    destroy_succeeded = await kms.destroy_dek(patient_id_str, db)

    from app.models.erasure_tombstone import ErasureStatus, PatientErasureTombstone
    from app.security.erasure_registry import mark_operator_action_required

    # Patient sources use a separate key. Require evidence of an access
    # block before any irreversible storage operation, even on a retry.
    lookup = (
        select(PatientErasureTombstone)
        .where(PatientErasureTombstone.patient_ref == patient_id_str)
        .execution_options(populate_existing=True)
    )
    blocked = {
        ErasureStatus.ACCESS_BLOCKED.value,
        ErasureStatus.KEY_DISABLED.value,
        ErasureStatus.DELETION_SCHEDULED.value,
        ErasureStatus.DESTROYED.value,
    }
    tombstone = (await db.execute(lookup)).scalar_one_or_none()
    cleanup = "not_attempted"
    deleted_source_count = 0
    if destroy_succeeded and tombstone is not None and tombstone.status in blocked:
        try:
            deleted_source_count = await delete_patient_external_record_sources(
                db, patient_id=patient_id_str
            )
            cleanup = "completed"
        except PatientExternalSourceErasureUnavailable:
            # A failed metadata query may have left the transaction aborted.
            await db.rollback()
            cleanup = "operator_action_required"

        # Cleanup may have committed or rolled back. Reload durable state
        # before reporting it, including flags set by another transaction.
        latest = lookup.with_for_update() if cleanup != "completed" else lookup
        tombstone = (await db.execute(latest)).scalar_one_or_none()
        if (
            cleanup == "operator_action_required"
            and tombstone is not None
            and tombstone.status in blocked
            and not tombstone.operator_action_required
        ):
            await mark_operator_action_required(
                db,
                tombstone,
                failure_code="patient_external_source_delete_failed",
                retry_required=True,
            )
            await db.commit()

    known_states = {status.value for status in ErasureStatus}
    lifecycle = (
        tombstone.status
        if tombstone is not None and tombstone.status in known_states
        else "unknown"
    )
    succeeded = (
        destroy_succeeded
        and cleanup == "completed"
        and tombstone is not None
        and tombstone.status in blocked
        and not tombstone.operator_action_required
        and not tombstone.retry_required
    )
    await append_audit_log_or_503(
        audit_context=current_audit_context(AuditDomain.PATIENT_RECORD),
        actor_uid=provider.actor_uid,
        event_type="CRYPTOGRAPHIC_ERASURE_COMPLETED",
        target_id=patient_id_str,
        status="SUCCESS" if succeeded else "OPERATOR_ACTION_REQUIRED",
        metadata={
            "patient_external_source_cleanup": cleanup,
            "deleted_source_count": deleted_source_count,
            "erasure_status": lifecycle,
        },
    )

    return ErasureResponse(
        status=lifecycle,
        patient_id=patient_id_str,
        assurance_level=tombstone.assurance_level if tombstone is not None else "unknown",
        wrapping_key_type=tombstone.wrapping_key_type if tombstone is not None else "unknown",
        operator_action_required=not succeeded,
        # No independent backup inventory or restore evidence is available here.
        historical_backup_irrecoverability_proven=False,
    )
