"""Read-only catalog-key check for the future synthetic Azure staging startup path."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, ExitStack
from importlib import import_module
import os
import sys
from uuid import UUID

from app.services.azure_medication_catalog_signing import (
    AzureStagingMedicationCatalogSigningProvider,
)
from app.services.medication_catalog_signing import MedicationCatalogSigningError
from scripts.azure_staging_catalog_signer_selection import (
    select_azure_staging_catalog_signer_candidate,
)
from scripts.azure_staging_catalog_signing_config import (
    read_azure_staging_catalog_signing_config,
)


def _reader_identity(settings: Mapping[str, str]) -> str:
    name = "AZURE_CATALOG_VERIFY_IDENTITY_CLIENT_ID"
    try:
        canonical = UUID(settings.get(name, ""))
    except (AttributeError, TypeError, ValueError):
        raise MedicationCatalogSigningError("AZURE_CATALOG_VERIFY_IDENTITY_REQUIRED") from None
    if canonical.int == 0 or str(canonical) != settings[name].lower():
        raise MedicationCatalogSigningError("AZURE_CATALOG_VERIFY_IDENTITY_REQUIRED")
    for other in ("AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID", "AZURE_CATALOG_PUBLISH_IDENTITY_CLIENT_ID"):
        if str(canonical) == settings.get(other, "").strip().lower():
            raise MedicationCatalogSigningError("AZURE_CATALOG_VERIFY_IDENTITY_NOT_DISTINCT")
    return str(canonical)


@contextmanager
def open_azure_staging_catalog_verifier(
    settings: Mapping[str, str],
    *,
    credential_factory=None,
    key_client_factory=None,
) -> Iterator[AzureStagingMedicationCatalogSigningProvider]:
    """Open only the dedicated public-key reader, never a catalog signing client."""
    if select_azure_staging_catalog_signer_candidate(settings) is None:
        raise MedicationCatalogSigningError("AZURE_CATALOG_PROVIDER_REQUIRED")
    config = read_azure_staging_catalog_signing_config(settings)
    identity = _reader_identity(settings)
    vault_url = config.key_identifier.split("/keys/", 1)[0]
    try:
        if credential_factory is None:
            credential_factory = import_module("azure.identity").ManagedIdentityCredential
        if key_client_factory is None:
            key_client_factory = import_module("azure.keyvault.keys").KeyClient
    except (ImportError, AttributeError):
        raise MedicationCatalogSigningError("AZURE_CATALOG_SDK_UNAVAILABLE") from None
    with ExitStack() as stack:
        try:
            credential = stack.enter_context(credential_factory(
                client_id=identity, retry_total=0, connection_timeout=5, read_timeout=10,
            ))
            key_client = stack.enter_context(key_client_factory(
                vault_url=vault_url, credential=credential, logging_enable=False,
                retry_total=0, connection_timeout=5, read_timeout=10,
            ))
            verifier = AzureStagingMedicationCatalogSigningProvider(settings, key_client=key_client)
        except MedicationCatalogSigningError:
            raise
        except Exception:
            raise MedicationCatalogSigningError("CATALOG_SIGNING_PROVIDER_UNAVAILABLE") from None
        yield verifier


async def check_azure_staging_catalog_metadata(
    settings: Mapping[str, str],
    *,
    credential_factory=None,
    key_client_factory=None,
) -> None:
    """Read one pinned public key; this does not qualify an artifact or authorize startup."""
    try:
        with open_azure_staging_catalog_verifier(
            settings, credential_factory=credential_factory, key_client_factory=key_client_factory,
        ) as verifier:
            await verifier.assert_ready()
    except MedicationCatalogSigningError:
        raise
    except Exception:
        raise MedicationCatalogSigningError("CATALOG_SIGNING_PROVIDER_UNAVAILABLE") from None


def main() -> int:
    try:
        asyncio.run(check_azure_staging_catalog_metadata(os.environ))
    except MedicationCatalogSigningError as error:
        print(error.code, file=sys.stderr)
        return 1
    print("AZURE_CATALOG_KEY_METADATA_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
