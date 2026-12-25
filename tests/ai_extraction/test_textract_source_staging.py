from __future__ import annotations

from unittest.mock import AsyncMock
import io
import uuid

import pytest
from tests.helpers.provider_source import scanner_patch
from botocore.exceptions import ClientError
from pypdf import PdfWriter

from app.services.textract_source_staging import (
    PreparedTextractSource,
    TextractSourceStager,
    TextractSourceStagingError,
    TextractStagingConfig,
    deterministic_staging_key,
    inspect_pdf_page_count,
)


def _pdf(pages: int, *, encrypted: bool = False) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    if encrypted:
        writer.encrypt("test-password")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


class _MemoryStorage:
    def __init__(self, source: bytes):
        self.source = source
        self.calls: list[str] = []

    async def get_document_bytes(
        self, storage_ref: str, *, tenant_id: str, patient_id: str
    ) -> bytes:
        self.calls.append(storage_ref)
        return self.source


class _MemoryS3:
    def __init__(self):
        self.objects: dict[tuple[str, str], dict] = {}
        self.put_calls = 0
        self.delete_calls = 0

    def head_object(self, *, Bucket: str, Key: str, ChecksumMode=None, VersionId=None):
        if VersionId is None:
            assert ChecksumMode == "ENABLED"
        else:
            assert VersionId == "synthetic-version"
        try:
            return self.objects[(Bucket, Key)]
        except KeyError as exc:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject") from exc

    def put_object(self, **kwargs):
        self.put_calls += 1
        key = (kwargs["Bucket"], kwargs["Key"])
        if key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[key] = {
            "VersionId": "synthetic-version",
            "ObjectLockLegalHoldStatus": "OFF",
            "ETag": "synthetic-etag",
            "Metadata": kwargs["Metadata"],
            "ChecksumSHA256": kwargs["ChecksumSHA256"],
            "Body": kwargs["Body"],
            "ContentType": kwargs["ContentType"],
            "ServerSideEncryption": kwargs["ServerSideEncryption"],
            "SSEKMSKeyId": kwargs["SSEKMSKeyId"],
        }

        return {"VersionId": "synthetic-version", "ETag": "synthetic-etag"}

    def get_object_retention(self, *, Bucket: str, Key: str, VersionId: str):
        assert self.objects[Bucket, Key]["VersionId"] == VersionId
        return {"Retention": {}}

    def delete_object(self, *, Bucket: str, Key: str, VersionId: str):
        assert VersionId == "synthetic-version"
        self.delete_calls += 1
        self.objects.pop((Bucket, Key), None)
        return {"VersionId": VersionId}


def _prepared(
    source: bytes, *, tenant: uuid.UUID, attempt: uuid.UUID, document: uuid.UUID
) -> PreparedTextractSource:
    import hashlib

    return PreparedTextractSource(
        tenant_id=tenant,
        patient_id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        source_document_id=document,
        provider_attempt_id=attempt,
        content_hash=hashlib.sha256(source).hexdigest(),
        page_count=inspect_pdf_page_count(source),
        content_type="application/pdf",
        bytes_=source,
        bucket="pilot-bucket",
        key=deterministic_staging_key(tenant_id=tenant, provider_attempt_id=attempt),
    )


def _stager(source: bytes, s3: _MemoryS3) -> TextractSourceStager:
    return TextractSourceStager(
        config=TextractStagingConfig("pilot-bucket", "ap-south-1", "alias/pilot"),
        storage=_MemoryStorage(source),
        s3_client=s3,
    )


def test_independent_pdf_page_count_and_fail_closed_inputs():
    assert inspect_pdf_page_count(_pdf(3)) == 3
    with pytest.raises(TextractSourceStagingError) as malformed:
        inspect_pdf_page_count(b"not a pdf")
    assert malformed.value.code == "ASYNC_PROVIDER_SOURCE_PDF_INVALID"
    with pytest.raises(TextractSourceStagingError) as encrypted:
        inspect_pdf_page_count(_pdf(3, encrypted=True))
    assert encrypted.value.code == "ASYNC_PROVIDER_SOURCE_ENCRYPTED"
    with pytest.raises(TextractSourceStagingError) as single:
        inspect_pdf_page_count(_pdf(1))
    assert single.value.code == "ASYNC_PROVIDER_SOURCE_NOT_MULTIPAGE"


