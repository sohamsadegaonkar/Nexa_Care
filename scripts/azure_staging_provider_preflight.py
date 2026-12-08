"""Validate synthetic Azure staging configuration without activating providers."""

from collections.abc import Mapping
from math import isfinite
import re


_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"


def azure_staging_blob_requirement_blockers(settings: Mapping[str, str]) -> tuple[str, ...]:
    """Validate only Blob target settings; selection and authorization are separate."""
    failures: list[str] = []
    if not re.fullmatch(r"[a-z0-9]{3,24}", settings.get("DOCUMENT_STORAGE_AZURE_ACCOUNT", "")):
        failures.append("AZURE_BLOB_ACCOUNT_INVALID")
    container = settings.get("DOCUMENT_STORAGE_AZURE_CONTAINER", "")
    if len(container) > 63 or not re.fullmatch(r"nexa-demo-[a-z0-9]+(?:-[a-z0-9]+)*", container):
        failures.append("AZURE_BLOB_CONTAINER_INVALID")
    if not settings.get("DOCUMENT_STORAGE_ENCRYPTION_KEY", "").strip():
        failures.append("AZURE_BLOB_ENCRYPTION_SETTING_REQUIRED")
    if not re.fullmatch(_UUID, settings.get("DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID", "")):
        failures.append("AZURE_BLOB_IDENTITY_INVALID")
    return tuple(failures)


def has_pinned_azure_staging_wrapping_key_reference(key: str) -> bool:
    """Check only dedicated Key Vault identifier syntax, not key state or access."""
    return len(key) <= 128 and re.fullmatch(
        r"https://nexa-demo-[a-z0-9-]{1,14}\.vault\.azure\.net/keys/nexa-demo-dek/[0-9a-f]{32}",
        key,
    ) is not None


def azure_staging_provider_configuration_blockers(settings: Mapping[str, str]) -> tuple[str, ...]:
    """Check static Blob, wrapping and OCR settings without provider calls."""
    failures: list[str] = []
    if settings.get("ENVIRONMENT") != "staging":
        failures.append("AZURE_STAGING_ENVIRONMENT_REQUIRED")

    for provider, selected, opt_in, label in (
        ("DOCUMENT_STORAGE_PROVIDER", "azure_blob", "DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY", "BLOB"),
        ("ENCRYPTION_BACKEND", "azure_key_vault", "AZURE_KMS_SYNTHETIC_ONLY", "KEY_VAULT"),
        (
            "DOCUMENT_EXTRACTION_PROVIDER",
            "azure_document_intelligence",
            "AZURE_DOCUMENT_AI_SYNTHETIC_ONLY",
            "OCR",
        ),
    ):
        if settings.get(provider, "").strip().lower() != selected:
            failures.append(f"AZURE_{label}_PROVIDER_REQUIRED")
        if settings.get(opt_in) != "YES":
            failures.append(f"AZURE_{label}_SYNTHETIC_OPT_IN_REQUIRED")

    failures.extend(azure_staging_blob_requirement_blockers(settings))

    if not re.fullmatch(
        r"https://nexa-demo-[a-z0-9-]+\.cognitiveservices\.azure\.com",
        settings.get("AZURE_DOCUMENT_AI_ENDPOINT", ""),
    ):
        failures.append("AZURE_OCR_ENDPOINT_INVALID")

    if not has_pinned_azure_staging_wrapping_key_reference(settings.get("AZURE_DEK_KEY_ID", "")):
        failures.append("AZURE_KEY_VAULT_VERSIONED_KEY_REQUIRED")

    for identity, label in (
        ("AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID", "KEY_VAULT"),
        ("AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID", "OCR"),
    ):
        if not re.fullmatch(_UUID, settings.get(identity, "")):
            failures.append(f"AZURE_{label}_IDENTITY_INVALID")

    if settings.get("DOCUMENT_AI_ASYNC_MULTIPAGE_ENABLED", "false").strip().lower() not in {
        "0", "false", "no", "off",
    }:
        failures.append("AZURE_OCR_ASYNC_MULTIPAGE_UNSUPPORTED")

    try:
        timeout = float(settings.get("DOCUMENT_AI_TIMEOUT_SECONDS", "30"))
    except (ValueError, OverflowError):
        timeout = 0
    if not isfinite(timeout) or not 0 < timeout <= 120:
        failures.append("AZURE_OCR_TIMEOUT_INVALID")

    return tuple(failures)


def azure_staging_provider_blockers(settings: Mapping[str, str]) -> tuple[str, ...]:
    """Preserve the existing fail-closed launcher until live composition qualifies."""
    return (*azure_staging_provider_configuration_blockers(settings), "AZURE_CATALOG_SIGNER_NOT_IMPLEMENTED")
