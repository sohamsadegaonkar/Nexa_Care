"""Real local transaction boundaries with synthetic remote and authority doubles."""

import asyncio
import uuid
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request
from pydantic import ValidationError
from sqlalchemy import func, select, text

from app.api.v2 import pipeline_routes as routes
from app.models.pipeline import (
    DocumentStorage,
    ExtractionCandidateRecord,
    ExtractionJob,
)
from app.security.erasure_registry import _PatientErasedSignal
from app.services import pipeline_orchestrator as pipeline
from app.services import provider_ingestion_worker as worker
from app.services import provider_ocr_reconciliation as sync
from tests.integration.test_provider_ingestion_reliability import flow as provider_flow

flow = provider_flow
pytestmark = [pytest.mark.postgres, pytest.mark.integration]


@pytest.fixture
async def held(flow, monkeypatch):
    job_id = uuid.UUID((await flow.upload())["job_id"])
    monkeypatch.setattr(
        pipeline,
        "get_document_extraction_config",
        lambda: Obj(provider="aws_textract", job_max_attempts=3),
    )
    async with flow.factory() as db:
        outcome = await pipeline.process_extraction_job(str(job_id), db)
        assert outcome["error_code"] == worker.SYNC_UNCONFIRMED
        job = await db.get(ExtractionJob, job_id)
        assert job.version == job.attempt_count == 1
        case_id = await sync.pending_sync_case(db, job)
        assert case_id and case_id != job.id
    provider = Obj(
        actor_uid=job.authorization_provider_id,
        hospital_id=flow.tenant,
        hospital=Obj(hospital_id=flow.tenant),
        affiliation=Obj(roles=["clinical_reviewer"]),
    )
    grant = Obj(patient_id=str(flow.patient), request_id=job.consent_request_id)
    authority = AsyncMock(return_value=provider)
    consent = AsyncMock(return_value=grant)
    monkeypatch.setattr(sync, "enforce_current_clinical_capability", authority)
    monkeypatch.setattr(sync, "authorize_document_processing", consent)
    decision = sync.SyncDecision(
        kind="SYNC_OCR",
        expected_attempt=1,
        expected_version=1,
        disposition="CONFIRMED_PROCESSED",
        evidence_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4(),
    )

    async def apply(payload=decision, *, fault=None, operator=provider):
        async with flow.factory() as db:
            commit = db.commit

            async def broken_commit():
                if fault == "lost_ack":
                    await commit()
                    raise ConnectionError("synthetic lost reply")
                raise asyncio.CancelledError()

            if fault:
                db.commit = broken_commit
            return await routes.apply_failure_quarantine_terminal_disposition(
                request=Request({"type": "http", "method": "POST", "path": "/"}),
                case_id=str(case_id),
                provider=operator,
                x_consent_token="synthetic",
                payload=payload,
                db=db,
            )

    return Obj(
        case_id=case_id,
        job=job,
        provider=provider,
        apply=apply,
        decision=decision,
        authority=authority,
        consent=consent,
    )


async def assert_durable(flow, held, *, resolved):
    async with flow.factory() as db:
        job = await db.get(ExtractionJob, held.job.id)
        assert job.version == 1 + int(resolved)
        assert (
            job.status == "quarantined" and not job.retryable and job.attempt_count == 1
        )
        assert (
            (job.error_code in worker.SYNC_TERMINAL.values())
            if resolved
            else job.error_code == worker.SYNC_UNCONFIRMED
        )
        assert not await db.scalar(worker.due_jobs().where(ExtractionJob.id == job.id))
        assert (await pipeline.process_extraction_job(str(job.id), db))["idempotent"]
        assert not await db.scalar(
            select(func.count())
            .select_from(ExtractionCandidateRecord)
            .where(ExtractionCandidateRecord.job_id == job.id)
        )
        row = (
            await db.execute(
                select(sync.receipts).where(
                    sync.receipts.c.operation == sync.DISPATCH,
                    sync.receipts.c.resource_id == str(job.id),
                )
            )
        ).one()
        assert row.response_status == (200 if resolved else 202)
        events = (
            await db.execute(
                text("""
            SELECT actor_id, patient_id, payload FROM audit_outbox
            WHERE tenant_id=:tenant AND event_type=:event
        """),
                {"tenant": str(flow.tenant), "event": sync._EVENT},
            )
        ).all()
        assert len(events) == int(resolved)
        if resolved:
            (event,) = events
            assert (
                event.actor_id == held.provider.actor_uid and event.patient_id is None
            )
            payload = event.payload
            assert payload["tenant_id"] == payload["hospital_id"] == str(flow.tenant)
            assert payload["target_id"].startswith("sync-ocr:")
            assert payload["metadata"] == {
                "attempt": 1,
                "operation": sync.DISPATCH,
                "disposition": row.response_payload["disposition"],
            }
            for value in (
                job.patient_id,
                job.document_id,
                job.id,
                job.consent_request_id,
                held.decision.evidence_id,
                held.decision.idempotency_key,
                "synthetic",
            ):
                assert str(value) not in str(payload)
    flow.ocr.assert_awaited_once()
    with pytest.raises(HTTPException) as exc:
        await flow.read(str(held.job.id))
    assert exc.value.status_code == 403


