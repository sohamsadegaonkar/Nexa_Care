"""Explicitly bind the shared app Blob transport to the synthetic staging probe."""

from collections.abc import Mapping

from app.core.production_runtime import RuntimePreflightError
from app.services.azure_document_storage import (
    check_azure_document_blob_canary,
    check_document_blob_canary_target,
)
from app.services.document_storage import DocumentStorageError
from scripts.azure_staging_blob_selection import select_blob_provider
from scripts.azure_staging_provider_preflight import azure_staging_blob_requirement_blockers
from scripts.azure_staging_runtime_composition_candidate import (
    AzureProbeOperation,
    AzureProbeTarget,
    AzureProviderEvidence,
    AzureProviderProbe,
)


def bind_azure_staging_document_blob_probe(settings: Mapping[str, str]) -> AzureProviderProbe:
    """Bind one exact document target without opening clients or doing I/O.

    An authorized qualification caller may pass the callback as
    AzureStagingProviderProbes(blob_round_trip=...). Nothing installs it in
    the launcher, and identity/scope checks do not grant authorization.
    """
    values = dict(settings)
    if select_blob_provider(values) is None or azure_staging_blob_requirement_blockers(values):
        raise RuntimePreflightError("AZURE_DOCUMENT_BLOB_PROBE_CONFIGURATION_INVALID")
    account = values["DOCUMENT_STORAGE_AZURE_ACCOUNT"]
    container = values["DOCUMENT_STORAGE_AZURE_CONTAINER"]
    try:
        client_id = check_document_blob_canary_target(
            account, container, values["DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID"],
        )
    except DocumentStorageError:
        raise RuntimePreflightError("AZURE_DOCUMENT_BLOB_PROBE_TARGET_INVALID") from None
    encryption_key = values["DOCUMENT_STORAGE_ENCRYPTION_KEY"]

    expected = AzureProbeTarget(
        endpoint=f"https://{account}.blob.core.windows.net",
        container=container,
        identity_client_id=client_id,
    )

    async def probe(target: AzureProbeTarget) -> AzureProviderEvidence:
        if expected != target:
            raise RuntimePreflightError("AZURE_DOCUMENT_BLOB_PROBE_TARGET_MISMATCH")
        await check_azure_document_blob_canary(
            account=account, container=container, client_id=client_id, encryption_key=encryption_key
        )
        return AzureProviderEvidence(AzureProbeOperation.BLOB_ENCRYPTED_ROUND_TRIP, expected)

    return probe
