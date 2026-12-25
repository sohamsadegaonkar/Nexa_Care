"""Recover accepted provider uploads using the existing PostgreSQL job rows."""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic

from sqlalchemy import Select, and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.pipeline import (
    DocumentStorage,
    ExtractionJob as Job,
    ExtractionProviderJobRecord as Attempt,
)
from app.security.audit_context import AuditContext, AuditDomain
from app.services.audit_outbox import enqueue_audit_event
from app.services.background_worker_resilience import (
    record_worker_failure,
    record_worker_success,
    wait_for_worker_delay,
)
from app.services.provider_job_lifecycle import (
    ProviderJobStatus,
    LeaseLost,
    mark_local_wait_expired,
)

logger = logging.getLogger("nexa_logger")

LEASE = timedelta(minutes=15)
SYNC_IN_FLIGHT = "SYNC_OCR_IN_FLIGHT"
SYNC_UNCONFIRMED = "SYNC_OCR_RECONCILIATION_REQUIRED"
SYNC_TERMINAL = {
    "CONFIRMED_PROCESSED": "SYNC_OCR_PROCESSED_HELD",
    "CONFIRMED_NOT_PROCESSED": "SYNC_OCR_NOT_PROCESSED_HELD",
}
SYNC_HELD = (SYNC_UNCONFIRMED, *SYNC_TERMINAL.values())
_RETRYABLE = (
    ProviderJobStatus.FAILED_RETRYABLE.value,
    ProviderJobStatus.SUPERSEDED.value,
)


