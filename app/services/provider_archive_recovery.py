"""Recovery for unaccepted encrypted provider PUTs, never accepted records.

The uploader holds the content advisory lock from duplicate lookup through
acceptance. Independent receipts survive an abrupt exit. A sweeper must
acquire that same lock, check ownership and check generation before deletion.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import uuid
from datetime import timedelta
from importlib import import_module

from botocore.exceptions import ClientError
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.models.pipeline import DocumentStorage, ExtractionJob
from app.security.erasure_registry import check_erasure_registry
from app.services.azure_document_storage import AzureEncryptedDocumentStorage
from app.services.document_storage import (
    DocumentStorageError,
    LocalEncryptedDocumentStorage,
    S3EncryptedDocumentStorage,
    StoredDocument,
    local_generation,
)
from app.services.provider_object_receipts import (
    ARCHIVE,
    ObjectReceipt,
    defer_receipt,
    namespace,
    receipts,
)

# Operational safety margin for incomplete writes only. Clinical records
# and held objects are never eligible, regardless of age.
GRACE = timedelta(hours=1)


def _location(storage, key):
    if isinstance(storage, LocalEncryptedDocumentStorage):
        return "local+encrypted://" + key, namespace(str(storage.root))
    if isinstance(storage, S3EncryptedDocumentStorage):
        return f"s3://{storage.bucket}/{key}", namespace("s3://" + storage.bucket)
    if isinstance(storage, AzureEncryptedDocumentStorage):
        return storage._prefix + key, namespace(storage._prefix)
    raise DocumentStorageError("Unverified archive adapter")


class ArchiveWrite:
    def __init__(self, db: AsyncSession, upload, document_id: uuid.UUID, storage):
        if not isinstance(db.bind, AsyncEngine):
            raise DocumentStorageError("Independent archive receipt unavailable")
        self.engine = db.bind
        self.receipt = ObjectReceipt(ARCHIVE, upload.tenant, document_id)
        self.patient = upload.patient
        self.content_lock = upload.content_lock
        self.storage = storage
        self.reference = None

    async def reserve(self, key: str, ciphertext_hash: str):
        ref, scope = _location(self.storage, key)
        prefix = f"{self.receipt.tenant}/{self.patient}/"
        if not key.startswith(prefix) or not re.fullmatch(
            r"[0-9a-f]{32}\.bin", key[len(prefix) :]
        ):
            raise DocumentStorageError("Invalid archive identity")
        async with AsyncSession(self.engine) as journal, journal.begin():
            await self.receipt.create(
                journal,
                ciphertext_hash,
                {
                    "state": "reserved",
                    "location": scope,
                    "patient": str(self.patient),
                    "file": key[len(prefix) :],
                    "lock": self.content_lock,
                },
            )
        self.reference = ref

    async def confirm(self, stored: StoredDocument):
        if self.reference is None or self.reference != stored.storage_ref:
            raise DocumentStorageError("Archive acknowledgement mismatch")
        async with AsyncSession(self.engine) as journal, journal.begin():
            await self.receipt.mark(
                journal, "stored", version=stored.version_id, etag=stored.etag
            )

    async def rollback_cleanup(self):
        # Only a known write response allows immediate rollback cleanup.
        # An unknown PUT or unavailable database waits for the grace sweep.
        async with AsyncSession(self.engine) as db, db.begin():
            record = await self.receipt.read(db)
            if record and record.response_payload.get("state") == "stored":
                await _reconcile(db, self.storage, record, dry_run=False)


def _local_generation(storage, key, record, *, remove):
    path = storage._path(key)
    if path != storage.root / key:
        raise DocumentStorageError("Unsafe archive path")
    try:
        with path.open("rb") as handle:
            before = os.fstat(handle.fileno())
            if (
                before.st_nlink != 1
                or (
                    record.response_payload["state"] == "stored"
                    and record.response_payload["version"] != local_generation(before)
                )
                or hashlib.file_digest(handle, "sha256").hexdigest()
                != record.request_hash
            ):
                raise DocumentStorageError("Archive generation changed")
            if remove:
                current = path.lstat()
                if local_generation(before) != local_generation(current):
                    raise DocumentStorageError("Archive generation changed")
                path.unlink()
    except FileNotFoundError:
        return False
    return local_generation(before), None


def _s3_generation(storage, key, record, *, remove):
    facts = record.response_payload
    params = {"Bucket": storage.bucket, "Key": key}
    try:
        head = storage.client.head_object(**params, ChecksumMode="ENABLED")
    except ClientError as exc:
        missing = {"404", "NoSuchKey", "NotFound"}
        if exc.response.get("Error", {}).get("Code") not in missing:
            raise
        # A delete marker can hide a retained version from an ordinary HEAD.
        # Never report it cleaned or remove it through a changed current key.
        if facts.get("version"):
            try:
                storage.client.head_object(**params, VersionId=facts["version"])
            except ClientError as pinned:
                if pinned.response.get("Error", {}).get("Code") not in missing | {
                    "NoSuchVersion"
                }:
                    raise
            else:
                raise DocumentStorageError("Archive generation hidden")
        return False
    version, etag = head.get("VersionId"), head.get("ETag")
    if (
        head.get("ChecksumSHA256")
        != base64.b64encode(bytes.fromhex(record.request_hash)).decode()
        or head.get("ServerSideEncryption") != "aws:kms"
        or head.get("ObjectLockLegalHoldStatus") == "ON"
        or head.get("ObjectLockRetainUntilDate")
        or version == "null"
        or (
            facts["state"] == "stored"
            and (facts["version"], facts["etag"]) != (version, etag)
        )
    ):
        raise DocumentStorageError("Archive generation not eligible")
    if version:
        # A crash before PUT acknowledgement has only the reserved ciphertext
        # digest. Require a unique generation, never infer from a reused key.
        if facts["state"] == "reserved":
            history = storage.client.list_object_versions(
                Bucket=storage.bucket, Prefix=key, MaxKeys=2
            )
            if (
                history.get("IsTruncated") is not False
                or history.get("DeleteMarkers")
                or [(v["Key"], v["VersionId"]) for v in history.get("Versions", [])]
                != [(key, version)]
            ):
                raise DocumentStorageError("Ambiguous archive generation")
        params["VersionId"] = version
    else:
        raise DocumentStorageError("Unverifiable archive generation")
    if remove:
        storage.client.delete_object(**params)
    return version, etag


def _azure_generation(storage, key, record, *, remove):
    facts = record.response_payload

    def reconcile(blob):
        try:
            props = blob.get_blob_properties(logging_enable=False)
        except storage._not_found as exc:
            if exc.error_code == "BlobNotFound" and not facts.get("version"):
                return False
            raise
        # Azure is synthetic-only. A missing write acknowledgement or a
        # retention policy requires review, never a broad blob delete.
        if (
            facts["state"] != "stored"
            or not facts.get("version")
            or not facts.get("etag")
            or props.etag != facts["etag"]
            or props.version_id != facts["version"]
            or props.has_legal_hold
            or getattr(props.immutability_policy, "expiry_time", None)
        ):
            raise DocumentStorageError("Unverified archive generation")
        if remove:
            blob.delete_blob(
                version_id=props.version_id,
                etag=props.etag,
                logging_enable=False,
                match_condition=import_module(
                    "azure.core"
                ).MatchConditions.IfNotModified,
            )
        return props.version_id, props.etag

    return storage._with_blob(key, reconcile)


async def _reconcile(db, storage, record, *, dry_run):
    facts = record.response_payload
    receipt = ObjectReceipt(
        ARCHIVE, uuid.UUID(record.tenant_id), uuid.UUID(record.resource_id)
    )
    patient = uuid.UUID(facts["patient"])
    if (
        # The receipt is keyed by exact strings. A parseable alias would let
        # deletion run before mark() failed to update the locked row.
        record.tenant_id != str(receipt.tenant)
        or record.resource_id != str(receipt.resource)
        or facts["patient"] != str(patient)
        or record.actor_id != "SYSTEM_PIPELINE"
        or record.idempotency_key != record.resource_id
        or record.retention_expires_at is not None
        or facts.get("hold")
        or (
            facts.get("state") == "stored"
            and facts.get("version") in (None, "", "null")
        )
        or facts.get("state") not in ("stored", "reserved")
        or not re.fullmatch(r"[0-9a-f]{32}\.bin", facts["file"])
    ):
        return "held"
    if not await db.scalar(
        text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": facts["lock"]}
    ):
        return "busy"
    key = f"{receipt.tenant}/{patient}/{facts['file']}"
    ref, scope = _location(storage, key)
    if scope != facts["location"]:
        return "held"
    if await db.scalar(
        select(DocumentStorage.id)
        .where(
            or_(
                DocumentStorage.id == receipt.resource,
                DocumentStorage.storage_ref == ref,
            )
        )
        .limit(1)
    ) or await db.scalar(
        select(ExtractionJob.id)
        .where(ExtractionJob.document_id == receipt.resource)
        .limit(1)
    ):
        if not dry_run:
            await receipt.audit(db, "retained")
            await receipt.mark(db, "retained")
        return "retained"
    if record.response_status != 202:
        return "held"
    await check_erasure_registry(str(patient), db)
    adapter = (
        _local_generation
        if isinstance(storage, LocalEncryptedDocumentStorage)
        else _s3_generation
        if isinstance(storage, S3EncryptedDocumentStorage)
        else _azure_generation
    )
    generation = await asyncio.to_thread(adapter, storage, key, record, remove=False)
    if facts["state"] == "reserved":
        if not generation:
            # Absence is inconclusive for a cancelled PUT still in flight.
            return "unconfirmed"
        if not dry_run:
            # Commit the observed version first. A later pass can now recover
            # a lost DELETE response without guessing which version was ours.
            version, etag = generation
            await receipt.mark(db, "stored", version=version, etag=etag)
            return "confirmed"
    if dry_run:
        return "eligible" if generation else "absent"
    await receipt.audit(db, "archive_cleanup")
    if generation:
        await receipt.request_cleanup(db, "archive_cleanup")
    await check_erasure_registry(str(patient), db)
    if generation:
        await asyncio.to_thread(adapter, storage, key, record, remove=True)
    await receipt.mark(db, "cleaned")
    return "cleaned"


async def reconcile_archives(
    db: AsyncSession, storage, *, dry_run: bool = True, batch_size: int = 25
) -> dict[str, int]:
    """Reconcile a bounded batch. Caller owns commit and rollback."""
    if not 1 <= batch_size <= 100:
        raise ValueError("Invalid recovery batch")
    payload = receipts.c.response_payload
    rows = (
        await db.execute(
            select(receipts)
            .where(
                receipts.c.operation == ARCHIVE,
                payload["state"].astext.in_(("reserved", "stored")),
                receipts.c.created_at <= func.statement_timestamp() - GRACE,
            )
            .order_by(
                payload["last_check"].asc().nulls_first(),
                receipts.c.created_at,
                receipts.c.id,
            )
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
    ).all()
    counts = {}
    for row in rows:
        try:
            async with db.begin_nested():
                outcome = await _reconcile(db, storage, row, dry_run=dry_run)
        except Exception:
            outcome = "held"
        if not dry_run and outcome in {"held", "busy", "unconfirmed"}:
            # Malformed identifiers must never block the next page. Rotate
            # only the exact locked row without trusting its payload.
            await defer_receipt(db, receipts.c.id == row.id)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts
