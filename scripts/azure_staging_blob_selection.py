"""Resolve the Azure-only staging Blob candidate without activating storage."""

from collections.abc import Mapping


def select_blob_provider(settings: Mapping[str, str]) -> str | None:
    """Select the explicit synthetic Blob candidate; never modify settings.

    Selection is not authorization or readiness. The launcher still blocks
    this profile before any API process or provider can start.
    """
    if (
        settings.get("ENVIRONMENT") == "staging"
        and settings.get("NEXA_AZURE_STAGING_PROFILE") == "azure-only"
        and settings.get("DOCUMENT_STORAGE_PROVIDER", "").strip().lower() == "azure_blob"
        and settings.get("DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY") == "YES"
    ):
        return "azure_blob"
    return None
