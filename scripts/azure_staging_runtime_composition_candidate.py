"""Exercise explicit provider bindings for synthetic Azure staging, without starting the API.

This candidate is intentionally disconnected from the launcher and lifespan.
It is not an activation gate or a release decision. The built-in wrapping
probe uses the application's real SDK boundary. All remaining provider
callbacks require explicit trusted runtime bindings, not metadata lookups.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from inspect import iscoroutinefunction
from pathlib import Path
import re
from types import MappingProxyType
from typing import TypeVar
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import DatabaseConfig
from app.core.database import build_database_connect_args
from app.core.production_runtime import (
    RuntimePreflightError,
    verify_database_runtime,
    verify_redis_runtime,
)
from app.security.patient_source_malware_scanner import patient_source_scanner_health
from app.services.azure_key_vault_envelope import check_azure_staging_wrapping_round_trip
from scripts.azure_staging_catalog_signing_config import read_azure_staging_catalog_signing_config
from scripts.azure_staging_startup_configuration_candidate import (
    azure_staging_startup_configuration_issues,
)
from scripts.check_azure_staging_catalog_metadata import (
    _reader_identity,
    check_azure_staging_catalog_metadata,
)


class AzureProbeOperation(StrEnum):
    BLOB_ENCRYPTED_ROUND_TRIP = "blob_encrypted_round_trip"
    KEY_VAULT_WRAP_UNWRAP = "key_vault_wrap_unwrap"
    OCR_SYNTHETIC_EXTRACTION = "ocr_synthetic_extraction"
    CATALOG_ARTIFACT_SIGNATURE = "catalog_artifact_signature"


@dataclass(frozen=True, slots=True)
class CatalogArtifactPin:
    """Explicit release and independently pinned SHA-256 of the synthetic manifest."""

    release_id: UUID
    manifest_sha256: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AzureProbeTarget:
    """Expected target. No secrets or clinical payload are passed to a callback."""

    endpoint: str = field(repr=False)
    identity_client_id: str = field(repr=False)
    container: str | None = field(default=None, repr=False)
    catalog_artifact: CatalogArtifactPin | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class AzureProviderEvidence:
    """Observed operation and Azure target reported by the trusted adapter probe."""

    operation: AzureProbeOperation
    observed_target: AzureProbeTarget = field(repr=False)


AzureProviderProbe = Callable[[AzureProbeTarget], Awaitable[AzureProviderEvidence]]


@dataclass(frozen=True, slots=True)
class AzureStagingProviderProbes:
    """Require executable operations; unbound checks have no default success.

    Blob must verify a synthetic encrypted write/read and clean up its own
    disposable key. Wrap must recover the original synthetic bytes under
    the pinned version; metadata cannot satisfy it. OCR must actually
    extract and recognize its known synthetic fixture through the runtime
    adapter without inventing output. Catalog must verify the pinned manifest
    digest and signature for that exact release and key; fetching key metadata
    alone cannot satisfy it. Each callback obtains observed target details
    from its own binding and checks results, rather than echoing the request.
    The optional wrapping override is for another trusted binding; when
    absent, the candidate uses the shared runtime transport. The caller must
    separately authorize any required synthetic test effects.
    """

    blob_round_trip: AzureProviderProbe | None = field(default=None, repr=False)
    key_vault_wrap_unwrap: AzureProviderProbe | None = field(default=None, repr=False)
    ocr_synthetic_extraction: AzureProviderProbe | None = field(default=None, repr=False)
    catalog_artifact_signature: AzureProviderProbe | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class AzureStagingCompositionReport:
    """Observation only; not a startup, deployment, or release authorization."""

    migration_head: str
    observed_checks: tuple[str, ...]


_ProbeSpec = tuple[AzureProbeOperation, str]
_PROBES: tuple[_ProbeSpec, ...] = (
    (AzureProbeOperation.BLOB_ENCRYPTED_ROUND_TRIP, "blob_round_trip"),
    (AzureProbeOperation.KEY_VAULT_WRAP_UNWRAP, "key_vault_wrap_unwrap"),
    (AzureProbeOperation.OCR_SYNTHETIC_EXTRACTION, "ocr_synthetic_extraction"),
    (AzureProbeOperation.CATALOG_ARTIFACT_SIGNATURE, "catalog_artifact_signature"),
)
_T = TypeVar("_T")
_PROBE_TIMEOUT_SECONDS = 35
_OCR_PROBE_TIMEOUT_SECONDS = 125
_SCANNER_STARTUP_TIMEOUT_SECONDS = 45
_SCANNER_STARTUP_RETRY_SECONDS = 1


async def _step(
    error_code: str,
    action: Callable[[], Awaitable[_T]],
    *,
    timeout_seconds: int = _PROBE_TIMEOUT_SECONDS,
) -> _T:
    async def run() -> _T:
        return await action()

    try:
        return await asyncio.wait_for(run(), timeout=timeout_seconds)
    except Exception:
        # Do not propagate service URLs, token errors, or payloads to logs.
        # asyncio.CancelledError remains uncaught.
        raise RuntimePreflightError(error_code) from None


async def _await_scanner_ready(settings: Mapping[str, str]) -> None:
    # The scanner and API start in parallel. Retry only a configured scanner
    # that is not ready yet, with the entire wait bounded by the caller.
    # The existing health check still requires a usable signature database.
    while True:
        status = await patient_source_scanner_health(settings)
        if status == ("configured", "ready"):
            return
        if status != ("configured", "unavailable"):
            raise RuntimePreflightError("AZURE_STAGING_SCANNER_UNVERIFIED")
        await asyncio.sleep(_SCANNER_STARTUP_RETRY_SECONDS)


async def _postgres(settings: Mapping[str, str]) -> str:
    config = DatabaseConfig(
        url=settings["DATABASE_URL"],
        echo_sql=False,
        ssl_ca_path=Path(settings["DATABASE_SSL_CA_PATH"].strip()),
    )
    engine = create_async_engine(
        config.url,
        echo=False,
        pool_pre_ping=True,
        poolclass=NullPool,
        connect_args=build_database_connect_args(config),
    )
    try:
        return await verify_database_runtime(engine)
    finally:
        await engine.dispose()


async def _redis(settings: Mapping[str, str]) -> None:
    client = Redis.from_url(
        settings["UPSTASH_REDIS_URL"], decode_responses=True,
        ssl_cert_reqs="required", socket_connect_timeout=5, socket_timeout=10,
    )
    try:
        await verify_redis_runtime(client)
    finally:
        await client.aclose()


def _targets(
    settings: Mapping[str, str], catalog: CatalogArtifactPin,
) -> Mapping[AzureProbeOperation, AzureProbeTarget]:
    return {
        AzureProbeOperation.BLOB_ENCRYPTED_ROUND_TRIP: AzureProbeTarget(
            endpoint=f"https://{settings['DOCUMENT_STORAGE_AZURE_ACCOUNT']}.blob.core.windows.net",
            container=settings["DOCUMENT_STORAGE_AZURE_CONTAINER"],
            identity_client_id=str(UUID(settings["DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID"])),
        ),
        AzureProbeOperation.KEY_VAULT_WRAP_UNWRAP: AzureProbeTarget(
            endpoint=settings["AZURE_DEK_KEY_ID"],
            identity_client_id=str(UUID(settings["AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID"])),
        ),
        AzureProbeOperation.OCR_SYNTHETIC_EXTRACTION: AzureProbeTarget(
            endpoint=settings["AZURE_DOCUMENT_AI_ENDPOINT"],
            identity_client_id=str(UUID(settings["AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID"])),
        ),
        AzureProbeOperation.CATALOG_ARTIFACT_SIGNATURE: AzureProbeTarget(
            endpoint=read_azure_staging_catalog_signing_config(settings).key_identifier,
            identity_client_id=_reader_identity(settings),
            catalog_artifact=catalog,
        ),
    }


async def _key_vault_round_trip(target: AzureProbeTarget) -> AzureProviderEvidence:
    # Bound transport checks both SDK responses against this exact version
    # and compares the recovered challenge before any positive evidence.
    await check_azure_staging_wrapping_round_trip(target.endpoint, target.identity_client_id)
    return AzureProviderEvidence(AzureProbeOperation.KEY_VAULT_WRAP_UNWRAP, target)


async def check_azure_staging_runtime_composition(
    settings: Mapping[str, str],
    *,
    probes: AzureStagingProviderProbes | None = None,
    catalog: CatalogArtifactPin | None = None,
) -> AzureStagingCompositionReport:
    """Exercise candidate dependency checks against one validated settings snapshot.

    Reject missing bindings or pins before any service call. Build datastore
    clients from the validated settings, never process-global cached clients.
    The composition does not bind providers into the real application.
    """
    values = MappingProxyType(dict(settings))
    issues = azure_staging_startup_configuration_issues(values)
    if issues:
        raise RuntimePreflightError("AZURE_STAGING_STATIC_CONFIGURATION_INVALID", issues=issues)

    bindings: list[tuple[AzureProbeOperation, AzureProviderProbe]] = []
    missing: list[str] = []
    for operation, attribute in _PROBES:
        probe = getattr(probes, attribute, None)
        if probe is None and operation is AzureProbeOperation.KEY_VAULT_WRAP_UNWRAP:
            probe = _key_vault_round_trip
        if not (iscoroutinefunction(probe) or iscoroutinefunction(getattr(probe, "__call__", None))):
            missing.append(f"AZURE_{operation.name}_PROBE_REQUIRED")
        else:
            bindings.append((operation, probe))

    if (
        not isinstance(catalog, CatalogArtifactPin)
        or not isinstance(catalog.release_id, UUID)
        or catalog.release_id.int == 0
        or not isinstance(catalog.manifest_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", catalog.manifest_sha256)
    ):
        missing.append("AZURE_CATALOG_ARTIFACT_PIN_REQUIRED")
    if missing:
        raise RuntimePreflightError("AZURE_STAGING_PROBE_BINDINGS_INCOMPLETE", issues=tuple(missing))
    assert catalog is not None  # established by the artifact pin check above

    targets = _targets(values, catalog)
    if any(UUID(target.identity_client_id).int == 0 for target in targets.values()):
        raise RuntimePreflightError("AZURE_STAGING_PROBE_IDENTITY_INVALID")

    head = await _step("AZURE_STAGING_POSTGRES_UNVERIFIED", lambda: _postgres(values))
    await _step("AZURE_STAGING_REDIS_UNVERIFIED", lambda: _redis(values))
    await _step(
        "AZURE_STAGING_SCANNER_UNVERIFIED",
        lambda: _await_scanner_ready(values),
        timeout_seconds=_SCANNER_STARTUP_TIMEOUT_SECONDS,
    )

    await _step(
        "AZURE_STAGING_CATALOG_KEY_METADATA_UNVERIFIED",
        lambda: check_azure_staging_catalog_metadata(values),
    )
    for operation, probe in bindings:
        code = f"AZURE_{operation.name}_UNVERIFIED"
        target = targets[operation]
        evidence = await _step(
            code,
            lambda: probe(target),
            timeout_seconds=(
                _OCR_PROBE_TIMEOUT_SECONDS
                if operation is AzureProbeOperation.OCR_SYNTHETIC_EXTRACTION
                else _PROBE_TIMEOUT_SECONDS
            ),
        )
        if (
            type(evidence) is not AzureProviderEvidence
            or evidence.operation is not operation
            or evidence.observed_target != target
        ):
            raise RuntimePreflightError(code)

    return AzureStagingCompositionReport(
        migration_head=head,
        observed_checks=(
            "configuration", "postgres_schema", "redis", "clamd",
            "catalog_key_metadata", *(operation.value for operation, _ in bindings),
        ),
    )
