"""Classify a synthetic staging signer candidate without constructing it."""

from collections.abc import Mapping
from typing import Literal

from scripts.azure_staging_catalog_signing_config import read_azure_staging_catalog_signing_config


def select_azure_staging_catalog_signer_candidate(
    settings: Mapping[str, str],
) -> Literal["azure_key_vault_catalog"] | None:
    """Return only a label for an explicit, valid Azure catalog request.

    None means no Azure candidate was requested, never permission to fall
    back. An invalid explicit request preserves the config reader's fixed
    error. A selected candidate is not an implemented signer or readiness.
    """
    if settings.get("MEDICATION_CATALOG_SIGNING_PROVIDER") != "azure_key_vault_catalog":
        return None

    read_azure_staging_catalog_signing_config(settings)
    return "azure_key_vault_catalog"
