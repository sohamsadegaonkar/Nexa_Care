"""Bind the exact staged synthetic Azure Layout canary without doing I/O."""

from collections.abc import Mapping

from app.ai.azure_document_intelligence import (
    check_azure_layout_staging_canary,
    checked_azure_layout_canary_identity,
)
from app.ai.extractor import ProviderResponseError
from app.core.production_runtime import RuntimePreflightError
from scripts.azure_staging_runtime_composition_candidate import (
    AzureProbeOperation,
    AzureProbeTarget,
    AzureProviderEvidence,
    AzureProviderProbe,
)


def bind_azure_staging_document_ocr_probe(settings: Mapping[str, str]) -> AzureProviderProbe:
    """Bind one provider and identity; does not activate or authorize staging."""
    values = dict(settings)
    if (
        values.get("ENVIRONMENT") != "staging"
        or values.get("NEXA_AZURE_STAGING_PROFILE") != "azure-only"
        or values.get("DOCUMENT_EXTRACTION_PROVIDER", "").strip().lower() != "azure_document_intelligence"
        or values.get("AZURE_DOCUMENT_AI_SYNTHETIC_ONLY") != "YES"
        or values.get("DOCUMENT_AI_ASYNC_MULTIPAGE_ENABLED", "false").strip().lower()
        not in {"false", "no", "off", "0"}
    ):
        raise RuntimePreflightError("AZURE_DOCUMENT_OCR_PROBE_CONFIGURATION_INVALID")
    endpoint = values.get("AZURE_DOCUMENT_AI_ENDPOINT", "")
    try:
        timeout = float(values.get("DOCUMENT_AI_TIMEOUT_SECONDS", "30"))
        identity = checked_azure_layout_canary_identity(
            endpoint, values.get("AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID", ""), timeout,
        )
    except (OverflowError, ValueError, ProviderResponseError):
        raise RuntimePreflightError("AZURE_DOCUMENT_OCR_PROBE_TARGET_INVALID") from None

    expected = AzureProbeTarget(endpoint=endpoint, identity_client_id=identity)

    async def probe(target: AzureProbeTarget) -> AzureProviderEvidence:
        if target != expected:
            raise RuntimePreflightError("AZURE_DOCUMENT_OCR_PROBE_TARGET_MISMATCH")
        await check_azure_layout_staging_canary(
            endpoint=endpoint, identity_id=identity, timeout_seconds=timeout,
        )
        return AzureProviderEvidence(AzureProbeOperation.OCR_SYNTHETIC_EXTRACTION, expected)

    return probe