@pytest.mark.parametrize("same", [True, False])
async def test_simultaneous_attestations_are_fenced(flow, held, same):
    other = (
        held.decision
        if same
        else held.decision.model_copy(
            update={
                "idempotency_key": uuid.uuid4(),
                "disposition": "CONFIRMED_NOT_PROCESSED",
            }
        )
    )
    results = await asyncio.gather(
        held.apply(), held.apply(other), return_exceptions=True
    )
    if same:
        assert isinstance(results[0], dict) and results[0] == results[1]
    else:
        assert sum(isinstance(result, dict) for result in results) == 1, results
        assert [r.status_code for r in results if isinstance(r, HTTPException)] == [409]
    await assert_durable(flow, held, resolved=True)


@pytest.mark.parametrize("fault", ["crash", "lost_ack", "audit_error", "audit_dropped"])
async def test_transaction_fault_then_idempotent_retry(flow, held, fault, monkeypatch):
    with monkeypatch.context() as patch:
        if fault.startswith("audit"):
            patch.setattr(
                sync,
                "enqueue_audit_event",
                AsyncMock(
                    side_effect=RuntimeError() if fault == "audit_error" else None
                ),
            )
        if fault == "crash":
            with pytest.raises(asyncio.CancelledError):
                await held.apply(fault=fault)
        else:
            with pytest.raises(HTTPException) as exc:
                await held.apply(fault=fault if fault == "lost_ack" else None)
            assert exc.value.status_code == 503
    await assert_durable(flow, held, resolved=fault == "lost_ack")
    first = await held.apply()
    assert first == await held.apply()
    assert first["version"] == 2 and first["retryable"] is False
    for change in (
        {"evidence_id": uuid.uuid4()},
        {"idempotency_key": uuid.uuid4()},
        {"disposition": "CONFIRMED_NOT_PROCESSED"},
    ):
        with pytest.raises(HTTPException) as exc:
            await held.apply(held.decision.model_copy(update=change))
        assert exc.value.status_code == 409
    await assert_durable(flow, held, resolved=True)


@pytest.mark.parametrize(
    "failure",
    ["role", "actor", "tenant", "consent", "erased", "authority", "grant", "replay"],
)
async def test_denial_before_commit_and_on_replay(flow, held, failure, monkeypatch):
    expected = 403
    operator = held.provider
    if failure in {"actor", "tenant"}:
        expected = 404
        operator = Obj(
            **{
                **vars(held.provider),
                **(
                    {"actor_uid": str(uuid.uuid4())}
                    if failure == "actor"
                    else {"hospital": Obj(hospital_id=uuid.uuid4())}
                ),
            }
        )
    if failure == "role":
        operator.affiliation.roles = []
    if failure == "authority":
        held.authority.side_effect = [held.provider, HTTPException(403)]
    if failure == "erased":
        expected = 410
        monkeypatch.setattr(
            sync,
            "check_erasure_registry",
            AsyncMock(side_effect=[None, _PatientErasedSignal("synthetic")]),
        )
    if failure == "grant":
        held.consent.side_effect = [
            held.consent.return_value,
            Obj(patient_id=str(flow.patient), request_id=str(uuid.uuid4())),
        ]
    if failure in {"consent", "replay"}:
        if failure == "replay":
            await held.apply()
        held.consent.side_effect = [held.consent.return_value, HTTPException(403)]
    with pytest.raises(HTTPException) as exc:
        await held.apply(operator=operator)
    assert exc.value.status_code == expected
    await assert_durable(flow, held, resolved=failure == "replay")


