"""Selection tests only: no SDK client, signature, or real key."""

import io
import os
from contextlib import redirect_stderr
from types import MappingProxyType
import unittest
from unittest.mock import patch

from app.services.medication_catalog_signing import MedicationCatalogSigningError
from scripts import start_azure_staging_api
from scripts.azure_staging_catalog_signer_selection import (
    select_azure_staging_catalog_signer_candidate,
)
from scripts.azure_staging_provider_preflight import azure_staging_provider_blockers


class AzureStagingCatalogSignerSelectionTest(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "ENVIRONMENT": "staging",
            "NEXA_AZURE_STAGING_PROFILE": "azure-only",
            "MEDICATION_CATALOG_SIGNING_PROVIDER": "azure_key_vault_catalog",
            "AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": "YES",
            "AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID": (
                "https://nexa-demo-cat-fixture.vault.azure.net/keys/nexa-demo-catalog-signing/"
                + "1" * 32
            ),
        }

    def test_explicit_request_returns_a_value_free_candidate_label(self):
        original = dict(self.settings)
        label = select_azure_staging_catalog_signer_candidate(MappingProxyType(self.settings))
        self.assertEqual(label, "azure_key_vault_catalog")
        self.assertEqual(self.settings, original)
        self.assertNotIn(self.settings["AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID"], label)

    def test_does_not_infer_a_candidate_or_fallback(self):
        for value in ("", "aws", "local", "azure_key_vault"):
            with self.subTest(value=value):
                self.assertIsNone(select_azure_staging_catalog_signer_candidate(
                    self.settings | {"MEDICATION_CATALOG_SIGNING_PROVIDER": value}
                ))
        without_provider = dict(self.settings)
        without_provider.pop("MEDICATION_CATALOG_SIGNING_PROVIDER")
        self.assertIsNone(select_azure_staging_catalog_signer_candidate(without_provider))

    def test_invalid_explicit_request_fails_closed(self):
        for change, code in (
            ({"NEXA_AZURE_STAGING_PROFILE": "hybrid"}, "AZURE_CATALOG_SIGNER_SYNTHETIC_SCOPE_REQUIRED"),
            ({"ENVIRONMENT": "production"}, "AZURE_CATALOG_SIGNER_SYNTHETIC_SCOPE_REQUIRED"),
            ({"AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": ""}, "AZURE_CATALOG_SIGNER_SYNTHETIC_SCOPE_REQUIRED"),
            ({"AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID": ""}, "CATALOG_SIGNING_KEY_REQUIRED"),
            ({"AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID": "synthetic-private-value"}, "AZURE_CATALOG_SIGNING_KEY_VERSION_REQUIRED"),
        ):
            with self.subTest(code=code):
                with self.assertRaises(MedicationCatalogSigningError) as failure:
                    select_azure_staging_catalog_signer_candidate(self.settings | change)
                self.assertEqual((failure.exception.code, str(failure.exception)), (code, code))

    def test_valid_candidate_does_not_clear_blocker_or_start_api(self):
        identity = "11111111-1111-1111-1111-111111111111"
        settings = self.settings | {
            "DOCUMENT_STORAGE_PROVIDER": "azure_blob",
            "DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY": "YES",
            "DOCUMENT_STORAGE_AZURE_ACCOUNT": "nexafixture",
            "DOCUMENT_STORAGE_AZURE_CONTAINER": "nexa-demo-fixture",
            "DOCUMENT_STORAGE_ENCRYPTION_KEY": "synthetic-presence-only",
            "DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID": identity,
            "ENCRYPTION_BACKEND": "azure_key_vault",
            "AZURE_KMS_SYNTHETIC_ONLY": "YES",
            "AZURE_DEK_KEY_ID": "https://nexa-demo-fixture.vault.azure.net/keys/nexa-demo-dek/" + "2" * 32,
            "AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID": identity,
            "DOCUMENT_EXTRACTION_PROVIDER": "azure_document_intelligence",
            "AZURE_DOCUMENT_AI_SYNTHETIC_ONLY": "YES",
            "AZURE_DOCUMENT_AI_ENDPOINT": "https://nexa-demo-fixture.cognitiveservices.azure.com",
            "AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID": identity,
        }
        self.assertEqual(select_azure_staging_catalog_signer_candidate(settings), "azure_key_vault_catalog")
        self.assertEqual(azure_staging_provider_blockers(settings), ("AZURE_CATALOG_SIGNER_NOT_IMPLEMENTED",))
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, settings, clear=True),
            patch.object(start_azure_staging_api, "check_database"),
            patch.object(start_azure_staging_api, "check_redis"),
            patch.object(start_azure_staging_api.os, "execv") as execv,
            redirect_stderr(stderr),
        ):
            self.assertEqual(start_azure_staging_api.main(), 1)
            execv.assert_not_called()
        self.assertEqual(stderr.getvalue().strip(), "AZURE_ONLY_STAGING_KEY_VAULT_SELECTED_NOT_READY")
