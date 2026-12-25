"""Recovery boundaries with disposable PostgreSQL and synthetic provider doubles."""

import asyncio
import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, text

from app.ai.extractor import ProviderTimeoutError
from app.models.pipeline import ExtractionJob, ExtractionCandidateRecord
from app.services import pipeline_orchestrator as pipeline
from app.services import provider_ingestion_worker as worker
from tests.integration.test_provider_ingestion_reliability import flow as provider_flow

flow = provider_flow

pytestmark = [pytest.mark.postgres, pytest.mark.integration]


async def _recovery_events(db, tenant):
    result = await db.execute(
        text("""SELECT event_type, payload->>'status' FROM public.audit_outbox
                WHERE tenant_id=:tenant AND event_type IN
                    ('PROVIDER_OBJECT_RECOVERY', 'PROVIDER_OBJECT_RECOVERY_REQUESTED')
                ORDER BY event_type"""),
        {"tenant": str(tenant)},
    )
    return [tuple(row) for row in result]


@pytest.mark.parametrize("mode", ["timeout", "crash", "late_success", "lost_ack"])
async def test_sync_ambiguous_dispatch_only_one_start(flow, monkeypatch, mode):
    job_id = uuid.UUID((await flow.upload())["job_id"])
    monkeypatch.setattr(
        pipeline,
        "get_document_extraction_config",
        lambda: SimpleNamespace(provider="aws_textract", job_max_attempts=3),
    )
    entered, resume = asyncio.Event(), asyncio.Event()

    async def remote(*args, **kwargs):
        async with flow.factory() as inspect_db:
            row = await inspect_db.get(ExtractionJob, job_id)
            assert row.error_code == worker.SYNC_IN_FLIGHT and row.attempt_count == 1
            assert kwargs["request_id"] == str(job_id)
        entered.set()
        if mode in {"crash", "late_success"}:
            await resume.wait()
            return object()
        raise ProviderTimeoutError("synthetic")

    start = AsyncMock(side_effect=remote)
    monkeypatch.setattr(
        pipeline,
        "get_medical_document_extractor",
        lambda config: SimpleNamespace(extract_bytes=start),
    )
    async with flow.factory() as db:
        if mode == "lost_ack":
            commit = db.commit

            async def uncertain():
                await commit()
                if entered.is_set():
                    raise ConnectionError("synthetic lost acknowledgement")

            db.commit = uncertain
        task = asyncio.create_task(pipeline.process_extraction_job(str(job_id), db))
        await asyncio.wait_for(entered.wait(), timeout=5)
        if mode == "crash":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif mode != "late_success":
            assert (await task)["status"] in {"quarantined", "lease_lost"}
        async with flow.factory.begin() as other:
            row = await other.get(ExtractionJob, job_id)
            row.processing_started_at -= 2 * worker.LEASE
        async with flow.factory() as recovery:
            assert await worker.recover_one(recovery) is (
                mode in {"crash", "late_success"}
            )
        if mode == "late_success":
            resume.set()
            assert (await task)["status"] == "lease_lost"
    async with flow.factory() as db:
        assert not await worker.recover_one(db)
        job = await db.get(ExtractionJob, job_id)
        assert job.status == "quarantined" and not job.retryable
        assert job.error_code == worker.SYNC_UNCONFIRMED
        assert job.attempt_count == 1
        assert not await db.scalar(
            select(func.count())
            .select_from(ExtractionCandidateRecord)
            .where(ExtractionCandidateRecord.job_id == job_id)
        )
        assert (
            await db.scalar(
                text("SELECT count(*) FROM audit_outbox WHERE idempotency_key=:key"),
                {"key": f"extraction:{job_id}:1:unconfirmed"},
            )
            == 1
        )
    start.assert_awaited_once()