@pytest.mark.parametrize(
    "stale",
    [
        "version",
        "attempt",
        "content",
        "grant",
        "worker",
        "binding",
        "source_owner",
        "unconfirmed",
    ],
)
async def test_changed_binding_never_reopens(flow, held, stale):
    payload = held.decision
    async with flow.factory.begin() as db:
        job = await db.get(ExtractionJob, held.job.id)
        source = await db.get(DocumentStorage, job.document_id)
        if stale in ("version", "attempt"):
            payload = payload.model_copy(update={"expected_" + stale: 2})
        elif stale == "content":
            source.content_hash = "0" * 64
        elif stale == "grant":
            source.consent_session_id = job.consent_request_id = str(uuid.uuid4())
            held.consent.return_value.request_id = job.consent_request_id
        elif stale == "worker":
            job.attempt_count += 1
        elif stale == "binding":
            await db.execute(
                sync.receipts.delete().where(
                    sync.receipts.c.operation == sync.DISPATCH,
                    sync.receipts.c.resource_id == str(job.id),
                )
            )
        elif stale == "source_owner":
            source.uploader_id = str(uuid.uuid4())
        else:
            job.error_code = worker.SYNC_IN_FLIGHT
    with pytest.raises(HTTPException) as exc:
        await held.apply(payload)
    assert exc.value.status_code == (404 if stale == "binding" else 409)
    flow.ocr.assert_awaited_once()


async def test_no_unverified_decisions_or_raw_result_input(held):
    for change in (
        {"disposition": "RETRY"},
        {"ocr_text": "synthetic"},
        {"evidence_id": "raw"},
        {"expected_attempt": True},
    ):
        with pytest.raises(ValidationError):
            sync.SyncDecision.model_validate({**held.decision.model_dump(), **change})


async def test_status_hints_and_no_manual_retry_after_nonacceptance(flow, held):
    async def status():
        async with flow.factory() as db:
            return await routes.get_extraction_job(
                str(held.job.id),
                provider=held.provider,
                x_consent_token="synthetic",
                db=db,
            )

    pending = await status()
    assert (
        pending["sync_reconciliation_attempt"]
        == pending["sync_reconciliation_version"]
        == 1
    )
    assert pending["sync_reconciliation_case_id"] == str(held.case_id)
    assert pending["identity_validation"] == "not_completed"
    await held.apply(
        held.decision.model_copy(update={"disposition": "CONFIRMED_NOT_PROCESSED"})
    )
    await assert_durable(flow, held, resolved=True)
    closed = await status()
    assert closed["identity_validation"] == "not_completed"
    assert (
        closed["sync_reconciliation_attempt"]
        is closed["sync_reconciliation_version"]
        is None
    )
    async with flow.factory.begin() as db:
        job = await db.get(ExtractionJob, held.job.id)
        job.status = "queued"
        await db.flush()
        assert not await db.scalar(worker.due_jobs().where(ExtractionJob.id == job.id))
        # Keep the shared disposable test database consistent.
        job.status = "quarantined"
    flow.ocr.assert_awaited_once()


@pytest.mark.parametrize("resolved", [False, True])
async def test_expired_dispatch_cannot_authorize_a_decision_or_replay(
    flow, held, resolved
):
    if resolved:
        await held.apply()
    async with flow.factory.begin() as db:
        await db.execute(
            text("""UPDATE mutation_idempotency
                    SET retention_expires_at=clock_timestamp()-interval '1 second'
                    WHERE id=:id AND operation=:op"""),
            {"id": held.case_id, "op": sync.DISPATCH},
        )
        assert await sync.pending_sync_case(db, held.job) is None
    with pytest.raises(HTTPException) as error:
        await held.apply()
    assert error.value.status_code == 409
    await assert_durable(flow, held, resolved=resolved)


