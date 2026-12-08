"""Select a synthetic staging wrapping candidate without using a key."""

from collections.abc import Mapping


def select_wrapping_provider(settings: Mapping[str, str]) -> str | None:
    """Return Key Vault only for an explicit synthetic Azure-only staging request."""
    if (
        settings.get("ENVIRONMENT") == "staging"
        and settings.get("NEXA_AZURE_STAGING_PROFILE") == "azure-only"
        and settings.get("ENCRYPTION_BACKEND", "").strip().lower() == "azure_key_vault"
        and settings.get("AZURE_KMS_SYNTHETIC_ONLY") == "YES"
    ):
        return "azure_key_vault"
    return None