def due_jobs() -> Select[tuple[Job]]:
    # A persisted completion timestamp anchors backoff across restarts. The
    # per-job jitter is deterministic, so competing workers agree on eligibility.
    now = func.statement_timestamp()
    delay = func.least(300, 5 * func.power(2, func.least(Job.attempt_count, 5) - 1))
    jitter = func.get_byte(func.uuid_send(Job.id), 0) % 5
    retry_at = func.coalesce(
        Job.completed_at, Job.processing_started_at, Job.created_at
    ) + (timedelta(seconds=1) * (delay + jitter))
    active = (
        select(Attempt.id)
        .where(Attempt.job_id == Job.id, Attempt.status.not_in(_RETRYABLE))
        .exists()
    )
    return (
        select(Job)
        .where(
            Job.tenant_id.is_not(None),
            ~active,
            # A status-only reset must never restart a held dispatch.
            or_(Job.error_code.is_(None), Job.error_code.not_in(SYNC_HELD)),
            or_(
                Job.status.in_(("extraction_pending", "queued")),
                and_(
                    Job.status == "extracting",
                    func.coalesce(Job.processing_started_at, Job.created_at)
                    <= now - LEASE,
                ),
                and_(
                    Job.status == "extraction_failed_retryable",
                    Job.retryable.is_(True),
                    retry_at <= now,
                ),
            ),
        )
        .order_by(Job.created_at, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )


def authorized_source_query(
    job: Job, attempt: int
) -> Select[tuple[str, str, str | None]]:
    """Read the current binding as scalars, independently of the ORM cache."""
    return (
        select(
            DocumentStorage.storage_ref,
            DocumentStorage.content_type,
            DocumentStorage.content_hash,
        )
        .select_from(Job)
        .join(DocumentStorage, DocumentStorage.id == Job.document_id)
        .where(
            Job.id == job.id,
            Job.status == "extracting",
            Job.attempt_count == attempt,
            Job.tenant_id == job.tenant_id,
            Job.patient_id == job.patient_id,
            Job.document_id == job.document_id,
            Job.authorization_provider_id == job.authorization_provider_id,
            Job.consent_request_id == job.consent_request_id,
            Job.authorization_initiated_at == job.authorization_initiated_at,
            Job.authorization_authentication_method
            == job.authorization_authentication_method,
            Job.authorization_mfa_verified_at == job.authorization_mfa_verified_at,
            Job.authorization_assurance_policy_version
            == job.authorization_assurance_policy_version,
            DocumentStorage.tenant_id == Job.tenant_id,
            DocumentStorage.patient_id == Job.patient_id,
        )
    )


async def check_lease(
    db: AsyncSession, job_id: uuid.UUID, attempt: int, *, lock: bool = False
) -> None:
    # Read scalar columns, never the session's possibly stale ORM identity.
    query = select(Job.id).where(
        Job.id == job_id,
        Job.status == "extracting",
        Job.attempt_count == attempt,
        Job.processing_started_at > func.clock_timestamp() - LEASE,
    )
    if await db.scalar(query.with_for_update() if lock else query) is None:
        raise LeaseLost


async def check_failure_ownership(
    db: AsyncSession,
    job_id: uuid.UUID,
    attempt: int,
    source_query: Select[tuple[str, str, str | None]],
) -> None:
    # Rollback released all locks. Verify the original grant and unexpired
    # lease together, before writing a failure or authorizing another retry.
    if (await db.execute(source_query.with_for_update())).one_or_none() is None:
        raise LeaseLost
    # A lost acknowledgement can leave a durable provider submission behind.
    # Only a known failed submission permits the caller to fail its parent.
    active = select(Attempt.id).where(
        Attempt.job_id == job_id,
        Attempt.job_attempt_number == attempt,
        Attempt.status.not_in((*_RETRYABLE, ProviderJobStatus.FAILED_TERMINAL.value)),
    )
    if await db.scalar(active) is not None:
        raise LeaseLost


async def _recover_submission(db: AsyncSession) -> bool:
    # The process may have died after the durable SUBMITTING transition,
    # including after a remote start. Reconciliation owns its original token.
    result = await db.execute(
        select(Attempt, Job)
        .join(Job, Job.id == Attempt.job_id)
        .where(
            Job.status == "extracting",
            Attempt.job_attempt_number == Job.attempt_count,
            or_(
                and_(
                    Attempt.status == ProviderJobStatus.SUBMITTING.value,
                    func.coalesce(Job.processing_started_at, Job.created_at)
                    <= func.statement_timestamp() - LEASE,
                ),
                Attempt.status.in_(
                    (
                        ProviderJobStatus.FAILED_TERMINAL.value,
                        ProviderJobStatus.PROVIDER_UNREACHABLE_MANUAL_REVIEW.value,
                    )
                ),
            ),
        )
        .order_by(Job.processing_started_at, Attempt.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    record = result.one_or_none()
    if record is None:
        return False
    row, job = record
    if row.status == ProviderJobStatus.SUBMITTING.value:
        await mark_local_wait_expired(
            db, provider_attempt_id=row.id, expected_version=row.version
        )
    else:
        # A crash between terminal provider audit and parent failure must not
        # create a fresh provider request or leave the parent extracting forever.
        job.status = "quarantined"
        job.retryable = False
        job.error_code = "ASYNC_" + row.status
        job.completed_at = await db.scalar(select(func.clock_timestamp()))
        await enqueue_audit_event(
            db,
            audit_context=AuditContext.for_tenant(
                tenant_id=str(job.tenant_id), domain=AuditDomain.PIPELINE
            ),
            idempotency_key=f"extraction:{job.id}:{job.attempt_count}:failed",
            actor_id=job.uploader_id or "SYSTEM_PIPELINE",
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
    await db.commit()
    return True


# Scheduling hints only. Never renew an expired lease or rewrite the start
# time bound to a synchronous dispatch. A restart may retry the audit early.
_DEFER_SECONDS = 60.0


@dataclass
class _RecoverySweep:
    # Keep constant space even if many consecutive rows are blocked.
    after: tuple[datetime, uuid.UUID] | None = None
    retry_at: float = 0.0


class _RecoveryDeferred(Exception):
    """The claim rolled back without advancing the job."""


async def recover_one(db: AsyncSession, *, sweep: _RecoverySweep | None = None) -> bool:
    from app.services.pipeline_orchestrator import process_extraction_job

    if await _recover_submission(db):
        return True
    query = due_jobs()
    if sweep is not None and sweep.after is not None:
        # Finish scanning past consecutive blocked rows even if the first
        # cooldown elapsed. Restart at the oldest row after progress or end.
        job = await db.scalar(query.where(tuple_(Job.created_at, Job.id) > sweep.after))
        if job is None and monotonic() >= sweep.retry_at:
            sweep.after = None
            job = await db.scalar(query)
    else:
        job = await db.scalar(query)
    if job is None:
        return False
    # The row lock remains held through the orchestrator's claim transaction.
    position = (job.created_at, job.id)  # Rollback expires ORM state.
    result = await process_extraction_job(str(job.id), db)
    if result.get("status") == "lease_lost" or result.get("idempotent"):
        if sweep is None:
            return False
        sweep.after = position
        sweep.retry_at = monotonic() + _DEFER_SECONDS
        raise _RecoveryDeferred
    if sweep is not None and monotonic() >= sweep.retry_at:
        sweep.after = None
    return True


async def run_provider_ingestion(
    factory: async_sessionmaker[AsyncSession],
    shutdown: asyncio.Event,
) -> None:
    from app.services.provider_archive_recovery import reconcile_archives
    from app.services.document_storage import get_document_storage

    sweep = _RecoverySweep()
    next_sweep = 0.0
    while not shutdown.is_set():
        now = asyncio.get_running_loop().time()
        if now >= next_sweep:
            next_sweep = now + 60
            try:
                async with factory.begin() as db:
                    counts = await reconcile_archives(
                        db, get_document_storage(), dry_run=False
                    )
                if counts.get("held"):
                    logger.warning("provider_archive_cleanup_held")
            except Exception:
                logger.warning("provider_archive_cleanup_deferred")
        try:
            async with factory() as db:
                worked = await recover_one(db, sweep=sweep)
            if worked or sweep.after is None:
                record_worker_success("provider_ingestion")
            if worked:
                continue
            delay = 5.0
        except _RecoveryDeferred as exc:
            # Keep the worker responsive to peers. Back off the row for
            # longer than the worker and never report a rollback as success.
            delay, should_log = record_worker_failure(
                "provider_ingestion", exc, max_delay_seconds=1.0
            )
            if should_log:
                logger.warning("provider_ingestion_claim_deferred")
        except Exception as exc:
            delay, should_log = record_worker_failure("provider_ingestion", exc)
            if should_log:
                logger.warning("provider_ingestion_cycle_failed")
        await wait_for_worker_delay(shutdown, delay)