@pytest.mark.parametrize(
    "change,expected",
    [
        ("reviewer", 404),
        ("role", 403),
        ("hospital", 404),
        ("consent", 403),
        ("erased", 410),
        ("registry", 503),
    ],
)
async def test_committed_decision_replay_needs_live_access(
    flow, held, monkeypatch, change, expected
):
    await held.apply()
    operator = Obj(**vars(held.provider))
    if change == "reviewer":
        operator.actor_uid = str(uuid.uuid4())
    elif change == "hospital":
        operator.hospital = Obj(hospital_id=uuid.uuid4())
    elif change == "role":
        held.authority.return_value = Obj(
            **{**vars(held.provider), "affiliation": Obj(roles=[])}
        )
    elif change == "consent":
        held.consent.side_effect = HTTPException(403)
    else:
        from app.security.erasure_registry import ErasureRegistryUnavailable

        failure = (
            _PatientErasedSignal("synthetic")
            if change == "erased"
            else ErasureRegistryUnavailable()
        )
        monkeypatch.setattr(
            sync, "check_erasure_registry", AsyncMock(side_effect=failure)
        )
    with pytest.raises(HTTPException) as error:
        await held.apply(operator=operator)
    assert error.value.status_code == expected
    await assert_durable(flow, held, resolved=True)


@pytest.mark.parametrize("fault", ["dead_letter", "tenant_conflict"])
async def test_outbox_collision_blocks_rollback_and_replay(
    flow, held, fault, monkeypatch
):
    actual = sync.enqueue_audit_event

    async def corrupt(db, **kwargs):
        await actual(db, **kwargs)
        await db.execute(
            text(
                "UPDATE audit_outbox SET status='dead_letter' WHERE idempotency_key=:key"
                if fault == "dead_letter"
                else "UPDATE audit_outbox SET actor_id='other' WHERE idempotency_key=:key"
            ),
            {"key": kwargs["idempotency_key"]},
        )

    with monkeypatch.context() as patch:
        patch.setattr(sync, "enqueue_audit_event", corrupt)
        with pytest.raises(HTTPException) as exc:
            await held.apply()
        assert exc.value.status_code == 503
    await assert_durable(flow, held, resolved=False)
    await held.apply()
    async with flow.factory.begin() as db:
        await db.execute(
            text("""
            UPDATE audit_outbox SET status='dead_letter'
            WHERE tenant_id=:tenant AND event_type=:event
        """),
            {"tenant": str(flow.tenant), "event": sync._EVENT},
        )
    with pytest.raises(HTTPException) as exc:
        await held.apply()
    assert exc.value.status_code == 503
    await assert_durable(flow, held, resolved=True)


@pytest.mark.parametrize(
    "failure", ["error", "no_op", "wrong_partition", "wrong_scope"]
)
async def test_quarantine_audit_outage_preserves_dispatch_fence(
    flow, monkeypatch, failure
):
    job_id = uuid.UUID((await flow.upload())["job_id"])
    monkeypatch.setattr(
        pipeline,
        "get_document_extraction_config",
        lambda: Obj(provider="aws_textract", job_max_attempts=3),
    )
    actual = pipeline.enqueue_audit_event

    async def outage(db, **kwargs):
        if kwargs["idempotency_key"].endswith(":unconfirmed"):
            if failure == "error":
                raise ConnectionError("synthetic")
            if failure in ("wrong_partition", "wrong_scope"):
                await actual(db, **kwargs)
                await db.execute(
                    text(
                        "UPDATE audit_outbox SET chain_partition='tenant:wrong:pipeline' "
                        "WHERE idempotency_key=:key"
                        if failure == "wrong_partition"
                        else """UPDATE audit_outbox SET payload=payload - 'tenant_id'
                                WHERE idempotency_key=:key"""
                    ),
                    {"key": kwargs["idempotency_key"]},
                )
            return
        await actual(db, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "enqueue_audit_event", outage)
        async with flow.factory() as db:
            result = await pipeline.process_extraction_job(str(job_id), db)
            assert result["status"] == "lease_lost"
    async with flow.factory.begin() as db:
        job = await db.get(ExtractionJob, job_id)
        assert job.error_code == worker.SYNC_IN_FLIGHT
        job.processing_started_at -= 2 * worker.LEASE
    async with flow.factory() as db:
        result = await pipeline.process_extraction_job(str(job_id), db)
        assert result["error_code"] == worker.SYNC_UNCONFIRMED
    flow.ocr.assert_awaited_once()


