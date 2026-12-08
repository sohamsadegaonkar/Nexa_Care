"""Compose static prerequisites for Azure-only staging; never start the API."""

from collections.abc import Mapping

from app.core.azure_staging_phone_auth import has_valid_staging_phone_auth_settings
from app.core.production_runtime import validate_azure_staging_common_configuration
from app.services.medication_catalog_signing import MedicationCatalogSigningError
from scripts.azure_staging_catalog_signer_selection import (
    select_azure_staging_catalog_signer_candidate,
)
from scripts.azure_staging_provider_preflight import (
    azure_staging_provider_configuration_blockers,
)
from scripts.azure_staging_targets import check_database, check_redis
from scripts.check_azure_staging_catalog_metadata import _reader_identity

_LEGACY_CATALOG_SETTING = "MEDICATION_CATALOG_SIGNING_KEY_ID"
_AWS_PREFIXES = ("AWS_", "NEXA_AZURE_AWS_", "DOCUMENT_STORAGE_S3_", "DOCUMENT_AI_AWS_")


def azure_staging_startup_configuration_issues(settings: Mapping[str, str]) -> tuple[str, ...]:
    """Return static configuration problems; no services or credential resolution."""
    if (
        settings.get("ENVIRONMENT") != "staging"
        or settings.get("NEXA_AZURE_STAGING_PROFILE") != "azure-only"
    ):
        return ("AZURE_ONLY_STAGING_SCOPE_REQUIRED",)
    issues = validate_azure_staging_common_configuration(settings)
    issues.extend(azure_staging_provider_configuration_blockers(settings))
    if any(
        value.strip() and (name.startswith(_AWS_PREFIXES) or name in {"KMS_KEY_ID", _LEGACY_CATALOG_SETTING})
        for name, value in settings.items() if name != "AWS_EC2_METADATA_DISABLED"
    ):
        issues.append("AZURE_ONLY_AWS_CONFIGURATION_FORBIDDEN")
    if any(settings.get(name, "").strip() for name in ("SUPABASE_URL", "SUPABASE_KEY")):
        issues.append("AZURE_ONLY_LEGACY_SUPABASE_CONFIGURATION_FORBIDDEN")
    if not has_valid_staging_phone_auth_settings(settings):
        issues.append("AZURE_STAGING_PHONE_AUTH_CONFIGURATION_INVALID")
    try:
        check_database(settings, migration=False)
    except ValueError:
        issues.append("AZURE_STAGING_DATABASE_TARGET_INVALID")
    try:
        check_redis(settings)
    except ValueError:
        issues.append("AZURE_STAGING_REDIS_TARGET_INVALID")
    try:
        if select_azure_staging_catalog_signer_candidate(settings) is None:
            issues.append("AZURE_CATALOG_PROVIDER_REQUIRED")
        else:
            _reader_identity(settings)
    except MedicationCatalogSigningError as exc:
        issues.append(exc.code)
    return tuple(issues)