@pytest.mark.asyncio
@scanner_patch()
async def test_staging_is_sse_kms_idempotent_and_cleanup_is_repeatable():
    source = _pdf(3)
    s3 = _MemoryS3()
    stager = _stager(source, s3)
    tenant = uuid.uuid4()
    attempt = uuid.uuid4()
    prepared = _prepared(source, tenant=tenant, attempt=attempt, document=uuid.uuid4())
    write_id = uuid.uuid4().hex
    first = await stager.stage(prepared, before_write=AsyncMock(), write_id=write_id)
    second = await stager.stage(
        prepared, before_write=AsyncMock(), write_id=write_id, allow_create=False
    )
    assert first.reused is False
    assert second.reused is True
    assert s3.put_calls == 1
    stored = s3.objects[(prepared.bucket, prepared.key)]
    assert stored["Body"] == source
    assert stored["ServerSideEncryption"] == "aws:kms"
    assert stored["SSEKMSKeyId"] == "alias/pilot"
    assert "filename" not in prepared.key.lower()
    from app.services import textract_source_staging as module
    from unittest.mock import patch
    from types import SimpleNamespace

    receipt = SimpleNamespace(
        response_status=202,
        retention_expires_at=None,
        actor_id="SYSTEM_PIPELINE",
        request_hash=prepared.content_hash,
        response_payload={
            "state": "stored",
            "write_id": write_id,
            "version": first.version_id,
            "etag": first.etag,
            "patient": str(prepared.patient_id),
            "document": str(prepared.source_document_id),
            "location": module.namespace(f"{first.bucket}/{first.key}"),
        },
    )
    db = AsyncMock()
    db.scalar.return_value = SimpleNamespace(
        status="COMPLETE",
        patient_id=prepared.patient_id,
        source_document_id=prepared.source_document_id,
    )
    with (
        patch.object(module, "check_erasure_registry", AsyncMock()),
        patch.object(module.ObjectReceipt, "read", AsyncMock(return_value=receipt)),
        patch.object(module.ObjectReceipt, "mark", AsyncMock()),
        patch.object(module.ObjectReceipt, "audit", AsyncMock()),
        patch.object(module.ObjectReceipt, "request_cleanup", AsyncMock()) as request,
    ):
        from unittest.mock import Mock

        with patch.object(receipt, "response_status", 200):
            with pytest.raises(TextractSourceStagingError, match="CLEANUP_HELD"):
                await stager.delete(
                    db=db, tenant_id=tenant, provider_attempt_id=attempt
                )
            module.ObjectReceipt.audit.assert_not_awaited()
            module.ObjectReceipt.mark.assert_not_awaited()
            assert s3.delete_calls == 0

        missing = ClientError({"Error": {"Code": "404"}}, "HeadObject")
        with patch.object(
            s3, "head_object", Mock(side_effect=[missing, stored])
        ) as head:
            with pytest.raises(TextractSourceStagingError, match="CLEANUP_HELD"):
                await stager.delete(
                    db=db, tenant_id=tenant, provider_attempt_id=attempt
                )
            head.assert_called_with(
                Bucket=first.bucket, Key=first.key, VersionId=first.version_id
            )
            module.ObjectReceipt.mark.assert_not_awaited()
            module.ObjectReceipt.audit.assert_not_awaited()
            assert s3.delete_calls == 0
        # Neither partial metadata nor a hold imposed after the durable
        # cleanup request permits a remote DELETE or a completion receipt.
        for hold in ("ON", None):
            with patch.dict(stored, ObjectLockLegalHoldStatus=hold):
                with pytest.raises(TextractSourceStagingError, match="CLEANUP_HELD"):
                    await stager.delete(db=db, tenant_id=tenant, provider_attempt_id=attempt)
        request.assert_not_awaited()
        with patch.object(
            s3, "head_object", Mock(side_effect=[stored, {**stored, "ObjectLockLegalHoldStatus": "ON"}])
        ):
            with pytest.raises(TextractSourceStagingError, match="CLEANUP_HELD"):
                await stager.delete(db=db, tenant_id=tenant, provider_attempt_id=attempt)
        assert s3.delete_calls == 0
        request.assert_awaited_once_with(db, "stage_cleanup")
        request.reset_mock()
        module.ObjectReceipt.mark.assert_not_awaited()
        assert await stager.delete(db=db, tenant_id=tenant, provider_attempt_id=attempt)
        assert not await stager.delete(
            db=db, tenant_id=tenant, provider_attempt_id=attempt
        )
    request.assert_awaited_once_with(db, "stage_cleanup")
    assert s3.delete_calls == 1