async def test_http_case_binding_and_closed_input_contract(flow, held):
    import httpx
    from fastapi import FastAPI

    api = FastAPI()
    api.include_router(routes.router)
    endpoint = next(
        r
        for r in routes.router.routes
        if r.endpoint is routes.apply_failure_quarantine_terminal_disposition
    )
    dependency = next(
        d.call for d in endpoint.dependant.dependencies if d.name == "provider"
    )

    async def session():
        async with flow.factory() as db:
            yield db

    api.dependency_overrides[dependency] = lambda: held.provider
    api.dependency_overrides[routes.get_db_session] = session
    path = "/api/v2/pipeline/failure-quarantines/{}/disposition"
    payload = held.decision.model_dump(mode="json")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://local.test",
        headers={"X-Consent-Token": "synthetic"},
    ) as client:
        assert (
            await client.post(path.format(held.job.id), json=payload)
        ).status_code == 404
        target = path.format(held.case_id)
        assert (
            await client.post(target, json={**payload, "result": "synthetic"})
        ).status_code == 422
        resolved = await client.post(target, json=payload)
        assert resolved.status_code == 200
        assert resolved.json()["case_id"] == str(held.case_id)
        assert (await client.post(target, json=payload)).json() == resolved.json()
        assert held.consent.await_args.kwargs["token"] == "synthetic"
    await assert_durable(flow, held, resolved=True)


async def test_blocked_dispatch_yields_to_peer_until_audit_repaired(
    flow, held, monkeypatch
):
    from datetime import timedelta

    from tests.helpers.provider_source import synthetic_pdf

    first = held.job.id
    second = uuid.UUID(
        (await flow.upload("peer-upload", synthetic_pdf("peer")))["job_id"]
    )
    assert first != second
    async with flow.factory() as db:
        result = await pipeline.process_extraction_job(str(second), db)
        assert result["error_code"] == worker.SYNC_UNCONFIRMED
    assert flow.ocr.await_count == 2

    # Recreate the durable in-flight rows with real, matching dispatch receipts.
    # Expire both leases without changing their signed start timestamps.
    # Only the synchronous path uses the tenant-scoped due_jobs fixture.
    monkeypatch.setattr(worker, "_recover_submission", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "LEASE", timedelta(0))
    params = {"tenant": str(flow.tenant), "key": f"extraction:{first}:1:unconfirmed"}
    async with flow.factory.begin() as db:
        for job_id in (first, second):
            job = await db.get(ExtractionJob, job_id)
            job.status = "extracting"
            job.error_code = worker.SYNC_IN_FLIGHT
            job.completed_at = None
        await db.execute(
            text("""
                UPDATE audit_outbox SET status='dead_letter'
                WHERE tenant_id=:tenant AND idempotency_key=:key
            """),
            params,
        )

    clock = 100.0
    monkeypatch.setattr(worker, "monotonic", lambda: clock)
    sweep = worker._RecoverySweep()

    async def cycle():
        async with flow.factory() as db:
            return await worker.recover_one(db, sweep=sweep)

    with pytest.raises(worker._RecoveryDeferred):
        await cycle()
    assert sweep.after == (held.job.created_at, first)
    assert 0 < sweep.retry_at - clock <= 60
    assert await cycle()
    assert not await cycle()
    async with flow.factory() as db:
        blocked = await db.get(ExtractionJob, first)
        assert blocked.status == "extracting"
        assert blocked.error_code == worker.SYNC_IN_FLIGHT
        assert blocked.processing_started_at == held.job.processing_started_at
        assert blocked.attempt_count == 1
        assert (
            await db.get(ExtractionJob, second)
        ).error_code == worker.SYNC_UNCONFIRMED

    # The conflict persists across a retry. Only the synthetic repair permits
    # the original job to reach manual review.
    clock = sweep.retry_at
    with pytest.raises(worker._RecoveryDeferred):
        await cycle()
    async with flow.factory.begin() as db:
        await db.execute(
            text("""
                UPDATE audit_outbox SET status='pending'
                WHERE tenant_id=:tenant AND idempotency_key=:key
            """),
            params,
        )
    assert not await cycle()
    clock = sweep.retry_at
    assert await cycle()
    assert sweep.after is None
    assert not await cycle()
    async with flow.factory() as db:
        recovered = await db.get(ExtractionJob, first)
        assert recovered.status == "quarantined"
        assert recovered.error_code == worker.SYNC_UNCONFIRMED
        assert recovered.attempt_count == 1
        assert await sync.pending_sync_case(db, recovered) == held.case_id
    assert flow.ocr.await_count == 2
