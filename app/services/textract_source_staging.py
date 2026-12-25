"""Ephemeral, tenant-bound source staging for asynchronous Textract.

The durable document archive remains client-side encrypted.  This module is
the deliberately small boundary that decrypts an authorized document in
memory, validates it, and creates a short-lived SSE-KMS S3 object that
Textract can read.  It never writes plaintext to local disk or logs source
values.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
import hashlib
import hmac
import io
import re
import uuid
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import ClientError
from sqlalchemy import String, cast, func, select
from datetime import timedelta
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pipeline import (
    DocumentStorage as DocumentStorageRecord,
    ExtractionJob,
    ExtractionProviderJobRecord,
)
from app.security.erasure_registry import check_erasure_registry
from app.services.patient_external_record_source_safety import (
    qualify_patient_source_for_extraction,
)
from app.services.document_storage import DocumentStorage, DocumentStorageError
from app.services.provider_retention import (
    receipt_released,
    s3_acknowledged,
    s3_released,
    valid_version,
)
from app.services.provider_object_receipts import (
    STAGE,
    ObjectReceipt,
    namespace,
    receipts,
)

_MAX_BYTES = 500 * 1024 * 1024
_MAX_PAGES = 3000
_CLEANUP_STATES = ("COMPLETE", "FAILED_RETRYABLE", "FAILED_TERMINAL", "SUPERSEDED")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class TextractSourceStagingError(RuntimeError):
    """Stable, value-free source staging failure."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class TextractStagingConfig:
    bucket: str
    region: str
    kms_key_id: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.bucket, str)
            or not self.bucket.strip()
            or "/" in self.bucket
            or "://" in self.bucket
            or not isinstance(self.region, str)
            or not self.region.strip()
            or not isinstance(self.kms_key_id, str)
            or not self.kms_key_id.strip()
        ):
            raise TextractSourceStagingError("ASYNC_PROVIDER_STAGING_CONFIG_INVALID")


@dataclass(frozen=True, slots=True)
class PreparedTextractSource:
    """Validated source material held only by the caller for one operation."""

    tenant_id: uuid.UUID
    patient_id: uuid.UUID
    job_id: uuid.UUID
    source_document_id: uuid.UUID
    provider_attempt_id: uuid.UUID
    content_hash: str
    page_count: int
    content_type: str
    bytes_: bytes
    bucket: str
    key: str

    @property
    def location(self) -> tuple[str, str]:
        return self.bucket, self.key


@dataclass(frozen=True, slots=True)
class TextractStagingMetadata:
    bucket: str
    key: str
    content_type: str
    content_hash: str
    page_count: int
    reused: bool = False
    version_id: str | None = None
    etag: str | None = None


def _uuid(value: object, code: str) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise TextractSourceStagingError(code) from exc


def inspect_pdf_page_count(source: bytes, *, require_multipage: bool = True) -> int:
    """Independently count PDF pages using pypdf, never provider output."""

    if not isinstance(source, bytes) or not source or len(source) > _MAX_BYTES:
        raise TextractSourceStagingError("ASYNC_PROVIDER_SOURCE_INVALID")
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(source), strict=True)
        if reader.is_encrypted:
            raise TextractSourceStagingError("ASYNC_PROVIDER_SOURCE_ENCRYPTED")
        page_count = len(reader.pages)
    except TextractSourceStagingError:
        raise
    except Exception as exc:  # noqa: BLE001 - parser details are not public
        raise TextractSourceStagingError("ASYNC_PROVIDER_SOURCE_PDF_INVALID") from exc
    if not isinstance(page_count, int) or not 1 <= page_count <= _MAX_PAGES:
        raise TextractSourceStagingError("ASYNC_PROVIDER_SOURCE_PAGE_COUNT_INVALID")
    if require_multipage and page_count <= 1:
        raise TextractSourceStagingError("ASYNC_PROVIDER_SOURCE_NOT_MULTIPAGE")
    return page_count


def deterministic_staging_key(
    *, tenant_id: uuid.UUID | str, provider_attempt_id: uuid.UUID | str
) -> str:
    """Derive a non-PHI key solely from authoritative server UUIDs."""

    tenant = _uuid(tenant_id, "ASYNC_PROVIDER_TENANT_BINDING_MISMATCH")
    attempt = _uuid(provider_attempt_id, "ASYNC_PROVIDER_ATTEMPT_NOT_FOUND")
    return f"textract-staging/{tenant}/{attempt}/source.pdf"


