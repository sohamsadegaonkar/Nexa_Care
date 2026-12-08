"""Development-only Azure Blob adapter for synthetic clinical documents.

Never grants access. Callers retain their existing authorization, quarantine,
audit, integrity and erasure checks. Legacy refs are not migrated or reinterpreted.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from importlib import import_module
import os
import re
import uuid
from collections.abc import Callable
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.azure_staging_runtime_scope import allows_azure_provider_environment
from app.core.config import (
    ConfigError, DocumentStorageConfig, get_document_storage_config,
)
from app.services.document_storage import (
    DocumentStorage,
    DocumentStorageError,
    StoredDocument,
    _aad,
    _key_bytes,
    _patient_aad,
    _patient_object_prefix,
)

_MAX_PLAINTEXT = 20 * 1024 * 1024
_MAX_CIPHERTEXT = _MAX_PLAINTEXT + 12 + 16


def _encrypt_blob(key: bytes, data: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, data, aad)


def _decrypt_blob(key: bytes, encrypted: bytes, aad: bytes) -> bytes:
    try:
        return AESGCM(key).decrypt(encrypted[:12], encrypted[12:], aad)
    except Exception:
        raise DocumentStorageError("Stored document authentication failed") from None


class _AzureDocumentBlobTransport:
    """Canonical single-purpose managed-identity I/O for document storage."""

    def __init__(self, account: str, container: str, client_id: str | None) -> None:
        self.account = account
        self.container = container
        self.client_id = client_id
        try:
            self._identity_type = import_module("azure.identity").ManagedIdentityCredential
            self._container_type = import_module("azure.storage.blob").ContainerClient
            self.not_found = import_module("azure.core.exceptions").ResourceNotFoundError
        except (ImportError, AttributeError) as exc:
            raise ConfigError("Install the optional Azure document-storage dependencies") from exc

    def with_blob(self, name: str, operation: Callable[[Any], Any], *, canary: bool = False) -> Any:
        kwargs = {"client_id": self.client_id} if self.client_id else {}
        canary_options = (
            {"connection_timeout": 3, "read_timeout": 5, "retry_total": 0}
            if canary else {}
        )
        # No ambient CLI/shared key/SAS fallback, and no container creation.
        try:
            with self._identity_type(**kwargs, **canary_options) as credential:
                with self._container_type(
                    account_url=f"https://{self.account}.blob.core.windows.net",
                    container_name=self.container,
                    credential=credential,
                    logging_enable=False,
                    **canary_options,
                ) as container:
                    properties = container.get_container_properties(logging_enable=False)
                    if properties.public_access is not None:
                        raise DocumentStorageError("Azure document container is not private")
                    with container.get_blob_client(name) as blob:
                        return operation(blob)
        except DocumentStorageError:
            raise
        except Exception:
            # Provider SDK exceptions may include request paths and credentials.
            raise DocumentStorageError("Azure document storage operation failed") from None


def check_document_blob_canary_target(account: str, container: str, client_id: str) -> str:
    """Validate an exact dedicated canary target and return its canonical identity."""
    if not re.fullmatch(r"nexademo[a-z0-9]{1,16}", account) or container != "nexa-demo-documents":
        raise DocumentStorageError("Dedicated Nexa synthetic document Blob target required")
    try:
        identity = uuid.UUID(client_id)
        if identity.int == 0 or str(identity) != client_id.lower():
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise DocumentStorageError("Explicit Azure document Blob managed identity required") from None
    return str(identity)


async def check_azure_document_blob_canary(
    *, account: str, container: str, client_id: str, encryption_key: str,
) -> None:
    """Exercise the real document SDK and encryption without clinical data or refs.

    This low-level operation is only for an explicitly authorized, isolated
    synthetic canary. It does not construct or activate the patient adapter.
    Verify current absence after conditional cleanup, not irreversible deletion.
    """
    identity = check_document_blob_canary_target(account, container, client_id)
    key = _key_bytes(encryption_key)
    transport = _AzureDocumentBlobTransport(account, container, identity)
    name = f"_nexa-staging-canary/{uuid.uuid4().hex}.bin"
    aad = f"nexa-azure-document-canary-v1\0{account}\0{container}\0{name}".encode("ascii")

    def exercise(blob: Any) -> None:
        condition = import_module("azure.core").MatchConditions.IfNotModified
        challenge = os.urandom(64)
        encrypted = _encrypt_blob(key, challenge, aad)
        try:
            result = blob.upload_blob(encrypted, overwrite=False, logging_enable=False)
        except Exception:
            # The server may have accepted the upload before a transport error.
            # Never delete anything unless the upload returned its exact ETag.
            raise DocumentStorageError("Azure Blob canary write unverified; no cleanup attempted") from None
        etag = result.get("etag") if result is not None and hasattr(result, "get") else None
        if not isinstance(etag, str) or re.fullmatch(r'"[A-Za-z0-9._:-]{1,96}"', etag) is None:
            raise DocumentStorageError("Azure Blob canary write ETag unverified; no cleanup attempted")

        try:
            downloaded = blob.download_blob(
                offset=0, length=len(encrypted) + 1, etag=etag, match_condition=condition, logging_enable=False
            ).readall()
            if type(downloaded) is not bytes or not hmac.compare_digest(downloaded, encrypted):
                raise DocumentStorageError("Azure Blob canary ciphertext mismatch")
            if not hmac.compare_digest(_decrypt_blob(key, downloaded, aad), challenge):
                raise DocumentStorageError("Azure Blob canary plaintext mismatch")
        finally:
            try:
                try:
                    blob.delete_blob(etag=etag, match_condition=condition, logging_enable=False)
                except transport.not_found as exc:
                    if exc.error_code != "BlobNotFound":
                        raise
                try:
                    blob.get_blob_properties(logging_enable=False)
                except transport.not_found as exc:
                    if exc.error_code != "BlobNotFound":
                        raise
                else:
                    raise DocumentStorageError("Azure Blob canary remains present")
            except Exception:
                raise DocumentStorageError("Azure Blob canary cleanup unverified") from None

    await asyncio.to_thread(transport.with_blob, name, exercise, canary=True)


class AzureEncryptedDocumentStorage(DocumentStorage):
    """Write-once encrypted blobs, authenticated using managed identity only."""

    def __init__(self, config: DocumentStorageConfig) -> None:
        if (
            config.provider != "azure_blob"
            or not allows_azure_provider_environment(config.environment)
            or os.getenv("DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY") != "YES"
        ):
            raise ConfigError("Azure document storage requires isolated synthetic development or qualified staging")
        if (
            config.environment == "staging"
            or os.getenv("NEXA_AZURE_STAGING_PROFILE") == "azure-only"
        ) and config != get_document_storage_config():
            raise ConfigError("Azure storage configuration differs from the qualified binding")
        account = config.azure_account or ""
        container = config.azure_container or ""
        if not re.fullmatch(r"[a-z0-9]{3,24}", account):
            raise ConfigError("Invalid Azure storage account name")
        if not re.fullmatch(r"nexa-demo-[a-z0-9]+(?:-[a-z0-9]+)*", container) or len(container) > 63:
            raise ConfigError("Use a dedicated nexa-demo- Azure container")
        if not config.encryption_key:
            raise ConfigError("Missing document storage encryption key")
        self.key = _key_bytes(config.encryption_key)
        self.account = account
        self.container = container
        self.client_id = config.azure_managed_identity_client_id
        if self.client_id:
            self._canonical_id(self.client_id)
        self._prefix = f"azure+encrypted://{account}/{container}/"
        self._transport = _AzureDocumentBlobTransport(account, container, self.client_id)

    @staticmethod
    def _canonical_id(value: str) -> str:
        try:
            if str(uuid.UUID(value)) == value:
                return value
        except (ValueError, TypeError, AttributeError):
            pass
        raise DocumentStorageError("Invalid document owner identifier")

    def _owner_prefix(self, patient_id: str, tenant_id: str | None = None) -> str:
        patient = self._canonical_id(patient_id)
        if tenant_id is None:
            return _patient_object_prefix(patient)
        return f"{self._canonical_id(tenant_id)}/{patient}/"

    def _key_for_ref(self, storage_ref: str, owner_prefix: str) -> str:
        prefix = self._prefix + owner_prefix
        if not storage_ref.startswith(prefix):
            raise DocumentStorageError("Document ownership or storage namespace mismatch")
        suffix = storage_ref[len(prefix):]
        if not re.fullmatch(r"[0-9a-f]{32}\.bin", suffix):
            raise DocumentStorageError("Invalid document object reference")
        return owner_prefix + suffix

    def _bound_aad(self, object_key: str, patient_id: str, tenant_id: str | None) -> bytes:
        aad = (
            _aad(tenant_id, patient_id, object_key)
            if tenant_id is not None
            else _patient_aad(patient_id, object_key)
        )
        return b"nexa-azure-document-v1\0" + self._prefix.encode("ascii") + b"\0" + aad

    def _blob_name(self, object_key: str) -> str:
        # Avoid patient/tenant identifiers in cloud object names and HTTP paths.
        return hashlib.sha256((self._prefix + object_key).encode("ascii")).hexdigest() + ".bin"

    def _with_blob(self, object_key: str, operation: Callable[[Any], Any]) -> Any:
        return self._transport.with_blob(self._blob_name(object_key), operation)

    async def _put(
        self, data: bytes, *, patient_id: str, tenant_id: str | None, mime_type: str
    ) -> StoredDocument:
        if not data or len(data) > _MAX_PLAINTEXT:
            raise DocumentStorageError("Unsupported document size")
        key = self._owner_prefix(patient_id, tenant_id) + uuid.uuid4().hex + ".bin"
        encrypted = _encrypt_blob(self.key, data, self._bound_aad(key, patient_id, tenant_id))

        def upload(blob: Any) -> None:
            blob.upload_blob(encrypted, overwrite=False, logging_enable=False)

        await asyncio.to_thread(self._with_blob, key, upload)
        return StoredDocument(
            self._prefix + key, hashlib.sha256(data).hexdigest(), len(data), mime_type, key
        )

    async def _get(
        self, storage_ref: str, *, patient_id: str, tenant_id: str | None,
        expected_size: int | None = None,
    ) -> bytes:
        key = self._key_for_ref(storage_ref, self._owner_prefix(patient_id, tenant_id))
        if expected_size is not None and (
            type(expected_size) is not int or not 1 <= expected_size <= _MAX_PLAINTEXT
        ):
            raise DocumentStorageError("Invalid expected document size")

        def download(blob: Any) -> bytes:
            # Bound memory and reject oversized ciphertext rather than streaming
            # partial unauthenticated plaintext to a caller.
            downloader = blob.download_blob(
                offset=0, length=_MAX_CIPHERTEXT + 1, logging_enable=False
            )
            return downloader.readall()

        encrypted = await asyncio.to_thread(self._with_blob, key, download)
        if not 29 <= len(encrypted) <= _MAX_CIPHERTEXT:
            raise DocumentStorageError("Stored document size is invalid")
        if expected_size is not None and len(encrypted) != expected_size + 28:
            raise DocumentStorageError("Stored document size mismatch")
        plaintext = _decrypt_blob(self.key, encrypted, self._bound_aad(key, patient_id, tenant_id))
        if expected_size is not None and len(plaintext) != expected_size:
            raise DocumentStorageError("Stored document size mismatch")
        return plaintext

    async def _delete(
        self, storage_ref: str, *, patient_id: str, tenant_id: str | None
    ) -> None:
        key = self._key_for_ref(storage_ref, self._owner_prefix(patient_id, tenant_id))

        def delete(blob: Any) -> None:
            try:
                blob.delete_blob(logging_enable=False)
            except self._transport.not_found as exc:
                # A missing container/permission/transport error is not proof of
                # successful deletion. Only an absent current blob is idempotent.
                if exc.error_code != "BlobNotFound":
                    raise

        await asyncio.to_thread(self._with_blob, key, delete)

    async def put_document(
        self, data: bytes, *, tenant_id: str, patient_id: str, mime_type: str
    ) -> StoredDocument:
        return await self._put(data, patient_id=patient_id, tenant_id=tenant_id, mime_type=mime_type)

    async def get_document_bytes(
        self, storage_ref: str, *, tenant_id: str, patient_id: str
    ) -> bytes:
        return await self._get(storage_ref, patient_id=patient_id, tenant_id=tenant_id)

    async def delete_document(
        self, storage_ref: str, *, tenant_id: str, patient_id: str
    ) -> None:
        await self._delete(storage_ref, patient_id=patient_id, tenant_id=tenant_id)

    async def put_patient_document(
        self, data: bytes, *, patient_id: str, mime_type: str
    ) -> StoredDocument:
        return await self._put(data, patient_id=patient_id, tenant_id=None, mime_type=mime_type)

    async def get_patient_document_bytes(
        self, storage_ref: str, *, patient_id: str, expected_size: int | None = None
    ) -> bytes:
        return await self._get(
            storage_ref, patient_id=patient_id, tenant_id=None,
            expected_size=expected_size,
        )

    async def delete_patient_document(self, storage_ref: str, *, patient_id: str) -> None:
        await self._delete(storage_ref, patient_id=patient_id, tenant_id=None)
