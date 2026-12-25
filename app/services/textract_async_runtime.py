"""Feature-gated orchestration around the A2 lifecycle and A3/A4 adapter.

AWS-specific work lives here; ``provider_job_reconciliation_processor`` stays
provider independent and only applies its typed outcome.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import func, select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.async_textract import (
    ASYNC_TEXTRACT_CONTRACT_VERSION,
    AsyncTextractProvider,
    ControlledS3Location,
)
from app.ai.extractor import (
    DocumentExtractionError,
    ProviderResponseError,
)
from app.models.pipeline import (
    DocumentStorage,
    ExtractionJob,
    ExtractionProviderJobRecord,
)
from app.core.document_processing_gate import (
    DelegatedClinicalTrustError,
    quarantine_delegated_clinical_trust_denial,
    recheck_delegated_document_processing_trust,
)
from app.services.patient_external_record_source_safety import (
    PatientSourceSafetyError,
    qualify_patient_source_for_extraction,
)
from app.services.provider_ingestion_worker import LeaseLost, authorized_source_query
from app.services.provider_object_receipts import STAGE, ObjectReceipt
from app.services.provider_job_lifecycle import (
    ProviderJobLifecycleError,
    ProviderJobStatus,
    ProviderReconciliationClaim,
    ProviderReconciliationOutcome,
    ReconciliationOutcomeType,
    begin_provider_submission,
    bind_submitted_provider_job,
    create_provider_attempt,
    mark_local_wait_expired,
    transition_provider_attempt,
)
from app.services.textract_source_staging import (
    PreparedTextractSource,
    read_staged_source,
    record_staged_source,
    reserve_staged_source,
    TextractSourceStager,
    TextractSourceStagingError,
)

logger = logging.getLogger("nexa_logger")


def async_multipage_eligible(
    *, provider: str, enabled: bool, content_type: str, storage_ref: str
) -> bool:
    """Narrow, fail-closed selection gate for the asynchronous pilot path."""

    return (
        provider == "aws_textract"
        and enabled is True
        and isinstance(content_type, str)
        and content_type.lower().split(";", 1)[0].strip() == "application/pdf"
        and isinstance(storage_ref, str)
        and storage_ref.startswith("s3://")
    )


def deterministic_client_request_token(provider_attempt_id: uuid.UUID | str) -> str:
    """Return a bounded token that can be reconstructed after a lost response."""

    try:
        attempt = (
            provider_attempt_id
            if isinstance(provider_attempt_id, uuid.UUID)
            else uuid.UUID(str(provider_attempt_id))
        )
    except (TypeError, ValueError, AttributeError) as exc:
        raise ProviderJobLifecycleError("ASYNC_PROVIDER_ATTEMPT_NOT_FOUND") from exc
    return f"nexa-{attempt.hex}"


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def provider_request_fingerprint(
    *,
    source_document_id: uuid.UUID | str,
    source_content_hash: str,
    provider_adapter: str = "aws_textract",
    provider_contract_version: str = ASYNC_TEXTRACT_CONTRACT_VERSION,
    staging_bucket: str,
    staging_key: str,
    expected_page_count: int,
) -> str:
    """Canonical, value-free identity of the async provider request."""

    if not isinstance(source_content_hash, str) or len(source_content_hash) != 64:
        raise ProviderJobLifecycleError("ASYNC_PROVIDER_SOURCE_FINGERPRINT_INVALID")
    payload = {
        "adapter": provider_adapter,
        "contract": provider_contract_version,
        "document_id": str(source_document_id),
        "expected_page_count": expected_page_count,
        "features": ["QUERIES", "FORMS", "TABLES"],
        "query_contract": "pilot-v1",
        "source_sha256": source_content_hash.lower(),
        "staging_bucket": staging_bucket,
        "staging_key": staging_key,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return _sha256_text(canonical)


@dataclass(frozen=True, slots=True)
class AsyncStartResult:
    provider_attempt_id: uuid.UUID
    provider_job_id: str | None
    status: str
    expected_page_count: int


BeforeProviderSubmissionGuard = Callable[[], Awaitable[None]]
BeforeSourceRetrievalGuard = Callable[[], Awaitable[None]]


async def _delete_staged_source_without_replacing_denial(
    db: AsyncSession,
    stager: TextractSourceStager,
    *,
    tenant_id: uuid.UUID,
    provider_attempt_id: uuid.UUID,
) -> None:
    """Best-effort cleanup that never turns a security denial into a retry."""

    try:
        await stager.delete(
            db=db, tenant_id=tenant_id, provider_attempt_id=provider_attempt_id
        )
        await db.commit()
    except Exception:  # noqa: BLE001 - cleanup is not an authorization decision
        # A failed connection may also reject rollback. Preserve the denial.
        with suppress(Exception):
            await db.rollback()
        logger.warning("delegated_staging_cleanup_failed")


async def _mark_pre_submission_denial(
    db: AsyncSession,
    *,
    provider_attempt_id: uuid.UUID,
    stager: TextractSourceStager,
) -> None:
    """Terminally stop an unsubmitted attempt and discard its staged source."""

    current = (
        await db.execute(
            select(ExtractionProviderJobRecord)
            .where(ExtractionProviderJobRecord.id == provider_attempt_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if current is not None and current.status == ProviderJobStatus.SUBMITTING.value:
        await transition_provider_attempt(
            db,
            provider_attempt_id=current.id,
            expected_version=current.version,
            target_status=ProviderJobStatus.FAILED_TERMINAL,
        )
        await db.commit()
        await _delete_staged_source_without_replacing_denial(
            db, stager, tenant_id=current.tenant_id, provider_attempt_id=current.id
        )


async def _recheck_attempt_trust(
    db: AsyncSession, *, provider_attempt_id: uuid.UUID
) -> ExtractionJob:
    """Load the authoritative workflow rather than trusting lifecycle claims."""

    attempt = (
        await db.execute(
            select(ExtractionProviderJobRecord).where(
                ExtractionProviderJobRecord.id == provider_attempt_id
            )
        )
    ).scalar_one_or_none()
    job = (
        await db.execute(
            select(ExtractionJob).where(
                ExtractionJob.id == (attempt.job_id if attempt is not None else None)
            )
        )
    ).scalar_one_or_none()
    if job is None:
        raise DelegatedClinicalTrustError("DELEGATED_CLINICAL_WORKFLOW_UNAVAILABLE")
    await recheck_delegated_document_processing_trust(job=job, db=db)
    return job


async def _quarantine_retrieval_denial(
    db: AsyncSession,
    *,
    provider_attempt_id: uuid.UUID,
    job_id: uuid.UUID,
    error_code: str,
    stager: TextractSourceStager,
    verify_ownership: Callable[[], Awaitable[None]],
) -> None:
    """Persist only value-free lifecycle and denial state after trust loss."""

    async def stop_attempt() -> None:
        await verify_ownership()
        current = await db.get(
            ExtractionProviderJobRecord, provider_attempt_id, populate_existing=True
        )
        if current is None or current.job_id != job_id:
            raise LeaseLost
        await transition_provider_attempt(
            db,
            provider_attempt_id=provider_attempt_id,
            expected_version=current.version,
            target_status=ProviderJobStatus.FAILED_TERMINAL,
        )

    # Parent, denial event and terminal provider state share one commit.
    job = await quarantine_delegated_clinical_trust_denial(
        db=db, job_id=job_id, error_code=error_code, verify_ownership=stop_attempt
    )
    await _delete_staged_source_without_replacing_denial(
        db, stager, tenant_id=job.tenant_id, provider_attempt_id=provider_attempt_id
    )


async def prepare_and_create_provider_attempt(
    db: AsyncSession,
    *,
    stager: TextractSourceStager,
    job_id: uuid.UUID,
    tenant_id: uuid.UUID,
    patient_id: uuid.UUID,
    source_document_id: uuid.UUID,
    job_attempt_number: int,
    before_source_retrieval: BeforeSourceRetrievalGuard,
    occurred_at: datetime | None = None,
) -> tuple[ExtractionProviderJobRecord, PreparedTextractSource]:
    """Create the durable attempt only after independent source preflight."""

    existing = (
        await db.execute(
            select(ExtractionProviderJobRecord).where(
                ExtractionProviderJobRecord.job_id == job_id,
                ExtractionProviderJobRecord.job_attempt_number == job_attempt_number,
            )
        )
    ).scalar_one_or_none()
    attempt_id = existing.id if existing is not None else uuid.uuid4()
    # ``prepare_for_graph`` decrypts/reads the source.  The caller must supply
    # the current delegated decision immediately before that PHI boundary.
    prepared = await stager.prepare_for_graph(
        db,
        before_source_retrieval=before_source_retrieval,
        provider_attempt_id=attempt_id,
        job_id=job_id,
        tenant_id=tenant_id,
        patient_id=patient_id,
        source_document_id=source_document_id,
    )
    fingerprint = provider_request_fingerprint(
        source_document_id=prepared.source_document_id,
        source_content_hash=prepared.content_hash,
        staging_bucket=prepared.bucket,
        staging_key=prepared.key,
        expected_page_count=prepared.page_count,
    )
    token = deterministic_client_request_token(attempt_id)
    row = await create_provider_attempt(
        db,
        provider_attempt_id=attempt_id,
        job_id=job_id,
        tenant_id=tenant_id,
        patient_id=patient_id,
        source_document_id=source_document_id,
        job_attempt_number=job_attempt_number,
        provider_adapter="aws_textract",
        provider_contract_version=ASYNC_TEXTRACT_CONTRACT_VERSION,
        provider_model_version=None,
        client_request_token_digest=_sha256_text(token),
        provider_request_fingerprint=fingerprint,
        expected_page_count=prepared.page_count,
        occurred_at=occurred_at,
    )
    return row, prepared


async def start_async_provider_attempt(
    db: AsyncSession,
    *,
    provider_attempt_id: uuid.UUID,
    prepared: PreparedTextractSource,
    stager: TextractSourceStager,
    provider: AsyncTextractProvider,
    before_provider_submission: BeforeProviderSubmissionGuard,
) -> AsyncStartResult:
    """Preflight, stage, start, and bind one immutable provider attempt."""

    row = (
        await db.execute(
            select(ExtractionProviderJobRecord)
            .where(ExtractionProviderJobRecord.id == provider_attempt_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise ProviderJobLifecycleError("ASYNC_PROVIDER_ATTEMPT_NOT_FOUND")
    if (
        prepared.provider_attempt_id != row.id
        or prepared.job_id != row.job_id
        or prepared.patient_id != row.patient_id
        or prepared.tenant_id != row.tenant_id
        or prepared.source_document_id != row.source_document_id
    ):
        raise TextractSourceStagingError("ASYNC_PROVIDER_GRAPH_BINDING_MISMATCH")
    expected_fp = provider_request_fingerprint(
        source_document_id=prepared.source_document_id,
        source_content_hash=prepared.content_hash,
        staging_bucket=prepared.bucket,
        staging_key=prepared.key,
        expected_page_count=prepared.page_count,
    )
    if not hmac.compare_digest(row.provider_request_fingerprint, expected_fp):
        raise TextractSourceStagingError("ASYNC_PROVIDER_REQUEST_FINGERPRINT_MISMATCH")
    token = deterministic_client_request_token(row.id)
    if not hmac.compare_digest(row.client_request_token_digest, _sha256_text(token)):
        raise ProviderJobLifecycleError("ASYNC_PROVIDER_CLIENT_TOKEN_MISMATCH")
    if row.provider_job_id is not None:
        return AsyncStartResult(
            row.id, row.provider_job_id, row.status, prepared.page_count
        )
    if row.status != ProviderJobStatus.CREATED.value:
        # A possibly submitted request belongs to reconciliation, which can
        # replay only the original provider token.
        return AsyncStartResult(row.id, None, row.status, prepared.page_count)
    row = await begin_provider_submission(
        db,
        provider_attempt_id=row.id,
        expected_version=row.version,
        expected_page_count=prepared.page_count,
    )
    write_id = await reserve_staged_source(db, prepared)
    await db.commit()

    submitting_version = row.version

    async def assert_owner(*, lock: bool = False) -> None:
        current = select(ExtractionProviderJobRecord.id).where(
            ExtractionProviderJobRecord.id == provider_attempt_id,
            ExtractionProviderJobRecord.status == ProviderJobStatus.SUBMITTING.value,
            ExtractionProviderJobRecord.version == submitting_version,
        )
        if await db.scalar(current.with_for_update() if lock else current) is None:
            raise LeaseLost

    async def before_write() -> None:
        await assert_owner()
        await before_provider_submission()
        await assert_owner()

    try:
        staged = await stager.stage(
            prepared, before_write=before_write, write_id=write_id
        )
        await assert_owner(lock=True)
        await record_staged_source(db, prepared, staged)
        await db.commit()
        # An ETag does not prove an immutable provider read or delete.
        if not staged.version_id:
            raise TextractSourceStagingError("ASYNC_PROVIDER_STAGING_VERSION_REQUIRED")
    except (
        TextractSourceStagingError,
        PatientSourceSafetyError,
        DelegatedClinicalTrustError,
    ) as exc:
        await assert_owner(lock=True)
        await transition_provider_attempt(
            db,
            provider_attempt_id=provider_attempt_id,
            expected_version=submitting_version,
            target_status=(
                ProviderJobStatus.FAILED_RETRYABLE
                if isinstance(exc, PatientSourceSafetyError) and exc.retryable
                else ProviderJobStatus.FAILED_TERMINAL
            ),
        )
        await db.commit()
        raise

    await assert_owner()
    try:
        await before_provider_submission()
        await assert_owner()
    except (DelegatedClinicalTrustError, PatientSourceSafetyError):
        await assert_owner(lock=True)
        await _mark_pre_submission_denial(
            db,
            provider_attempt_id=provider_attempt_id,
            stager=stager,
        )
        raise
    try:
        started = await provider.start(
            location=ControlledS3Location(staged.bucket, staged.key, staged.version_id),
            client_request_token=token,
            provider_request_fingerprint=row.provider_request_fingerprint,
            provider_attempt_id=str(row.id),
        )
    except DocumentExtractionError as exc:
        # A malformed or missing JobId can follow an accepted Start. Preserve
        # the version for bounded reconciliation using the original token.
        if not exc.retryable and not isinstance(exc, ProviderResponseError):
            await assert_owner(lock=True)
            await transition_provider_attempt(
                db,
                provider_attempt_id=provider_attempt_id,
                expected_version=submitting_version,
                target_status=ProviderJobStatus.FAILED_TERMINAL,
            )
            await db.commit()
            await _delete_staged_source_without_replacing_denial(
                db,
                stager,
                tenant_id=row.tenant_id,
                provider_attempt_id=provider_attempt_id,
            )
            raise
        # Remote acceptance may have succeeded. Retain staging and reconcile
        # using the original token even on an ambiguous transport failure.
        await assert_owner(lock=True)
        await mark_local_wait_expired(
            db,
            provider_attempt_id=provider_attempt_id,
            expected_version=submitting_version,
        )
        await db.commit()
        return AsyncStartResult(
            provider_attempt_id,
            None,
            ProviderJobStatus.LOCAL_WAIT_EXPIRED.value,
            prepared.page_count,
        )
    await assert_owner(lock=True)
    row = await bind_submitted_provider_job(
        db,
        provider_attempt_id=provider_attempt_id,
        expected_version=submitting_version,
        provider_job_id=started.provider_job_id,
    )
    await db.commit()
    return AsyncStartResult(
        row.id, row.provider_job_id, row.status, prepared.page_count
    )


def make_textract_reconciliation_callback(
    *,
    session_factory: Any,
    provider: AsyncTextractProvider,
    stager: TextractSourceStager,
):
    """Return an A2 callback that never mutates lifecycle rows directly."""

    async def callback(
        claim: ProviderReconciliationClaim,
    ) -> ProviderReconciliationOutcome:
        async with session_factory() as db:
            row = (
                await db.execute(
                    select(ExtractionProviderJobRecord).where(
                        ExtractionProviderJobRecord.id == claim.provider_attempt_id
                    )
                )
            ).scalar_one_or_none()
            if (
                row is None
                or row.provider_request_fingerprint
                != claim.provider_request_fingerprint
            ):
                raise TextractSourceStagingError(
                    "ASYNC_PROVIDER_REQUEST_FINGERPRINT_MISMATCH"
                )
            job = (
                await db.execute(
                    select(ExtractionJob).where(ExtractionJob.id == claim.job_id)
                )
            ).scalar_one_or_none()
            if job is None or job.id != row.job_id:
                raise TextractSourceStagingError(
                    "ASYNC_PROVIDER_GRAPH_BINDING_MISMATCH"
                )
            if (
                row.status != ProviderJobStatus.RECONCILING.value
                or row.version != claim.claimed_version
                or row.provider_job_id != claim.provider_job_id
            ):
                raise LeaseLost
            tenant_id, attempt_id, attempt_number = (
                row.tenant_id,
                row.id,
                row.job_attempt_number,
            )

            prepared: PreparedTextractSource | None = None

            # Capture the grant before any awaits or rollback can expire ORM state.
            binding = authorized_source_query(job, attempt_number)
            query = binding.join_from(
                ExtractionJob,
                ExtractionProviderJobRecord,
                ExtractionProviderJobRecord.job_id == ExtractionJob.id,
            ).where(
                ExtractionProviderJobRecord.id == attempt_id,
                ExtractionProviderJobRecord.status
                == ProviderJobStatus.RECONCILING.value,
                ExtractionProviderJobRecord.version == claim.claimed_version,
                or_(
                    ExtractionProviderJobRecord.last_reconciled_at.is_(None),
                    ExtractionProviderJobRecord.next_reconcile_at
                    > func.clock_timestamp(),
                ),
                or_(
                    ExtractionProviderJobRecord.reconciliation_deadline_at.is_(None),
                    ExtractionProviderJobRecord.reconciliation_deadline_at
                    > func.clock_timestamp(),
                ),
            )

            async def verify_ownership() -> None:
                # The denial transaction locks the parent and checks the claim
                # version separately. The grant must still match as well.
                if (await db.execute(query.with_for_update())).one_or_none() is None:
                    raise LeaseLost
                # Authority loss while polling or replaying a timeout is not
                # proof of a remote stop. Hold the version with the denial.
                await ObjectReceipt(STAGE, tenant_id, attempt_id).hold(db)

            async def current_claim() -> None:
                await recheck_delegated_document_processing_trust(job=job, db=db)
                # Reconciliation owns a versioned claim, independent of the
                # expired local lease. Validate it after the last trust check.
                source = (await db.execute(query)).one_or_none()
                if source is None:
                    raise LeaseLost
                if prepared is not None and (
                    source.content_hash != prepared.content_hash
                    or source.content_type != prepared.content_type
                ):
                    raise PatientSourceSafetyError(
                        "SOURCE_INTEGRITY_MISMATCH", retryable=False
                    )

            try:
                await current_claim()
                if row.provider_job_id:
                    return await provider.check_status(
                        provider_job_id=row.provider_job_id
                    )
                # This source preparation reads/decrypts PHI.  It follows the
                # preceding current trust/consent/workflow-state checkpoint.
                prepared = await stager.prepare_for_attempt(
                    db,
                    provider_attempt_id=row.id,
                    before_source_retrieval=current_claim,
                )
                expected_fp = provider_request_fingerprint(
                    source_document_id=prepared.source_document_id,
                    source_content_hash=prepared.content_hash,
                    staging_bucket=prepared.bucket,
                    staging_key=prepared.key,
                    expected_page_count=prepared.page_count,
                )
                if not hmac.compare_digest(
                    expected_fp, row.provider_request_fingerprint
                ):
                    raise TextractSourceStagingError(
                        "ASYNC_PROVIDER_REQUEST_FINGERPRINT_MISMATCH"
                    )
                token = deterministic_client_request_token(row.id)
                if not hmac.compare_digest(
                    row.client_request_token_digest, _sha256_text(token)
                ):
                    raise ProviderJobLifecycleError(
                        "ASYNC_PROVIDER_CLIENT_TOKEN_MISMATCH"
                    )
                prior = await read_staged_source(db, prepared)
                staged = await stager.stage(
                    prepared,
                    before_write=current_claim,
                    allow_create=prior["state"] == "reserved",
                    write_id=prior["write_id"],
                )
                if (await db.execute(query.with_for_update())).one_or_none() is None:
                    raise LeaseLost
                await record_staged_source(db, prepared, staged)
                await db.commit()
                if not staged.version_id:
                    return ProviderReconciliationOutcome(
                        ReconciliationOutcomeType.FAILED_TERMINAL
                    )
                # Staging may await, so authorize once more immediately before
                # provider submission.
                await current_claim()
                started = await provider.start(
                    location=ControlledS3Location(
                        staged.bucket, staged.key, staged.version_id
                    ),
                    client_request_token=token,
                    provider_request_fingerprint=row.provider_request_fingerprint,
                    provider_attempt_id=str(row.id),
                )
            except (DelegatedClinicalTrustError, PatientSourceSafetyError) as exc:
                await quarantine_delegated_clinical_trust_denial(
                    db=db,
                    job_id=job.id,
                    error_code=exc.code,
                    expected_attempt=attempt_number,
                    reconciliation_claim=(attempt_id, claim.claimed_version),
                    verify_ownership=verify_ownership,
                )
                return ProviderReconciliationOutcome(
                    ReconciliationOutcomeType.FAILED_TERMINAL
                )
            except (DocumentExtractionError, TextractSourceStagingError):
                raise
            return ProviderReconciliationOutcome(
                ReconciliationOutcomeType.SUBMITTED,
                provider_job_id=started.provider_job_id,
            )

    return callback


async def drain_provider_results(
    factory,
    *,
    provider: AsyncTextractProvider,
    stager: TextractSourceStager,
    batch_size: int = 25,
) -> None:
    """Consume durable successes, isolating a failed retrieval from its peers."""
    if not 1 <= batch_size <= 100:
        raise ValueError("Result batch out of bounds")
    from app.services.pipeline_orchestrator import publish_async_result

    async with factory() as db:
        ids = list(
            await db.scalars(
                select(ExtractionProviderJobRecord.id)
                .join(
                    ExtractionJob,
                    ExtractionJob.id == ExtractionProviderJobRecord.job_id,
                )
                .where(
                    ExtractionProviderJobRecord.status == "SUCCEEDED",
                    ExtractionJob.status == "extracting",
                    ExtractionJob.attempt_count
                    == ExtractionProviderJobRecord.job_attempt_number,
                )
                .order_by(
                    ExtractionProviderJobRecord.updated_at,
                    ExtractionProviderJobRecord.id,
                )
                .limit(batch_size)
            )
        )
    for attempt_id in ids:
        async with factory() as db:
            try:
                await retrieve_and_complete_provider_attempt(
                    db,
                    provider_attempt_id=attempt_id,
                    provider=provider,
                    stager=stager,
                    handoff=publish_async_result,
                )
            except (LeaseLost, DelegatedClinicalTrustError):
                await db.rollback()
            except Exception:
                await db.rollback()
                logger.warning("provider_handoff_deferred")
    async with factory() as db:
        await stager.cleanup_terminal_attempts(db, batch_size=batch_size)
        await db.commit()


async def retrieve_and_complete_provider_attempt(
    db: AsyncSession,
    *,
    provider_attempt_id: uuid.UUID,
    provider: AsyncTextractProvider,
    stager: TextractSourceStager,
    handoff: Callable[..., Awaitable[None]],
) -> Any:
    """Claim a complete remote result. The runtime handoff owns the final commit."""
    row = await db.scalar(
        select(ExtractionProviderJobRecord)
        .where(ExtractionProviderJobRecord.id == provider_attempt_id)
        .execution_options(populate_existing=True)
        .with_for_update(skip_locked=True)
    )
    if row is None or row.status != ProviderJobStatus.SUCCEEDED.value:
        raise ProviderJobLifecycleError("ASYNC_PROVIDER_RESULT_NOT_READY")
    if row.provider_job_id is None or row.expected_page_count is None:
        raise ProviderJobLifecycleError("ASYNC_PROVIDER_RESULT_METADATA_INVALID")
    job = await db.get(ExtractionJob, row.job_id, populate_existing=True)
    if job is None:
        raise LeaseLost
    job_id, tenant_id = job.id, row.tenant_id
    version = row.version
    binding = authorized_source_query(job, row.job_attempt_number)
    source = None
    fetching = False

    async def verify_ownership() -> None:
        current = select(ExtractionProviderJobRecord.id).where(
            ExtractionProviderJobRecord.id == provider_attempt_id,
            ExtractionProviderJobRecord.version == version,
            ExtractionProviderJobRecord.status
            == ("FETCHING_RESULTS" if fetching else "SUCCEEDED"),
        )
        if fetching:
            current = current.where(
                ExtractionProviderJobRecord.next_reconcile_at > func.clock_timestamp()
            )
        if await db.scalar(current.with_for_update()) is None:
            raise LeaseLost
        bound = (await db.execute(binding.with_for_update())).one_or_none()
        if bound is None or (source is not None and tuple(bound) != source):
            raise LeaseLost

    try:
        await _recheck_attempt_trust(db, provider_attempt_id=row.id)
        await verify_ownership()
        if (
            row.result_retrieval_deadline_at is not None
            and row.result_retrieval_deadline_at
            <= await db.scalar(select(func.clock_timestamp()))
        ):
            raise ProviderResponseError("Async result recovery window expired")
        row = await transition_provider_attempt(
            db,
            provider_attempt_id=row.id,
            expected_version=version,
            target_status=ProviderJobStatus.FETCHING_RESULTS,
        )
        version = row.version
        fetching = True
        await db.commit()

        async def authorize() -> None:
            await recheck_delegated_document_processing_trust(job=job, db=db)
            # Check on every page, after cleanup and just before publication.
            # The locally transitioned COMPLETE state is still uncommitted.
            owned = binding.join_from(
                ExtractionJob,
                ExtractionProviderJobRecord,
                ExtractionProviderJobRecord.job_id == ExtractionJob.id,
            ).where(
                ExtractionProviderJobRecord.id == provider_attempt_id,
                ExtractionProviderJobRecord.version == row.version,
                ExtractionProviderJobRecord.status == row.status,
                ExtractionProviderJobRecord.next_reconcile_at > func.clock_timestamp(),
            )
            current = (await db.execute(owned)).one_or_none()
            if current is None or (source is not None and tuple(current) != source):
                raise LeaseLost

        # Results can outlive the original local lease. Reauthenticate the
        # entire source and compare to the immutable submission fingerprint.
        source = tuple((await db.execute(binding)).one())
        prepared = await stager.prepare_for_attempt(
            db,
            provider_attempt_id=provider_attempt_id,
            before_source_retrieval=authorize,
        )
        await qualify_patient_source_for_extraction(
            prepared.bytes_,
            mime_type=prepared.content_type,
            expected_hash=prepared.content_hash,
        )
        if (
            row.provider_adapter != provider.adapter_identity
            or row.provider_contract_version != provider.contract_version
            or row.provider_request_fingerprint
            != provider_request_fingerprint(
                source_document_id=prepared.source_document_id,
                source_content_hash=prepared.content_hash,
                staging_bucket=prepared.bucket,
                staging_key=prepared.key,
                expected_page_count=prepared.page_count,
            )
        ):
            raise ProviderResponseError("Async source binding mismatch")
        del prepared
        await authorize()
        result = await provider.retrieve_complete_result(
            provider_job_id=row.provider_job_id,
            expected_page_count=row.expected_page_count,
            before_page=authorize,
        )
        # Snapshot the adapter's page count before another coroutine can reuse it.
        observed = provider.last_observed_page_count
        await _recheck_attempt_trust(db, provider_attempt_id=row.id)
        await verify_ownership()
        if observed != row.expected_page_count:
            raise ProviderResponseError("Async Textract page completeness failed")
        row = await transition_provider_attempt(
            db,
            provider_attempt_id=provider_attempt_id,
            expected_version=version,
            target_status=ProviderJobStatus.VALIDATING_COMPLETE_RESULT,
            response_complete=True,
            observed_page_count=observed,
        )
        await stager.delete(
            db=db, tenant_id=tenant_id, provider_attempt_id=provider_attempt_id
        )
        await _recheck_attempt_trust(db, provider_attempt_id=row.id)
        row = await transition_provider_attempt(
            db,
            provider_attempt_id=provider_attempt_id,
            expected_version=row.version,
            target_status=ProviderJobStatus.COMPLETE,
            response_complete=True,
            result_retrieval_complete=True,
            observed_page_count=observed,
        )
        document = await db.get(
            DocumentStorage, job.document_id, populate_existing=True
        )
        await authorize()
        await handoff(
            db,
            job=job,
            document=document,
            provider=provider,
            result=result,
            authorize_attempt=authorize,
        )
        return result
    except (DelegatedClinicalTrustError, PatientSourceSafetyError) as exc:
        await _quarantine_retrieval_denial(
            db,
            provider_attempt_id=provider_attempt_id,
            job_id=job_id,
            error_code=exc.code,
            stager=stager,
            verify_ownership=verify_ownership,
        )
        raise
    except (DocumentExtractionError, TextractSourceStagingError) as exc:
        await db.rollback()
        await verify_ownership()
        # Never hand off before cleanup. A transient storage failure can
        # re-poll the bound job inside its fixed result window, never restart it.
        retry = fetching and (
            exc.retryable
            if isinstance(exc, DocumentExtractionError)
            else exc.code
            in {
                "ASYNC_PROVIDER_STAGING_CLEANUP_FAILED",
                "ASYNC_PROVIDER_STAGING_UNAVAILABLE",
            }
        )
        await transition_provider_attempt(
            db,
            provider_attempt_id=provider_attempt_id,
            expected_version=version,
            target_status=ProviderJobStatus.RECONCILING
            if retry
            else ProviderJobStatus.FAILED_TERMINAL,
        )
        await db.commit()
        raise
    except Exception:
        # No partial pages, COMPLETE transition or candidate may survive.
        # Expired FETCHING_RESULTS claims are collected by reconciliation.
        await db.rollback()
        raise