def _not_found(exc: BaseException) -> bool:
    if not isinstance(exc, ClientError):
        return False
    code = str(exc.response.get("Error", {}).get("Code", ""))
    return code in {"404", "NoSuchKey", "NotFound"}


def _metadata_value(metadata: object, key: str) -> str | None:
    if not isinstance(metadata, dict):
        return None
    lowered = {str(k).lower(): v for k, v in metadata.items()}
    value = lowered.get(key.lower())
    return value if isinstance(value, str) else None


class TextractSourceStager:
    """Resolve, validate, stage, and clean up one provider attempt's source."""

    def __init__(
        self,
        *,
        config: TextractStagingConfig,
        storage: DocumentStorage,
        s3_client: Any,
        io_timeout_seconds: float = 30.0,
    ) -> None:
        if io_timeout_seconds <= 0:
            raise ValueError("io_timeout_seconds must be positive")
        self.config = config
        self.storage = storage
        self.s3 = s3_client
        self.io_timeout_seconds = io_timeout_seconds

    async def _io(self, method: str, **kwargs: Any) -> Any:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(getattr(self.s3, method), **kwargs),
                timeout=self.io_timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise TextractSourceStagingError(
                "ASYNC_PROVIDER_STAGING_UNAVAILABLE"
            ) from exc
        except ClientError as exc:
            raise exc
        except Exception as exc:  # noqa: BLE001 - never expose client details
            raise TextractSourceStagingError(
                "ASYNC_PROVIDER_STAGING_UNAVAILABLE"
            ) from exc

    async def prepare_for_attempt(
        self,
        db: AsyncSession,
        *,
        provider_attempt_id: uuid.UUID | str,
        before_source_retrieval: Callable[[], Awaitable[None]],
        require_multipage: bool = True,
    ) -> PreparedTextractSource:
        attempt_uuid = _uuid(provider_attempt_id, "ASYNC_PROVIDER_ATTEMPT_NOT_FOUND")
        attempt = (
            await db.execute(
                select(ExtractionProviderJobRecord).where(
                    ExtractionProviderJobRecord.id == attempt_uuid
                )
            )
        ).scalar_one_or_none()
        if attempt is None:
            raise TextractSourceStagingError("ASYNC_PROVIDER_ATTEMPT_NOT_FOUND")
        return await self.prepare_for_graph(
            db,
            provider_attempt_id=attempt.id,
            job_id=attempt.job_id,
            tenant_id=attempt.tenant_id,
            patient_id=attempt.patient_id,
            source_document_id=attempt.source_document_id,
            before_source_retrieval=before_source_retrieval,
            require_multipage=require_multipage,
        )

    async def prepare_for_graph(
        self,
        db: AsyncSession,
        *,
        provider_attempt_id: uuid.UUID | str,
        job_id: uuid.UUID | str,
        tenant_id: uuid.UUID | str,
        patient_id: uuid.UUID | str,
        source_document_id: uuid.UUID | str,
        before_source_retrieval: Callable[[], Awaitable[None]],
        require_multipage: bool = True,
    ) -> PreparedTextractSource:
        attempt_uuid = _uuid(provider_attempt_id, "ASYNC_PROVIDER_ATTEMPT_NOT_FOUND")
        job_uuid = _uuid(job_id, "ASYNC_PROVIDER_JOB_NOT_FOUND")
        tenant_uuid = _uuid(tenant_id, "ASYNC_PROVIDER_TENANT_BINDING_MISMATCH")
        patient_uuid = _uuid(patient_id, "ASYNC_PROVIDER_PATIENT_BINDING_MISMATCH")
        document_uuid = _uuid(
            source_document_id, "ASYNC_PROVIDER_DOCUMENT_BINDING_MISMATCH"
        )
        job = (
            await db.execute(
                select(ExtractionJob).where(
                    ExtractionJob.id == job_uuid,
                    ExtractionJob.tenant_id == tenant_uuid,
                    ExtractionJob.patient_id == patient_uuid,
                    ExtractionJob.document_id == document_uuid,
                )
            )
        ).scalar_one_or_none()
        document = (
            await db.execute(
                select(DocumentStorageRecord).where(
                    DocumentStorageRecord.id == document_uuid,
                    DocumentStorageRecord.tenant_id == tenant_uuid,
                    DocumentStorageRecord.patient_id == patient_uuid,
                )
            )
        ).scalar_one_or_none()
        if (
            job is None
            or document is None
            or not document.storage_ref.startswith("s3://")
        ):
            raise TextractSourceStagingError("ASYNC_PROVIDER_GRAPH_BINDING_MISMATCH")
        await before_source_retrieval()
        try:
            source = await self.storage.get_document_bytes(
                document.storage_ref,
                tenant_id=str(tenant_uuid),
                patient_id=str(patient_uuid),
            )
        except DocumentStorageError as exc:
            raise TextractSourceStagingError(
                "ASYNC_PROVIDER_SOURCE_UNAVAILABLE"
            ) from exc
        digest = hashlib.sha256(source).hexdigest()
        if not document.content_hash or (
            not _SHA256_RE.fullmatch(document.content_hash)
            or not hmac.compare_digest(digest, document.content_hash)
        ):
            raise TextractSourceStagingError("ASYNC_PROVIDER_SOURCE_HASH_MISMATCH")
        if document.content_type.lower().split(";", 1)[0].strip() != "application/pdf":
            raise TextractSourceStagingError("ASYNC_PROVIDER_SOURCE_TYPE_UNSUPPORTED")
        page_count = inspect_pdf_page_count(source, require_multipage=require_multipage)
        return PreparedTextractSource(
            tenant_id=tenant_uuid,
            patient_id=patient_uuid,
            job_id=job_uuid,
            source_document_id=document_uuid,
            provider_attempt_id=attempt_uuid,
            content_hash=digest,
            page_count=page_count,
            content_type="application/pdf",
            bytes_=source,
            bucket=self.config.bucket,
            key=deterministic_staging_key(
                tenant_id=tenant_uuid, provider_attempt_id=attempt_uuid
            ),
        )

    async def _require_unique_version(self, key: str, version: str | None) -> None:
        """Without a PUT response, never infer ownership from the latest key alone."""
        if not version or version == "null":
            raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")
        history = await self._io(
            "list_object_versions", Bucket=self.config.bucket, Prefix=key, MaxKeys=2
        )
        if (
            history.get("IsTruncated") is not False
            or history.get("DeleteMarkers")
            or [(v["Key"], v["VersionId"]) for v in history.get("Versions", [])]
            != [(key, version)]
        ):
            raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")

    async def stage(
        self,
        prepared: PreparedTextractSource,
        *,
        before_write: Callable[[], Awaitable[None]],
        allow_create: bool = True,
        write_id: str | None = None,
    ) -> TextractStagingMetadata:
        if (
            prepared.bucket != self.config.bucket
            or prepared.key
            != deterministic_staging_key(
                tenant_id=prepared.tenant_id,
                provider_attempt_id=prepared.provider_attempt_id,
            )
            or prepared.content_type != "application/pdf"
        ):
            raise TextractSourceStagingError("ASYNC_PROVIDER_GRAPH_BINDING_MISMATCH")
        decision = await qualify_patient_source_for_extraction(
            prepared.bytes_,
            mime_type=prepared.content_type,
            expected_hash=prepared.content_hash,
        )
        if decision.page_count != prepared.page_count:
            raise TextractSourceStagingError("ASYNC_PROVIDER_SOURCE_PAGE_COUNT_INVALID")
        checksum = base64.b64encode(bytes.fromhex(decision.content_hash)).decode(
            "ascii"
        )
        expected = {
            "source-sha256": prepared.content_hash,
            "source-document-id": str(prepared.source_document_id),
            "source-tenant-id": str(prepared.tenant_id),
            "page-count": str(prepared.page_count),
        }
        if write_id:
            expected["write-id"] = write_id
        location = {"Bucket": prepared.bucket, "Key": prepared.key}

        async def existing() -> TextractStagingMetadata:
            head = await self._io("head_object", **location, ChecksumMode="ENABLED")
            # User metadata alone cannot establish the bytes currently in S3.
            if (
                head.get("ChecksumSHA256") != checksum
                or head.get("ServerSideEncryption") != "aws:kms"
                or any(
                    _metadata_value(head.get("Metadata"), k) != v
                    for k, v in expected.items()
                )
            ):
                raise TextractSourceStagingError(
                    "ASYNC_PROVIDER_SOURCE_STAGING_CONFLICT"
                )
            if write_id and allow_create:
                await self._require_unique_version(prepared.key, head.get("VersionId"))
            return TextractStagingMetadata(
                prepared.bucket,
                prepared.key,
                prepared.content_type,
                prepared.content_hash,
                prepared.page_count,
                reused=True,
                version_id=head.get("VersionId"),
                etag=head.get("ETag"),
            )

        try:
            return await existing()
        except ClientError as exc:
            if not _not_found(exc):
                raise TextractSourceStagingError(
                    "ASYNC_PROVIDER_STAGING_UNAVAILABLE"
                ) from exc
        if not allow_create:
            # A prior receipt pins the start to the original generation.
            raise TextractSourceStagingError("ASYNC_PROVIDER_SOURCE_STAGING_CONFLICT")
        await before_write()
        try:
            response = await self._io(
                "put_object",
                **location,
                Body=prepared.bytes_,
                ContentType=prepared.content_type,
                ServerSideEncryption="aws:kms",
                SSEKMSKeyId=self.config.kms_key_id,
                Metadata=expected,
                IfNoneMatch="*",
                ChecksumSHA256=checksum,
            )
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code", "")) not in {
                "PreconditionFailed",
                "412",
            }:
                raise TextractSourceStagingError(
                    "ASYNC_PROVIDER_STAGING_UNAVAILABLE"
                ) from exc
            try:
                return await existing()
            except ClientError as head_exc:
                raise TextractSourceStagingError(
                    "ASYNC_PROVIDER_STAGING_UNAVAILABLE"
                ) from head_exc
        return TextractStagingMetadata(
            prepared.bucket,
            prepared.key,
            prepared.content_type,
            prepared.content_hash,
            prepared.page_count,
            version_id=response.get("VersionId"),
            etag=response.get("ETag"),
        )

    async def delete(
        self,
        *,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        provider_attempt_id: uuid.UUID,
        dry_run: bool = False,
    ) -> bool:
        """Delete only the durable PUT generation, never a replacement or a delete marker."""
        # Lock the actual provider graph before its PUT receipt. The only
        # nonterminal deletion is the fenced finalisation of a complete result.
        attempt = ExtractionProviderJobRecord
        owner = await db.scalar(
            select(attempt)
            .where(
                attempt.id == provider_attempt_id,
                attempt.tenant_id == tenant_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if owner is None or not (
            owner.status in _CLEANUP_STATES
            or (
                owner.status == "VALIDATING_COMPLETE_RESULT"
                and owner.response_complete
                and owner.expected_page_count == owner.observed_page_count
                and await db.scalar(
                    select(attempt.id).where(
                        attempt.id == provider_attempt_id,
                        attempt.next_reconcile_at > func.clock_timestamp(),
                    )
                )
                is not None
            )
        ):
            raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")
        receipt = ObjectReceipt(STAGE, tenant_id, provider_attempt_id)
        record = await receipt.read(db)
        if record is None:
            raise TextractSourceStagingError("ASYNC_PROVIDER_RECEIPT_MISSING")
        facts = record.response_payload
        if (
            not await receipt_released(db, record)
            or facts.get("patient") != str(owner.patient_id)
            or facts.get("document") != str(owner.source_document_id)
            or record.actor_id != "SYSTEM_PIPELINE"
        ):
            raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")
        if facts["state"] == "cleaned":
            return False
        if record.response_status != 202:
            raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")
        if facts["state"] == "stored" and not valid_version(facts.get("version")):
            raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")
        key = deterministic_staging_key(
            tenant_id=tenant_id, provider_attempt_id=provider_attempt_id
        )
        reserved = facts["state"] == "reserved"
        if facts["state"] not in ("stored", "reserved") or facts[
            "location"
        ] != namespace(f"{self.config.bucket}/{key}"):
            raise TextractSourceStagingError("ASYNC_PROVIDER_RECEIPT_MISMATCH")
        await check_erasure_registry(str(owner.patient_id), db)
        location = {"Bucket": self.config.bucket, "Key": key}
        try:
            try:
                head = await self._io("head_object", **location, ChecksumMode="ENABLED")
            except ClientError as exc:
                if not _not_found(exc):
                    raise
                if reserved:
                    # An interrupted PUT may still be in flight.
                    raise TextractSourceStagingError(
                        "ASYNC_PROVIDER_CLEANUP_HELD"
                    ) from exc
                if facts["version"]:
                    # A delete marker can mask the exact version we own.
                    try:
                        await self._io(
                            "head_object", **location, VersionId=facts["version"]
                        )
                    except ClientError as pinned:
                        if (
                            not _not_found(pinned)
                            and pinned.response.get("Error", {}).get("Code")
                            != "NoSuchVersion"
                        ):
                            raise
                    else:
                        raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")
                head = None
            if head is not None:
                metadata = head.get("Metadata", {})
                if (
                    not facts.get("write_id")
                    or _metadata_value(metadata, "write-id") != facts["write_id"]
                    or head.get("ServerSideEncryption") != "aws:kms"
                    or head.get("ChecksumSHA256")
                    != base64.b64encode(bytes.fromhex(record.request_hash)).decode()
                    or _metadata_value(metadata, "source-tenant-id") != str(tenant_id)
                    or _metadata_value(metadata, "source-document-id")
                    != facts["document"]
                    or _metadata_value(metadata, "source-sha256") != record.request_hash
                    or not valid_version(head.get("VersionId"))
                    or not isinstance(head.get("ETag"), str)
                    or not head["ETag"].strip()
                ):
                    raise TextractSourceStagingError("ASYNC_PROVIDER_RECEIPT_MISMATCH")
                location["VersionId"] = head["VersionId"]
                if not s3_released(
                    head, await self._io("get_object_retention", **location)
                ):
                    raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")
                if reserved:
                    await self._require_unique_version(key, head.get("VersionId"))
                    if dry_run:
                        return True
                    # Pin a recovered generation before attempting deletion in
                    # a later sweep. The DELETE acknowledgement can be lost too.
                    await receipt.mark(
                        db, "stored", version=head["VersionId"], etag=head.get("ETag")
                    )
                    return False
                if (head.get("VersionId"), head.get("ETag")) != (
                    facts["version"],
                    facts["etag"],
                ):
                    raise TextractSourceStagingError("ASYNC_PROVIDER_RECEIPT_MISMATCH")
            if dry_run:
                return head is not None
            await receipt.audit(db, "stage_cleanup")
            if head is not None:
                await receipt.request_cleanup(db, "stage_cleanup")
                pinned = await self._io(
                    "head_object", **location, ChecksumMode="ENABLED"
                )
                if any(
                    pinned.get(field) != head.get(field)
                    for field in (
                        "Metadata",
                        "VersionId",
                        "ETag",
                        "ChecksumSHA256",
                        "ServerSideEncryption",
                        "SSEKMSKeyId",
                    )
                ) or not s3_released(
                    pinned, await self._io("get_object_retention", **location)
                ):
                    raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")
            await check_erasure_registry(str(owner.patient_id), db)
            if (
                owner.status == "VALIDATING_COMPLETE_RESULT"
                and await db.scalar(
                    select(attempt.id).where(
                        attempt.id == provider_attempt_id,
                        attempt.next_reconcile_at > func.clock_timestamp(),
                    )
                )
                is None
            ):
                raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")
            if head is not None:
                response = await self._io("delete_object", **location)
                if not s3_acknowledged(response, location["VersionId"]):
                    raise TextractSourceStagingError("ASYNC_PROVIDER_CLEANUP_HELD")
            await receipt.mark(db, "cleaned")
            return head is not None
        except ClientError as exc:
            raise TextractSourceStagingError(
                "ASYNC_PROVIDER_STAGING_CLEANUP_FAILED"
            ) from exc

    async def cleanup_terminal_attempts(
        self, db: AsyncSession, *, batch_size: int = 25, dry_run: bool = False
    ) -> int:
        if not 1 <= batch_size <= 100:
            raise ValueError("batch_size must be between 1 and 100")
        attempt = ExtractionProviderJobRecord
        payload = receipts.c.response_payload
        rows = (
            await db.execute(
                select(attempt.id, attempt.tenant_id)
                .join(
                    receipts,
                    (receipts.c.idempotency_key == cast(attempt.id, String))
                    & (receipts.c.tenant_id == cast(attempt.tenant_id, String)),
                )
                .where(
                    receipts.c.operation == STAGE,
                    payload["state"].astext.in_(("reserved", "stored")),
                    receipts.c.resource_id == cast(attempt.id, String),
                    payload["patient"].astext == cast(attempt.patient_id, String),
                    payload["document"].astext
                    == cast(attempt.source_document_id, String),
                    # A provider awaiting manual review might still be using the source.
                    attempt.status.in_(_CLEANUP_STATES),
                    attempt.updated_at
                    <= func.statement_timestamp() - timedelta(minutes=15),
                )
                .order_by(payload["last_check"].asc().nulls_first(), attempt.id)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
        ).all()
        cleaned = 0
        for attempt_id, tenant in rows:
            try:
                async with db.begin_nested():
                    cleaned += int(
                        await self.delete(
                            db=db,
                            tenant_id=tenant,
                            provider_attempt_id=attempt_id,
                            dry_run=dry_run,
                        )
                    )
            except Exception:
                # A failed audit or malformed receipt cannot starve later batches.
                if not dry_run:
                    await ObjectReceipt(STAGE, tenant, attempt_id).defer(db)
        return cleaned


def _stage_binding(prepared: PreparedTextractSource) -> dict[str, str]:
    return {
        "patient": str(prepared.patient_id),
        "document": str(prepared.source_document_id),
        "location": namespace(f"{prepared.bucket}/{prepared.key}"),
    }


async def reserve_staged_source(
    db: AsyncSession, prepared: PreparedTextractSource
) -> str:
    """Persist a one-use write identifier with SUBMITTING, before any S3 PUT."""
    write_id = uuid.uuid4().hex
    await ObjectReceipt(STAGE, prepared.tenant_id, prepared.provider_attempt_id).create(
        db,
        prepared.content_hash,
        {**_stage_binding(prepared), "state": "reserved", "write_id": write_id},
    )
    return write_id


async def read_staged_source(
    db: AsyncSession, prepared: PreparedTextractSource, *, lock: bool = False
):
    receipt = ObjectReceipt(STAGE, prepared.tenant_id, prepared.provider_attempt_id)
    query = select(receipts).where(*receipt.scope)
    record = (
        await db.execute(query.with_for_update() if lock else query)
    ).one_or_none()
    if record is None:
        raise TextractSourceStagingError("ASYNC_PROVIDER_RECEIPT_MISSING")
    facts = record.response_payload
    if (
        record.actor_id != "SYSTEM_PIPELINE"
        or record.response_status != 202
        or record.retention_expires_at is not None
        or facts.get("hold", False) is not False
        or record.request_hash != prepared.content_hash
        or facts.get("state") not in ("reserved", "stored")
        or not re.fullmatch(r"[a-f0-9]{32}", facts.get("write_id", ""))
        or any(facts.get(k) != v for k, v in _stage_binding(prepared).items())
    ):
        raise TextractSourceStagingError("ASYNC_PROVIDER_RECEIPT_MISMATCH")
    return facts


async def record_staged_source(
    db: AsyncSession, prepared: PreparedTextractSource, staged: TextractStagingMetadata
) -> None:
    if staged.version_id in ("", "null") or (not staged.version_id and not staged.etag):
        raise TextractSourceStagingError("ASYNC_PROVIDER_RECEIPT_MISSING")
    facts = await read_staged_source(db, prepared, lock=True)
    if (staged.bucket, staged.key, staged.content_hash) != (
        prepared.bucket,
        prepared.key,
        prepared.content_hash,
    ):
        raise TextractSourceStagingError("ASYNC_PROVIDER_RECEIPT_MISMATCH")
    if facts["state"] == "stored":
        if (facts["version"], facts["etag"]) != (staged.version_id, staged.etag):
            raise TextractSourceStagingError("ASYNC_PROVIDER_RECEIPT_MISMATCH")
        return
    await ObjectReceipt(STAGE, prepared.tenant_id, prepared.provider_attempt_id).mark(
        db, "stored", version=staged.version_id, etag=staged.etag
    )