@pytest.mark.parametrize(
    "mode",
    [
        "success",
        "restart",
        "denied",
        "failed",
        "budget",
        "stale",
        "revoked_between_pages",
        "unversioned",
        "lost_stage_ack",
        "lost_stage_delete_ack",
        "lost_stage_replaced",
        "lost_stage_history",
        "expired_result",
        "cleanup_failure",
        "active_cleanup",
        "source_replaced",
        "lost_start_ack",
        "invalid_start_ack",
        "missing_start_ack",
        "lost_completion_ack",
        "expired_start",
    ],
)
async def test_recovery_drains_submitted_without_restarting(flow, monkeypatch, mode):
    from datetime import datetime, timezone, timedelta
    from unittest.mock import Mock
    from app.ai.async_textract import AsyncTextractProvider
    from app.models.pipeline import (
        DocumentStorage,
        ExtractionProviderJobRecord as Attempt,
        ExtractionRoutingRecord,
    )
    from app.services import (
        textract_async_runtime as runtime,
        provider_job_lifecycle as lifecycle,
    )
    from tests.ai_extraction.test_textract_source_staging import (
        _MemoryS3,
        _pdf,
        _stager,
    )
    from tests.integration.test_scenarios_10_19_postgres import _PipelineKms
    from tests.test_document_extractor import textract_response

    source = _pdf(2)
    job_id = uuid.UUID((await flow.upload(data=source))["job_id"])
    s3 = _MemoryS3()
    stager = _stager(source, s3)
    client = Mock()
    if mode == "unversioned":
        put = s3.put_object

        def unversioned_put(**kwargs):
            put(**kwargs)
            obj = s3.objects[(kwargs["Bucket"], kwargs["Key"])]
            obj.pop("VersionId")
            obj["ETag"] = "synthetic"
            return {"ETag": "synthetic"}

        monkeypatch.setattr(s3, "put_object", unversioned_put)
    if mode.startswith("lost_stage_"):
        put = s3.put_object

        def lost_ack(**kwargs):
            put(**kwargs)
            raise TimeoutError("synthetic lost PUT response")

        monkeypatch.setattr(s3, "put_object", lost_ack)
    client.start_document_analysis.return_value = {"JobId": uuid.uuid4().hex}
    starts = {}
    replay_start = mode in {"lost_start_ack", "invalid_start_ack", "missing_start_ack"}
    if replay_start or mode == "expired_start":

        def accept_then_lose_ack(**kwargs):
            token = kwargs["ClientRequestToken"]
            if token not in starts:
                starts[token] = uuid.uuid4().hex
                if mode == "invalid_start_ack":
                    return {"JobId": "not a valid id"}
                if mode == "missing_start_ack":
                    return {}
                raise TimeoutError("synthetic lost start receipt")
            return {"JobId": starts[token]}

        client.start_document_analysis.side_effect = accept_then_lose_ack
    provider = AsyncTextractProvider(region="ap-south-1", client=client)
    monkeypatch.setattr(
        runtime, "recheck_delegated_document_processing_trust", flow.trust
    )
    monkeypatch.setattr(
        pipeline,
        "validate_live_document_processing_request",
        AsyncMock(return_value=object()),
    )
    monkeypatch.setattr(pipeline, "get_encryption_provider", _PipelineKms)
    monkeypatch.setattr(
        pipeline, "_assess_extracted_identity", AsyncMock(return_value=None)
    )
    async with flow.factory() as db:
        job = await db.get(ExtractionJob, job_id)
        document = await db.get(DocumentStorage, job.document_id)
        document.storage_ref = "s3://pilot-bucket/synthetic.bin"
        job.processing_started_at = datetime.now(timezone.utc) - 2 * worker.LEASE
        job.status = "extracting"
        job.attempt_count = 1
        job.extractor_provider = "aws_textract"
        await db.flush()
        row, prepared = await runtime.prepare_and_create_provider_attempt(
            db,
            stager=stager,
            job_id=job_id,
            tenant_id=job.tenant_id,
            patient_id=job.patient_id,
            source_document_id=document.id,
            job_attempt_number=1,
            before_source_retrieval=flow.trust,
        )
        attempt_id = row.id
        start = runtime.start_async_provider_attempt(
            db,
            provider_attempt_id=attempt_id,
            prepared=prepared,
            stager=stager,
            provider=provider,
            before_provider_submission=flow.trust,
        )
        if mode.startswith("lost_stage_"):
            with pytest.raises(
                runtime.TextractSourceStagingError, match="STAGING_UNAVAILABLE"
            ):
                await start
            assert row.status == "FAILED_TERMINAL"
            assert await worker.recover_one(db)
            assert len(s3.objects) == 1
            from app.services.provider_object_receipts import STAGE, ObjectReceipt

            receipt = ObjectReceipt(STAGE, flow.tenant, row.id)
            async with flow.factory.begin() as restart:
                saved = await receipt.read(restart)
                assert (
                    saved is not None and saved.response_payload["state"] == "reserved"
                )
                staged = s3.objects[prepared.location]
                assert (
                    staged["Metadata"]["write-id"] == saved.response_payload["write_id"]
                )
                if mode == "lost_stage_replaced":
                    staged["Metadata"]["write-id"] = uuid.uuid4().hex
                versions = [{"Key": prepared.key, "VersionId": staged["VersionId"]}]
                if mode == "lost_stage_history":
                    versions.append({"Key": prepared.key, "VersionId": "unknown"})
                s3.list_object_versions = Mock(
                    return_value={"Versions": versions, "IsTruncated": False}
                )
                old = await restart.get(Attempt, row.id)
                old.updated_at = datetime.now(timezone.utc) - timedelta(hours=1)
            eligible = mode in {"lost_stage_ack", "lost_stage_delete_ack"}
            async with flow.factory.begin() as restart:
                assert await stager.cleanup_terminal_attempts(
                    restart, dry_run=True
                ) == int(eligible)
                assert s3.delete_calls == 0
                assert await stager.cleanup_terminal_attempts(restart) == 0
                facts = (await receipt.read(restart)).response_payload
                assert facts["state"] == ("stored" if eligible else "reserved")
                if eligible:
                    assert facts["version"] == "synthetic-version"
            assert s3.delete_calls == 0
            if mode == "lost_stage_delete_ack":
                delete = s3.delete_object

                def lose_delete_response(**kwargs):
                    delete(**kwargs)
                    raise TimeoutError("synthetic lost DELETE response")

                monkeypatch.setattr(s3, "delete_object", lose_delete_response)
                async with flow.factory.begin() as restart:
                    assert await stager.cleanup_terminal_attempts(restart) == 0
                    assert (await receipt.read(restart)).response_payload[
                        "state"
                    ] == "stored"
                assert s3.delete_calls == 1
            async with flow.factory.begin() as restart:
                assert await stager.cleanup_terminal_attempts(restart) == int(
                    mode == "lost_stage_ack"
                )
                assert (await receipt.read(restart)).response_payload["state"] == (
                    "cleaned" if eligible else "reserved"
                )
                actions = await restart.scalar(
                    text(
                        "SELECT count(*) FROM audit_outbox WHERE tenant_id=:t AND event_type='PROVIDER_OBJECT_RECOVERY'"
                    ),
                    {"t": str(flow.tenant)},
                )
                assert actions == int(eligible)
            assert s3.delete_calls == int(eligible)
            assert (prepared.location in s3.objects) != eligible
            client.start_document_analysis.assert_not_called()
            return
        if mode == "unversioned":
            with pytest.raises(
                runtime.TextractSourceStagingError, match="VERSION_REQUIRED"
            ):
                await start
            client.start_document_analysis.assert_not_called()
            assert row.status == "FAILED_TERMINAL"
            assert await worker.recover_one(db)
            await db.refresh(job)
            assert job.status == "quarantined" and not job.retryable
            assert job.error_code == "ASYNC_FAILED_TERMINAL"
            client.start_document_analysis.assert_not_called()
            return
        await start
        assert row.status == (
            "LOCAL_WAIT_EXPIRED"
            if replay_start or mode == "expired_start"
            else "SUBMITTED"
        )
        assert (
            client.start_document_analysis.call_args.kwargs["DocumentLocation"][
                "S3Object"
            ]["Version"]
            == "synthetic-version"
        )

    if mode == "active_cleanup":
        async with flow.factory.begin() as db:
            with pytest.raises(
                runtime.TextractSourceStagingError, match="CLEANUP_HELD"
            ):
                await stager.delete(
                    db=db, tenant_id=flow.tenant, provider_attempt_id=attempt_id
                )
        assert s3.delete_calls == 0 and prepared.location in s3.objects

    if replay_start:
        assert s3.delete_calls == 0 and prepared.location in s3.objects
    max_attempts = 1 if replay_start else 3

    async def poll(status):
        async with flow.factory.begin() as db:
            row = await db.get(Attempt, attempt_id)
            row.next_reconcile_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            if mode == "budget":
                row.reconciliation_attempt_count = 3
            if mode == "expired_start":
                row.provider_started_at -= timedelta(days=2)
        # The poller is global. Other tests leave durable, active attempts
        # in this database. Model their owners with real row locks so this
        # synthetic provider cannot consume their retry budgets or deadlines.
        async with flow.factory.begin() as peers, flow.factory.begin() as db:
            await peers.execute(
                select(Attempt.id)
                .where(Attempt.id != attempt_id)
                .with_for_update(skip_locked=True)
            )
            claims = await lifecycle.claim_due_provider_reconciliations(
                db, include_submitted=True, batch_size=100, max_attempts=max_attempts
            )
            own = [c for c in claims if c.provider_attempt_id == attempt_id]
            assert claims == own
            if mode in {"budget", "expired_start"}:
                assert not own
                assert (
                    await db.get(Attempt, attempt_id)
                ).status == "PROVIDER_UNREACHABLE_MANUAL_REVIEW"
                return
            (claim,) = own
        client.get_document_analysis.return_value = {"JobStatus": status}
        callback = runtime.make_textract_reconciliation_callback(
            session_factory=flow.factory, provider=provider, stager=stager
        )
        outcome = await callback(claim)
        async with flow.factory.begin() as db:
            row = await lifecycle.apply_reconciliation_outcome(
                db, claim=claim, outcome=outcome, max_attempts=max_attempts
            )
            assert row.status == ("FAILED_TERMINAL" if status == "FAILED" else status)

    async def drain():
        await runtime.drain_provider_results(
            flow.factory, provider=provider, stager=stager
        )

    if replay_start:
        provider = AsyncTextractProvider(region="ap-south-1", client=client)
        await poll("SUBMITTED")
        original, replay = client.start_document_analysis.call_args_list
        assert original.kwargs == replay.kwargs
        assert len(starts) == 1 and s3.put_calls == 1
        async with flow.factory() as db:
            assert (await db.get(Attempt, attempt_id)).provider_job_id == next(
                iter(starts.values())
            )
    await poll("FAILED" if mode == "failed" else "IN_PROGRESS")
    if mode in {"failed", "budget", "expired_start"}:
        async with flow.factory() as db:
            assert await worker.recover_one(db)
            job = await db.get(ExtractionJob, job_id)
            assert job.status == "quarantined" and not job.retryable
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM audit_outbox WHERE tenant_id=:tenant AND event_type='EXTRACTION_JOB_FAILED'"
                    ),
                    {"tenant": str(flow.tenant)},
                )
                == 1
            )
        assert client.start_document_analysis.call_count == 1
        return
    await poll("SUCCEEDED")
    if mode in {"expired_result", "source_replaced"}:
        if mode == "source_replaced":
            stager.storage.source = _pdf(3)
        else:
            async with flow.factory.begin() as db:
                old = await db.get(Attempt, attempt_id)
                old.result_retrieval_deadline_at = datetime.now(
                    timezone.utc
                ) - timedelta(seconds=1)
                old.reconciliation_deadline_at = old.result_retrieval_deadline_at
        client.get_document_analysis.reset_mock()
        await drain()
        client.get_document_analysis.assert_not_called()
        async with flow.factory() as db:
            assert (await db.get(Attempt, attempt_id)).status == "FAILED_TERMINAL"
            assert await worker.recover_one(db)
            assert (await db.get(ExtractionJob, job_id)).status == "quarantined"
            assert (
                await db.scalar(
                    select(ExtractionCandidateRecord.id).where(
                        ExtractionCandidateRecord.job_id == job_id
                    )
                )
                is None
            )
        client.start_document_analysis.assert_called_once()
        return
    response = textract_response(pages=2)
    response["JobStatus"] = "SUCCEEDED"
    response["Blocks"][0]["Page"] = 1
    response["Blocks"].append(
        {"BlockType": "LINE", "Page": 2, "Id": "second", "Text": "synthetic"}
    )
    client.get_document_analysis.return_value = response
    if mode == "revoked_between_pages":
        client.get_document_analysis.reset_mock()
        response["NextToken"] = "synthetic-continued"

        async def revoke(**kwargs):
            if client.get_document_analysis.call_count:
                raise pipeline.DelegatedClinicalTrustError("REVOKED")

        flow.trust.side_effect = revoke
    if mode == "denied":
        flow.trust.side_effect = pipeline.DelegatedClinicalTrustError("REVOKED")
    if mode in {"restart", "stale"}:
        if mode == "restart":
            audit = pipeline.enqueue_audit_event

            async def interrupt(*args, **kwargs):
                if kwargs["event_type"] == "EXTRACTION_JOB_ROUTED":
                    raise RuntimeError("synthetic interrupted final commit")
                return await audit(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(pipeline, "enqueue_audit_event", interrupt)
                await drain()
        else:
            retrieve = provider.retrieve_complete_result

            async def expire(**kwargs):
                async with flow.factory.begin() as other:
                    owner = await other.get(Attempt, attempt_id)
                    owner.next_reconcile_at = datetime.now(timezone.utc) - timedelta(
                        seconds=1
                    )
                return await retrieve(**kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(provider, "retrieve_complete_result", expire)
                await drain()
            assert s3.delete_calls == 0
        async with flow.factory() as db:
            interrupted = await db.get(Attempt, attempt_id)
            assert interrupted.status == "FETCHING_RESULTS"
            # Even a rollback after remote deletion leaves a committed request,
            # while an expired owner never obtains one or publishes success.
            assert await _recovery_events(db, flow.tenant) == (
                [("PROVIDER_OBJECT_RECOVERY_REQUESTED", "STARTED")]
                if mode == "restart"
                else []
            )
            assert (
                interrupted.reconciliation_deadline_at > interrupted.next_reconcile_at
            )
            assert (await db.get(ExtractionJob, job_id)).status == "extracting"
            assert not await db.scalar(
                select(ExtractionCandidateRecord.id).where(
                    ExtractionCandidateRecord.job_id == job_id
                )
            )
        await poll("SUCCEEDED")
        client.get_document_analysis.return_value = response
    if mode == "lost_completion_ack":
        publish = pipeline.publish_async_result

        async def publish_then_disconnect(*args, **kwargs):
            await publish(*args, **kwargs)
            raise ConnectionError("synthetic lost completion receipt")

        with monkeypatch.context() as patch:
            patch.setattr(pipeline, "publish_async_result", publish_then_disconnect)
            await drain()
        async with flow.factory() as db:
            assert (await db.get(Attempt, attempt_id)).status == "COMPLETE"
            assert (await db.get(ExtractionJob, job_id)).status == "source_only"
        client.get_document_analysis.reset_mock()
    if mode == "cleanup_failure":
        with monkeypatch.context() as patch:
            patch.setattr(s3, "delete_object", Mock(side_effect=TimeoutError))
            await drain()
        async with flow.factory.begin() as db:
            pending = await db.get(Attempt, attempt_id)
            assert pending.status == "RECONCILING"
            assert not pending.result_retrieval_complete
            assert (await db.get(ExtractionJob, job_id)).status == "extracting"
            assert prepared.location in s3.objects
            for model in (ExtractionCandidateRecord, ExtractionRoutingRecord):
                assert (
                    await db.scalar(select(model.id).where(model.job_id == job_id))
                    is None
                )
            assert (
                await db.scalar(
                    text(
                        "SELECT count(*) FROM audit_outbox WHERE tenant_id=:t AND event_type='PROVIDER_OBJECT_RECOVERY'"
                    ),
                    {"t": str(flow.tenant)},
                )
                == 0
            )
        await poll("SUCCEEDED")
        client.get_document_analysis.return_value = response
    await asyncio.gather(drain(), drain())
    await drain()
    async with flow.factory() as db:
        job = await db.get(ExtractionJob, job_id)
        row = await db.get(Attempt, attempt_id)
        denied = mode in {"denied", "revoked_between_pages"}
        if mode == "revoked_between_pages":
            client.get_document_analysis.assert_called_once()
        assert row.status == ("FAILED_TERMINAL" if denied else "COMPLETE")
        assert job.status == ("quarantined" if denied else "source_only")
        assert not job.retryable and job.attempt_count == 1
        for model in [ExtractionCandidateRecord, ExtractionRoutingRecord]:
            assert await db.scalar(
                select(func.count()).select_from(model).where(model.job_id == job_id)
            ) == (0 if denied else 1)
        assert await db.scalar(
            text(
                "SELECT count(*) FROM audit_outbox WHERE tenant_id=:tenant AND event_type='EXTRACTION_JOB_ROUTED'"
            ),
            {"tenant": str(flow.tenant)},
        ) == (0 if denied else 1)
        assert await _recovery_events(db, flow.tenant) == [
            ("PROVIDER_OBJECT_RECOVERY", "SUCCESS"),
            ("PROVIDER_OBJECT_RECOVERY_REQUESTED", "STARTED"),
        ]
    if mode == "lost_completion_ack":
        client.get_document_analysis.assert_not_called()
    if replay_start:
        assert client.start_document_analysis.call_count == 2
        assert len(starts) == 1  # One remote job for the two identical API requests.
    else:
        client.start_document_analysis.assert_called_once()
    assert s3.delete_calls == 1
    assert not s3.objects


async def test_versioned_cleanup_rotates_failed_rows_after_grace(flow):
    from datetime import datetime, timedelta, timezone
    from app.models.pipeline import DocumentStorage
    from app.services import (
        textract_async_runtime as runtime,
        provider_job_lifecycle as lifecycle,
    )
    from app.services.textract_source_staging import (
        record_staged_source,
        reserve_staged_source,
    )
    from tests.ai_extraction.test_textract_source_staging import (
        _MemoryS3,
        _pdf,
        _stager,
    )

    source = _pdf(2)
    job_id = uuid.UUID((await flow.upload(data=source))["job_id"])
    s3 = _MemoryS3()
    stager = _stager(source, s3)
    keys = {}
    async with flow.factory.begin() as db:
        job = await db.get(ExtractionJob, job_id)
        doc = await db.get(DocumentStorage, job.document_id)
        doc.storage_ref = "s3://pilot-bucket/synthetic.bin"
        await db.flush()
        for i in range(1, 30):
            row, prepared = await runtime.prepare_and_create_provider_attempt(
                db,
                stager=stager,
                job_id=job_id,
                tenant_id=job.tenant_id,
                patient_id=job.patient_id,
                source_document_id=doc.id,
                job_attempt_number=i,
                before_source_retrieval=flow.trust,
            )
            write_id = await reserve_staged_source(db, prepared)
            staged = await stager.stage(
                prepared, before_write=flow.trust, write_id=write_id
            )
            await record_staged_source(db, prepared, staged)
            row = await lifecycle.transition_provider_attempt(
                db,
                provider_attempt_id=row.id,
                expected_version=row.version,
                target_status="FAILED_TERMINAL",
            )
            if i < 29:
                row.updated_at = datetime.now(timezone.utc) - timedelta(hours=1)
                keys[row.id] = prepared.location
            else:
                young = prepared.location
    blocked = keys[min(keys)]
    s3.objects[blocked]["VersionId"] = "replacement"
    async with flow.factory.begin() as db:
        assert await stager.cleanup_terminal_attempts(db, dry_run=True) == 24
    assert s3.delete_calls == 0
    async with flow.factory.begin() as db:
        assert await stager.cleanup_terminal_attempts(db) == 24
    async with flow.factory.begin() as db:
        assert await stager.cleanup_terminal_attempts(db) == 3
    async with flow.factory.begin() as db:
        assert await stager.cleanup_terminal_attempts(db) == 0
        assert (
            await db.scalar(
                text(
                    "SELECT count(*) FROM audit_outbox WHERE tenant_id=:t AND event_type='PROVIDER_OBJECT_RECOVERY'"
                ),
                {"t": str(flow.tenant)},
            )
            == 27
        )
    assert set(s3.objects) == {young, blocked}
    assert s3.delete_calls == 27


@pytest.mark.parametrize(
    "mode",
    [
        "no_ack",
        "ack",
        "replaced",
        "hold",
        "expired",
        "outage",
        "audit_failure",
        "audit_conflict",
        "audit_dead_letter",
        "noncanonical_receipt",
        "noncanonical_patient",
        "conflicting_status",
        "delete_failure",
        "lost_delete_ack",
        "request_failure",
        "erased",
        "concurrent",
        "referenced",
    ],
)
async def test_encrypted_archive_recovery_after_abrupt_exit(flow, monkeypatch, mode):
    from app.services import provider_archive_recovery as recovery
    from app.services.provider_object_receipts import ObjectReceipt
    from app.api.v2 import pipeline_routes as routes
    from app.security.erasure_registry import (
        _PatientErasedSignal,
        ErasureRegistryUnavailable,
    )

    class AbruptExit(BaseException):
        pass

    async def sweep(*, dry_run=True):
        async with flow.factory.begin() as db:
            return await recovery.reconcile_archives(db, flow.storage, dry_run=dry_run)

    async def age():
        async with flow.factory.begin() as db:
            await db.execute(
                text("""UPDATE mutation_idempotency SET created_at=now()-interval '2 hours'
                WHERE tenant_id=:t AND operation='provider.archive.put.v1'"""),
                {"t": str(flow.tenant)},
            )

    async def receipt():
        async with flow.factory() as db:
            return (
                await db.execute(
                    text("""SELECT response_payload FROM mutation_idempotency
                WHERE tenant_id=:t AND operation='provider.archive.put.v1'"""),
                    {"t": str(flow.tenant)},
                )
            ).scalar_one()

    if mode == "referenced":
        await flow.upload()
        assert (await receipt())["state"] == "accepted"
        async with flow.factory.begin() as db:
            await db.execute(
                text(
                    """UPDATE mutation_idempotency SET response_payload=response_payload||'{"state":"stored"}'::jsonb WHERE tenant_id=:t AND operation='provider.archive.put.v1'"""
                ),
                {"t": str(flow.tenant)},
            )
    else:

        async def die(*args, **kwargs):
            if mode == "concurrent":
                await age()
                assert (await sweep(dry_run=False)).get("busy") == 1
                assert len(flow.objects()) == 1
            raise AbruptExit

        with monkeypatch.context() as patch, pytest.raises(AbruptExit):
            if mode == "no_ack":
                patch.setattr(recovery.ArchiveWrite, "confirm", die)
            else:
                patch.setattr(routes, "enqueue_audit_event", die)
            await flow.upload()
        assert (await receipt())["state"] == (
            "reserved" if mode == "no_ack" else "stored"
        )
        assert await flow.counts() == (0, 0, 0, 0)
    if mode != "concurrent":
        assert not (await sweep(dry_run=False)).get("cleaned")
    (original,) = flow.objects()
    encrypted = original.read_bytes()
    await age()
    if mode == "referenced":
        assert (await sweep(dry_run=False))["retained"] == 1
        assert (await receipt())["state"] == "retained"
        assert original.read_bytes() == encrypted
        return
    assert (await sweep())["eligible"] == 1
    assert original.read_bytes() == encrypted
    if mode == "no_ack":
        assert (await sweep(dry_run=False))["confirmed"] == 1
        assert original.read_bytes() == encrypted
        stat = original.stat()
        assert (await receipt())[
            "version"
        ] == f"{stat.st_dev}:{stat.st_ino}:{stat.st_ctime_ns}"
    with monkeypatch.context() as patch:
        if mode == "replaced":
            original.write_bytes(b"changed")
        elif mode == "expired":
            async with flow.factory.begin() as db:
                await db.execute(
                    text("""UPDATE mutation_idempotency
                            SET retention_expires_at=clock_timestamp()-interval '1 second'
                            WHERE tenant_id=:t AND operation='provider.archive.put.v1'"""),
                    {"t": str(flow.tenant)},
                )
        elif mode == "hold":
            async with flow.factory.begin() as db:
                await db.execute(
                    text(
                        "UPDATE mutation_idempotency SET retention_expires_at=now()+interval '1 year' WHERE tenant_id=:t AND operation='provider.archive.put.v1'"
                    ),
                    {"t": str(flow.tenant)},
                )
        elif mode == "outage":
            patch.setattr(
                recovery,
                "check_erasure_registry",
                AsyncMock(side_effect=ErasureRegistryUnavailable()),
            )
        elif mode == "erased":
            patch.setattr(
                recovery,
                "check_erasure_registry",
                AsyncMock(side_effect=_PatientErasedSignal(str(flow.patient))),
            )
        elif mode == "audit_failure":
            patch.setattr(ObjectReceipt, "audit", AsyncMock(side_effect=RuntimeError))
        elif mode == "conflicting_status":
            async with flow.factory.begin() as db:
                await db.execute(
                    text("""UPDATE mutation_idempotency SET response_status=200
                            WHERE tenant_id=:t AND operation='provider.archive.put.v1'"""),
                    {"t": str(flow.tenant)},
                )
        elif mode == "noncanonical_patient":
            async with flow.factory.begin() as db:
                await db.execute(
                    text("""UPDATE mutation_idempotency
                            SET response_payload=response_payload ||
                                jsonb_build_object('patient',CAST(:patient AS text))
                            WHERE tenant_id=:t AND operation='provider.archive.put.v1'"""),
                    {"t": str(flow.tenant), "patient": flow.patient.hex},
                )
        elif mode == "noncanonical_receipt":
            # The UUID parser accepts compact strings, but receipt transitions
            # use the canonical string key. Never unlink before this check.
            async with flow.factory.begin() as db:
                await db.execute(
                    text("""UPDATE mutation_idempotency
                            SET resource_id=replace(resource_id,'-',''),
                                idempotency_key=replace(idempotency_key,'-','')
                            WHERE tenant_id=:t AND operation='provider.archive.put.v1'"""),
                    {"t": str(flow.tenant)},
                )
        elif mode in {"audit_conflict", "audit_dead_letter"}:
            # A conflicting or dead-lettered event cannot attest to cleanup.
            enqueue = recovery.ObjectReceipt.audit

            async def conflicting(self, db, action):
                await enqueue(self, db, action)
                await db.execute(
                    text(
                        "UPDATE public.audit_outbox SET status='dead_letter' WHERE tenant_id=:tenant"
                        if mode == "audit_dead_letter"
                        else "UPDATE public.audit_outbox SET actor_id='unexpected' WHERE tenant_id=:tenant"
                    ),
                    {"tenant": str(flow.tenant)},
                )
                await enqueue(self, db, action)

            patch.setattr(ObjectReceipt, "audit", conflicting)
        elif mode == "request_failure":
            from app.services import provider_object_receipts as journal

            enqueue = journal.enqueue_audit_event

            async def reject_request(*args, **kwargs):
                if kwargs["event_type"] == "PROVIDER_OBJECT_RECOVERY_REQUESTED":
                    raise RuntimeError("synthetic unavailable audit")
                await enqueue(*args, **kwargs)

            patch.setattr(journal, "enqueue_audit_event", reject_request)
        elif mode == "lost_delete_ack":
            unlink = type(original).unlink
            deleted = []

            def delete_and_disconnect(path):
                unlink(path)
                if path == original:
                    deleted.append(path)
                    raise ConnectionError("synthetic lost acknowledgement")

            patch.setattr(type(original), "unlink", delete_and_disconnect)
            # Other scenarios intentionally leave held rows in this shared
            # database. Check the exact file and tenant, not a global total.
            assert (await sweep(dry_run=False)).get("held", 0) >= 1
            assert deleted == [original]
            assert not original.exists()
            assert (await receipt())["state"] == "stored"
            async with flow.factory() as observer:
                assert await _recovery_events(observer, flow.tenant) == [
                    ("PROVIDER_OBJECT_RECOVERY_REQUESTED", "STARTED")
                ]
        elif mode == "delete_failure":
            patch.setattr(
                type(original),
                "unlink",
                lambda *a: (_ for _ in ()).throw(PermissionError()),
            )
        if mode in {
            "replaced",
            "hold",
            "outage",
            "erased",
            "audit_failure",
            "audit_conflict",
            "audit_dead_letter",
            "noncanonical_receipt",
            "noncanonical_patient",
            "conflicting_status",
            "delete_failure",
            "request_failure",
        }:
            assert (await sweep(dry_run=False)).get("held", 0) >= 1
            assert original.exists()
            assert (await receipt())["state"] == "stored"
            async with flow.factory() as db:
                assert (
                    await db.scalar(
                        text(
                            "SELECT count(*) FROM public.audit_outbox WHERE tenant_id=:tenant AND event_type='PROVIDER_OBJECT_RECOVERY'"
                        ),
                        {"tenant": str(flow.tenant)},
                    )
                    == 0
                )
    if mode in {
        "replaced",
        "hold",
        "erased",
        "noncanonical_receipt",
        "noncanonical_patient",
        "conflicting_status",
    }:
        return
    assert (await sweep(dry_run=False))["cleaned"] == 1
    assert not original.exists()
    assert (await receipt())["state"] == "cleaned"
    assert not (await sweep(dry_run=False)).get("cleaned")
    async with flow.factory() as db:
        assert (
            await db.scalar(
                text(
                    "SELECT count(*) FROM audit_outbox WHERE tenant_id=:t AND event_type='PROVIDER_OBJECT_RECOVERY'"
                ),
                {"t": str(flow.tenant)},
            )
            == 1
        )
    async with flow.factory() as observer:
        assert await _recovery_events(observer, flow.tenant) == [
            ("PROVIDER_OBJECT_RECOVERY", "SUCCESS"),
            ("PROVIDER_OBJECT_RECOVERY_REQUESTED", "STARTED"),
        ]
    assert not (await flow.upload())["duplicate"]
    assert len(flow.objects()) == 1


@pytest.mark.parametrize(
    "mode",
    [
        "matching",
        "replacement",
        "missing_ack",
        "changed_after_binding",
        "multiple",
        "held",
        "unversioned",
        "hidden",
        "absent",
    ],
)
async def test_s3_archive_generation_requires_exact_ownership(flow, monkeypatch, mode):
    from unittest.mock import Mock
    from app.services.document_storage import S3EncryptedDocumentStorage
    from app.services.provider_archive_recovery import ArchiveWrite, reconcile_archives
    from app.api.v2 import pipeline_routes as routes
    from app.core.config import DocumentStorageConfig
    import base64

    class AbruptExit(BaseException):
        pass

    bucket = f"synthetic-{flow.tenant.hex}"
    client = Mock()
    version = None if mode == "unversioned" else "synthetic-original"
    etag = "synthetic-etag"
    client.put_object.return_value = {"VersionId": version, "ETag": etag}
    monkeypatch.setattr("boto3.client", lambda *a, **kw: client)
    storage = S3EncryptedDocumentStorage(
        DocumentStorageConfig(
            provider="s3",
            environment="test",
            s3_bucket=bucket,
            s3_region="ap-south-1",
            s3_kms_key_id="alias/synthetic",
            encryption_key=base64.urlsafe_b64encode(b"s" * 32).decode(),
        )
    )
    monkeypatch.setattr(routes, "get_document_storage", lambda: storage)
    if mode in {"missing_ack", "multiple", "changed_after_binding"}:
        monkeypatch.setattr(
            ArchiveWrite, "confirm", AsyncMock(side_effect=AbruptExit())
        )
    else:
        monkeypatch.setattr(
            routes, "enqueue_audit_event", AsyncMock(side_effect=AbruptExit())
        )
    with pytest.raises(AbruptExit):
        await flow.upload()
    original = client.put_object.call_args.kwargs
    assert original["IfNoneMatch"] == "*"
    assert original["ServerSideEncryption"] == "aws:kms"
    key = original["Key"]
    client.head_object.return_value = {
        "VersionId": "other" if mode == "replacement" else version,
        "ETag": etag,
        "ChecksumSHA256": original["ChecksumSHA256"],
        "ServerSideEncryption": "aws:kms",
        "ObjectLockLegalHoldStatus": "ON" if mode == "held" else "OFF",
    }
    client.get_object_retention.return_value = {"Retention": {}}
    client.delete_object.return_value = {"VersionId": version}
    if mode in {"hidden", "absent"}:
        from botocore.exceptions import ClientError

        missing = ClientError({"Error": {"Code": "404"}}, "HeadObject")
        client.head_object.side_effect = [
            missing,
            missing if mode == "absent" else client.head_object.return_value,
        ]
    client.list_object_versions.return_value = {
        "Versions": [{"Key": key, "VersionId": version}],
        "IsTruncated": mode == "multiple",
    }
    async with flow.factory.begin() as db:
        await db.execute(
            text(
                "UPDATE mutation_idempotency SET created_at=now()-interval '2 hours' WHERE tenant_id=:t AND operation='provider.archive.put.v1'"
            ),
            {"t": str(flow.tenant)},
        )
        await reconcile_archives(db, storage, dry_run=False)
        if mode in {"hidden", "absent"}:
            client.head_object.assert_called_with(
                Bucket=bucket, Key=key, VersionId=version
            )
            client.delete_object.assert_not_called()
            state = await db.scalar(
                text(
                    "SELECT response_payload->>'state' FROM mutation_idempotency WHERE tenant_id=:t AND operation='provider.archive.put.v1'"
                ),
                {"t": str(flow.tenant)},
            )
            assert state == ("stored" if mode == "hidden" else "cleaned")
            return
    if mode in {"missing_ack", "changed_after_binding"}:
        client.delete_object.assert_not_called()
        if mode == "changed_after_binding":
            client.head_object.return_value["VersionId"] = "replacement"
        async with flow.factory.begin() as db:
            await reconcile_archives(db, storage, dry_run=False)
    if mode in {"replacement", "multiple", "held", "changed_after_binding"}:
        client.delete_object.assert_not_called()
    elif mode == "unversioned":
        # An ETag alone cannot distinguish identical replacement bytes.
        client.delete_object.assert_not_called()
        async with flow.factory() as db:
            assert (
                await db.scalar(
                    text(
                        "SELECT response_payload->>'state' FROM mutation_idempotency WHERE tenant_id=:t AND operation='provider.archive.put.v1'"
                    ),
                    {"t": str(flow.tenant)},
                )
                == "stored"
            )
    else:
        client.delete_object.assert_called_once_with(
            Bucket=bucket, Key=key, VersionId=version
        )


async def test_archive_sweep_passes_25_uncertain_generations(flow):
    from app.services.provider_archive_recovery import ArchiveWrite, reconcile_archives

    # One durable receipt per interrupted writer. The first batch has no
    # deletable object, including an identical copy with a different inode.
    paths = []
    upload = SimpleNamespace(tenant=flow.tenant, patient=flow.patient, content_lock=23)
    async with flow.factory() as db:
        for index in range(28):
            archive = ArchiveWrite(db, upload, uuid.uuid4(), flow.storage)
            stored = await flow.storage.put_document(
                b"synthetic",
                tenant_id=str(flow.tenant),
                patient_id=str(flow.patient),
                mime_type="application/pdf",
                reserve=archive.reserve,
            )
            await archive.confirm(stored)
            path = flow.storage.root / stored.object_key
            paths.append(path)
            if index < 25:
                replacement = path.with_suffix(".copy")
                replacement.write_bytes(path.read_bytes())
                replacement.replace(path)
    async with flow.factory.begin() as db:
        await db.execute(
            text("""UPDATE mutation_idempotency SET created_at=created_at-interval '2 days'
                    WHERE tenant_id=:tenant AND operation='provider.archive.put.v1'"""),
            {"tenant": str(flow.tenant)},
        )
        await db.execute(
            text("""UPDATE mutation_idempotency SET resource_id='broken'
                    WHERE tenant_id=:tenant AND response_payload->>'file'=:file"""),
            {"tenant": str(flow.tenant), "file": paths[0].name},
        )

    async def sweep(dry_run):
        async with flow.factory.begin() as db:
            return await reconcile_archives(db, flow.storage, dry_run=dry_run)

    assert (await sweep(True)) == {"held": 25}
    assert await sweep(False) == {"held": 25}
    assert len(flow.objects()) == 28
    assert (await sweep(False))["cleaned"] == 3
    assert not (await sweep(False)).get("cleaned")
    assert set(flow.objects()) == set(paths[:25])
    async with flow.factory.begin() as db:
        rows = (
            await db.execute(
                text("""SELECT actor_id, payload FROM audit_outbox
                    WHERE tenant_id=:tenant AND event_type='PROVIDER_OBJECT_RECOVERY'"""),
                {"tenant": str(flow.tenant)},
            )
        ).all()
        assert len(rows) == 3
        assert len({r.payload["target_id"] for r in rows}) == 3
        for row in rows:
            assert row.actor_id == "SYSTEM_PIPELINE"
            assert row.payload["metadata"] == {
                "operation": "provider.archive.put.v1",
                "action": "archive_cleanup",
            }


@pytest.mark.parametrize(
    ("kind", "action"),
    [
        ("provider.archive.put.v1", "archive_cleanup"),
        ("provider.archive.put.v1", "retained"),
        ("provider.stage.put.v1", "stage_cleanup"),
    ],
)
async def test_operational_recovery_audit_survives_lost_ledger_ack(
    flow, monkeypatch, kind, action
):
    from app.observability import audit_ledger
    from app.security.audit_context import (
        bind_trusted_audit_hospital,
        reset_trusted_audit_scope,
    )
    from app.services import audit_outbox_processor as processor
    from app.services.provider_object_receipts import ObjectReceipt

    # Use the disposable test engine for the independent ledger transaction.
    monkeypatch.setattr(
        audit_ledger, "get_async_engine", lambda: flow.factory.kw["bind"]
    )
    tenant = str(flow.tenant)
    scope = f"tenant:{tenant}:pipeline"
    receipt = ObjectReceipt(kind, flow.tenant, uuid.uuid4())
    actor = "SYSTEM_PIPELINE"
    event = "PROVIDER_OBJECT_RECOVERY"
    metadata = {"operation": kind, "action": action}
    unrelated = bind_trusted_audit_hospital(str(uuid.uuid4()))
    try:
        async with flow.factory.begin() as db:
            await receipt.audit(db, action)
            await receipt.audit(db, action)
    finally:
        reset_trusted_audit_scope(unrelated)

    async with flow.factory.begin() as db:
        row = (
            await db.execute(
                text("""SELECT * FROM public.audit_outbox WHERE tenant_id=:tenant"""),
                {"tenant": tenant},
            )
        ).one()
        assert row.patient_id is None and row.chain_partition == scope
        assert row.event_type == event and row.actor_id == actor
        target = row.payload["target_id"]
        expected = hashlib.sha256(
            f"{tenant}:{kind}:{receipt.resource}".encode()
        ).hexdigest()
        assert target == f"provider-object:{expected}"
        assert str(receipt.resource) not in target and str(flow.patient) not in target
        assert row.idempotency_key == f"{target}:{action}"
        assert row.payload == {
            "target_id": target,
            "status": "SUCCESS",
            "metadata": metadata,
            "tenant_id": tenant,
            "hospital_id": tenant,
            "audit_domain": "pipeline",
        }

    async def drain():
        # Only take the synthetic row, ahead of other suites' pending work.
        async with flow.factory.begin() as db:
            await db.execute(
                text(
                    "UPDATE public.audit_outbox SET available_at='1970-01-01' WHERE id=:id"
                ),
                {"id": row.id},
            )
        async with flow.factory() as db:
            return await processor.process_outbox_batch(
                db, batch_size=1, worker_id="synthetic"
            )

    append = processor.append_audit_log_for_stored_partition

    async def lose_ack(**kwargs):
        assert kwargs["stored_partition"] == scope
        assert await append(**kwargs)
        raise ConnectionError("synthetic acknowledgement loss")

    with monkeypatch.context() as patch:
        patch.setattr(processor, "append_audit_log_for_stored_partition", lose_ack)
        assert (await drain())["retried"] == 1
    async with flow.factory() as db:
        assert (
            await db.scalar(
                text(
                    "SELECT count(*) FROM public.audit_ledger WHERE chain_scope=:scope"
                ),
                {"scope": scope},
            )
            == 1
        )
    assert (await drain())["processed"] == 1
    async with flow.factory.begin() as db:
        await receipt.audit(db, action)
        assert (
            await db.scalar(
                text("SELECT status FROM public.audit_outbox WHERE tenant_id=:tenant"),
                {"tenant": tenant},
            )
            == "processed"
        )
        entry = (
            await db.execute(
                text("""SELECT patient_uuid, actor_id, action, resource, details, sequence_number
                    FROM public.audit_ledger WHERE chain_scope=:scope"""),
                {"scope": scope},
            )
        ).one()
        assert entry.patient_uuid is None and entry.resource == target
        assert entry.actor_id == actor and entry.action == event
        assert entry.sequence_number == 1
        assert entry.details["metadata"] == {
            **metadata,
            "tenant_id": tenant,
            "hospital_id": tenant,
            "audit_domain": "pipeline",
        }
        # Exercise the actual projection, including an exact target match.
        assert (
            await audit_ledger.read_patient_access_history_events(db, target, limit=1)
            == []
        )
        # append_audit_log is mocked by the shared fixture. Use the real
        # partition writer for a positive control in the same ledger.
        assert await append(
            stored_partition=scope,
            actor_uid="synthetic-provider",
            event_type="PATIENT_RECORD_READ_SUCCESS",
            status="SUCCESS",
            target_id=str(flow.patient),
        )
        history = await audit_ledger.read_patient_access_history_events(
            db, str(flow.patient), limit=2
        )
        assert [item["event_type"] for item in history] == [
            "PATIENT_RECORD_READ_SUCCESS"
        ]


async def test_operational_audit_rejects_untrusted_fields(flow):
    from app.services.provider_object_receipts import ARCHIVE, STAGE, ObjectReceipt

    resource = uuid.uuid4()
    invalid = "synthetic/unsafe-field"
    async with flow.factory.begin() as db:
        for receipt, action in (
            (ObjectReceipt(ARCHIVE, flow.tenant, resource), invalid),
            (ObjectReceipt(invalid, flow.tenant, resource), "archive_cleanup"),
            (ObjectReceipt(STAGE, flow.tenant, resource), "archive_cleanup"),
            (ObjectReceipt(ARCHIVE, invalid, resource), "retained"),
            (ObjectReceipt(ARCHIVE, flow.tenant, invalid), "retained"),
        ):
            with pytest.raises(ValueError, match="^Invalid provider recovery action$"):
                await receipt.audit(db, action)
        assert not await db.scalar(
            text("""SELECT count(*) FROM public.audit_outbox
                WHERE tenant_id IN (:tenant, :invalid)"""),
            {"tenant": str(flow.tenant), "invalid": invalid},
        )


async def test_dead_letter_cleanup_request_blocks_retry(flow):
    from app.services.provider_object_receipts import ARCHIVE, ObjectReceipt

    receipt = ObjectReceipt(ARCHIVE, flow.tenant, uuid.uuid4())
    async with flow.factory() as caller:
        await receipt.request_cleanup(caller, "archive_cleanup")
        await caller.rollback()

    async with flow.factory.begin() as observer:
        record = (
            await observer.execute(
                text("""SELECT id, patient_id, payload, idempotency_key
                        FROM public.audit_outbox WHERE tenant_id=:tenant"""),
                {"tenant": str(flow.tenant)},
            )
        ).one()
        target = record.payload["target_id"]
        assert target.startswith("provider-object:")
        assert record.patient_id is None
        assert str(flow.patient) not in str(record.payload)
        assert record.payload["metadata"] == {
            "operation": ARCHIVE,
            "action": "archive_cleanup",
        }
        assert record.idempotency_key == f"{target}:archive_cleanup:requested"
        await observer.execute(
            text("UPDATE public.audit_outbox SET status='dead_letter' WHERE id=:id"),
            {"id": record.id},
        )

    async with flow.factory() as retry:
        with pytest.raises(ValueError, match="recovery audit unavailable"):
            await receipt.request_cleanup(retry, "archive_cleanup")
