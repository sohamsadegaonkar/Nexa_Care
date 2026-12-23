"""Recover accepted provider uploads using the existing PostgreSQL job rows."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import timedelta

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.pipeline import (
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
    mark_local_wait_expired,
)

logger = logging.getLogger("nexa_logger")

LEASE = timedelta(minutes=15)
_RETRYABLE = (
    ProviderJobStatus.FAILED_RETRYABLE.value,
    ProviderJobStatus.SUPERSEDED.value,
)


class LeaseLost(RuntimeError):
    """A late result must neither publish nor fail a newer attempt."""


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
    db: AsyncSession, job_id: uuid.UUID, attempt: int
) -> None:
    await check_lease(db, job_id, attempt, lock=True)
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
            Attempt.status.in_(
                (
                    ProviderJobStatus.SUBMITTING.value,
                    ProviderJobStatus.FAILED_TERMINAL.value,
                )
            ),
            Job.processing_started_at <= func.statement_timestamp() - LEASE,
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
        job.status = "extraction_failed_terminal"
        job.retryable = False
        job.error_code = "ASYNC_PROVIDER_FAILED_TERMINAL"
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


async def recover_one(db: AsyncSession) -> bool:
    from app.services.pipeline_orchestrator import process_extraction_job

    if await _recover_submission(db):
        return True
    job = await db.scalar(due_jobs())
    if job is None:
        return False
    # The row lock remains held through the orchestrator's claim transaction.
    await process_extraction_job(str(job.id), db)
    return True


async def run_provider_ingestion(
    factory: async_sessionmaker[AsyncSession],
    shutdown: asyncio.Event,
) -> None:
    while not shutdown.is_set():
        try:
            async with factory() as db:
                worked = await recover_one(db)
            record_worker_success("provider_ingestion")
            if worked:
                continue
            delay = 5.0
        except Exception as exc:
            delay, should_log = record_worker_failure("provider_ingestion", exc)
            if should_log:
                logger.warning("provider_ingestion_cycle_failed")
        await wait_for_worker_delay(shutdown, delay)
