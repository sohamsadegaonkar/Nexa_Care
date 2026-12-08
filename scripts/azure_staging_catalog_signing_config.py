"""Read a synthetic catalog signing reference without activating a signer."""

from collections.abc import Mapping
from dataclasses import dataclass, field
import re

from app.services.medication_catalog_signing import MedicationCatalogSigningError


_KEY_FIELD = "AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID"
_CATALOG_KEY_REFERENCE = re.compile(
    r"https://(?P<vault>nexa-demo-cat-[a-z0-9]+(?:-[a-z0-9]+)*)"
    r"\.vault\.azure\.net/keys/nexa-demo-catalog-signing/[0-9a-f]{32}"
)


@dataclass(frozen=True, slots=True)
class AzureStagingCatalogSigningConfig:
    """A checked reference only; not a provider, authorization, or readiness."""

    key_identifier: str = field(repr=False)


def read_azure_staging_catalog_signing_config(
    settings: Mapping[str, str],
) -> AzureStagingCatalogSigningConfig:
    """Validate explicit synthetic scope and reference syntax, without I/O."""
    if (
        settings.get("ENVIRONMENT") != "staging"
        or settings.get("NEXA_AZURE_STAGING_PROFILE") != "azure-only"
        or settings.get("AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY") != "YES"
    ):
        raise MedicationCatalogSigningError("AZURE_CATALOG_SIGNER_SYNTHETIC_SCOPE_REQUIRED")

    reference = settings.get(_KEY_FIELD, "")
    if not reference.strip():
        raise MedicationCatalogSigningError("CATALOG_SIGNING_KEY_REQUIRED")
    match = _CATALOG_KEY_REFERENCE.fullmatch(reference) if len(reference) <= 255 else None
    if match is None or len(match["vault"]) > 24:
        raise MedicationCatalogSigningError("AZURE_CATALOG_SIGNING_KEY_VERSION_REQUIRED")

    return AzureStagingCatalogSigningConfig(key_identifier=reference)
