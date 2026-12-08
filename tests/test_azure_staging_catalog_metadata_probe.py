"""Offline contract for a read-only key metadata probe."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import MagicMock, patch

from app.services.medication_catalog_signing import MedicationCatalogSigningError
from scripts.check_azure_staging_catalog_metadata import check_azure_staging_catalog_metadata
from tests import test_azure_staging_catalog_signature_interop as fixture_module

KEY, SETTINGS = fixture_module.KEY, fixture_module.SETTINGS

IDENTITY = "12345678-1234-4234-8234-123456789abc"
PROBE_SETTINGS = SETTINGS | {"AZURE_CATALOG_VERIFY_IDENTITY_CLIENT_ID": IDENTITY}


class AzureCatalogMetadataProbeTest(IsolatedAsyncioTestCase):
    async def test_probes_pinned_key_under_explicit_identity(self):
        fixture = fixture_module.AzureStagingCatalogSignatureInteropTest()
        fixture.setUp()
        credential = MagicMock()
        keys = MagicMock()
        keys.return_value.__enter__.return_value = fixture.reader
        await check_azure_staging_catalog_metadata(
            PROBE_SETTINGS, credential_factory=credential, key_client_factory=keys,
        )
        credential.assert_called_once_with(
            client_id=IDENTITY, retry_total=0, connection_timeout=5, read_timeout=10,
        )
        args = keys.call_args.kwargs
        self.assertEqual(args["vault_url"], KEY.split("/keys/")[0])
        self.assertIs(args["credential"], credential.return_value.__enter__.return_value)
        self.assertFalse(args["logging_enable"])
        fixture.reader.get_key.assert_called_once_with(
            "nexa-demo-catalog-signing", version="a" * 32, logging_enable=False,
        )
        self.assertEqual([call[0] for call in fixture.reader.method_calls], ["get_key"])
        keys.return_value.__exit__.assert_called_once()
        credential.return_value.__exit__.assert_called_once()

    async def test_invalid_or_reused_identity_does_not_import_sdk(self):
        for changed in (
            {"AZURE_CATALOG_VERIFY_IDENTITY_CLIENT_ID": ""},
            {"AZURE_CATALOG_VERIFY_IDENTITY_CLIENT_ID": "00000000-0000-0000-0000-000000000000"},
            {"AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID": IDENTITY.upper()},
            {"AZURE_CATALOG_PUBLISH_IDENTITY_CLIENT_ID": IDENTITY},
            {"NEXA_AZURE_STAGING_PROFILE": "hybrid"},
            {"ENVIRONMENT": "production"},
        ):
            with self.subTest(changed=tuple(changed)), patch(
                "scripts.check_azure_staging_catalog_metadata.import_module"
            ) as load:
                with self.assertRaises(MedicationCatalogSigningError):
                    await check_azure_staging_catalog_metadata(PROBE_SETTINGS | changed)
                load.assert_not_called()

    async def test_bad_sdk_constructor_releases_credential_and_redacts_error(self):
        credential = MagicMock()
        keys = MagicMock(side_effect=RuntimeError("synthetic-value-not-for-logs"))
        with self.assertRaisesRegex(
            MedicationCatalogSigningError, "^CATALOG_SIGNING_PROVIDER_UNAVAILABLE$"
        ) as caught:
            await check_azure_staging_catalog_metadata(
                PROBE_SETTINGS, credential_factory=credential, key_client_factory=keys,
            )
        self.assertTrue(caught.exception.__suppress_context__)
        credential.return_value.__exit__.assert_called_once()
