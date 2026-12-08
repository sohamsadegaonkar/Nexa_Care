"""Prepare the actual synthetic Azure staging bindings without opening services."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import re
from types import MappingProxyType
from uuid import UUID

from app.core.azure_staging_runtime_scope import settings_digest
from app.core.production_runtime import RuntimePreflightError
from scripts.azure_staging_blob_probe import bind_azure_staging_document_blob_probe
from scripts.azure_staging_catalog_artifact_probe import bind_azure_staging_catalog_artifact_probe
from scripts.azure_staging_ocr_probe import bind_azure_staging_document_ocr_probe
from scripts.azure_staging_runtime_composition_candidate import (
    AzureStagingCompositionReport,
    AzureStagingProviderProbes,
    CatalogArtifactPin,
    _key_vault_round_trip,
    check_azure_staging_runtime_composition,
)
from scripts.azure_staging_startup_configuration_candidate import (
    azure_staging_startup_configuration_issues,
)

_CATALOG_RELEASE_ID = "NEXA_AZURE_STAGING_CATALOG_RELEASE_ID"
_CATALOG_MANIFEST_SHA256 = "NEXA_AZURE_STAGING_CATALOG_MANIFEST_SHA256"


@dataclass(frozen=True, slots=True)
class AzureStagingLaunchCandidate:
    """Prepared but not qualified or authorized to start an API process."""

    _settings: Mapping[str, str] = field(repr=False)
    _probes: AzureStagingProviderProbes = field(repr=False)
    _catalog: CatalogArtifactPin = field(repr=False)

    def matches_runtime_settings(self, settings: Mapping[str, str]) -> bool:
        return self._settings == settings

    def runtime_settings_digest(self) -> bytes:
        return settings_digest(self._settings)

    async def check_dependencies(self) -> AzureStagingCompositionReport:
        """Only for a separately authorized synthetic qualification operation.

        This can invoke real synthetic service operations. It is never called
        by normal startup and does not authorize startup or a release.
        """
        return await check_azure_staging_runtime_composition(
            self._settings, probes=self._probes, catalog=self._catalog,
        )


def _catalog_pin(settings: Mapping[str, str]) -> CatalogArtifactPin:
    raw_release = settings.get(_CATALOG_RELEASE_ID, "")
    digest = settings.get(_CATALOG_MANIFEST_SHA256, "")
    if not raw_release and not digest:
        raise RuntimePreflightError("AZURE_CATALOG_ARTIFACT_PIN_REQUIRED")
    try:
        release = UUID(raw_release)
        if release.int == 0 or str(release) != raw_release:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise RuntimePreflightError("AZURE_CATALOG_ARTIFACT_PIN_INVALID") from None
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise RuntimePreflightError("AZURE_CATALOG_ARTIFACT_PIN_INVALID")
    return CatalogArtifactPin(release, digest)


def prepare_azure_staging_launch_candidate(settings: Mapping[str, str]) -> AzureStagingLaunchCandidate:
    """Bind the exact provider stack from configuration; perform no service I/O.

    The catalog pin must be supplied independently from trusted release
    configuration, never derived from the live row being verified.
    """
    values = MappingProxyType(dict(settings))
    pin = _catalog_pin(values)
    issues = azure_staging_startup_configuration_issues(values)
    if issues or UUID(values["AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID"]).int == 0:
        raise RuntimePreflightError("AZURE_STAGING_STATIC_CONFIGURATION_INVALID")
    return AzureStagingLaunchCandidate(
        _settings=values,
        _probes=AzureStagingProviderProbes(
            blob_round_trip=bind_azure_staging_document_blob_probe(values),
            key_vault_wrap_unwrap=_key_vault_round_trip,
            ocr_synthetic_extraction=bind_azure_staging_document_ocr_probe(values),
            catalog_artifact_signature=bind_azure_staging_catalog_artifact_probe(values, catalog=pin),
        ),
        _catalog=pin,
    )