@pytest.mark.asyncio
@scanner_patch()
async def test_conflicting_existing_staging_source_fails_closed():
    source = _pdf(3)
    s3 = _MemoryS3()
    stager = _stager(source, s3)
    prepared = _prepared(
        source, tenant=uuid.uuid4(), attempt=uuid.uuid4(), document=uuid.uuid4()
    )
    s3.objects[(prepared.bucket, prepared.key)] = {
        "Metadata": {"source-sha256": "0" * 64}
    }
    with pytest.raises(TextractSourceStagingError) as error:
        await stager.stage(prepared, before_write=AsyncMock())
    assert error.value.code == "ASYNC_PROVIDER_SOURCE_STAGING_CONFLICT"


@pytest.mark.parametrize(
    "failure", ["malicious", "unavailable", "mismatch", "changed", "revoked"]
)
async def test_stage_rejects_unsafe_or_revoked_source_before_put(failure):
    from dataclasses import replace
    from app.core.document_processing_gate import DelegatedClinicalTrustError
    from app.services.patient_external_record_source_safety import (
        MalwareScanOutcome,
        PatientSourceSafetyError,
    )
    from tests.helpers.provider_source import SyntheticScanner

    source = _pdf(2)
    s3 = _MemoryS3()
    prepared = _prepared(
        source, tenant=uuid.uuid4(), attempt=uuid.uuid4(), document=uuid.uuid4()
    )
    scanner = SyntheticScanner(mismatch=failure == "mismatch")
    guard = AsyncMock()
    if failure == "changed":
        prepared = replace(prepared, bytes_=_pdf(3))
    if failure == "revoked":
        guard.side_effect = DelegatedClinicalTrustError(
            "DELEGATED_ERASURE_ACCESS_BLOCKED"
        )
    if failure in {"malicious", "unavailable"}:
        scanner.outcome = MalwareScanOutcome[failure.upper()]
    with (
        scanner_patch(scanner),
        pytest.raises(
            DelegatedClinicalTrustError
            if failure == "revoked"
            else PatientSourceSafetyError
        ),
    ):
        await _stager(source, s3).stage(prepared, before_write=guard)
    assert scanner.calls == ([] if failure == "changed" else [source])
    assert guard.await_count == (1 if failure == "revoked" else 0)
    assert s3.put_calls == 0


@scanner_patch()
async def test_staging_reuse_does_not_trust_copied_metadata():
    source = _pdf(2)
    s3 = _MemoryS3()
    stager = _stager(source, s3)
    prepared = _prepared(
        source, tenant=uuid.uuid4(), attempt=uuid.uuid4(), document=uuid.uuid4()
    )
    await stager.stage(prepared, before_write=AsyncMock())
    s3.objects[prepared.location]["ChecksumSHA256"] = "wrong-checksum"
    with pytest.raises(TextractSourceStagingError, match="STAGING_CONFLICT"):
        await stager.stage(prepared, before_write=AsyncMock())
    assert s3.put_calls == 1
