import os
import unittest
from types import MappingProxyType

from scripts.azure_staging_provider_preflight import azure_staging_provider_blockers


class AzureStagingProviderPreflightTest(unittest.TestCase):
    def setUp(self):
        identity = "11111111-1111-1111-1111-111111111111"
        self.settings = {
            "ENVIRONMENT": "staging",
            "DOCUMENT_STORAGE_PROVIDER": "azure_blob",
            "DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY": "YES",
            "DOCUMENT_STORAGE_AZURE_ACCOUNT": "nexafixture",
            "DOCUMENT_STORAGE_AZURE_CONTAINER": "nexa-demo-fixture",
            "DOCUMENT_STORAGE_ENCRYPTION_KEY": "synthetic-presence-only",
            "DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID": identity,
            "ENCRYPTION_BACKEND": "azure_key_vault",
            "AZURE_KMS_SYNTHETIC_ONLY": "YES",
            "AZURE_DEK_KEY_ID": "https://nexa-demo-fixture.vault.azure.net/keys/nexa-demo-dek/" + "1" * 32,
            "AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID": identity,
            "DOCUMENT_EXTRACTION_PROVIDER": "azure_document_intelligence",
            "AZURE_DOCUMENT_AI_SYNTHETIC_ONLY": "YES",
            "AZURE_DOCUMENT_AI_ENDPOINT": "https://nexa-demo-fixture.cognitiveservices.azure.com",
            "AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID": identity,
        }

    def test_well_shaped_configuration_remains_blocked_on_catalog(self):
        self.assertEqual(
            azure_staging_provider_blockers(self.settings),
            ("AZURE_CATALOG_SIGNER_NOT_IMPLEMENTED",),
        )

    def test_wrong_environment_and_aws_provider_are_rejected(self):
        self.settings.update(ENVIRONMENT="production", DOCUMENT_STORAGE_PROVIDER="s3")
        blockers = azure_staging_provider_blockers(self.settings)
        self.assertIn("AZURE_STAGING_ENVIRONMENT_REQUIRED", blockers)
        self.assertIn("AZURE_BLOB_PROVIDER_REQUIRED", blockers)

    def test_all_synthetic_opt_ins_are_explicit(self):
        for field, label in (
            ("DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY", "BLOB"),
            ("AZURE_KMS_SYNTHETIC_ONLY", "KEY_VAULT"),
            ("AZURE_DOCUMENT_AI_SYNTHETIC_ONLY", "OCR"),
        ):
            with self.subTest(field=field):
                del self.settings[field]
                self.assertIn(
                    f"AZURE_{label}_SYNTHETIC_OPT_IN_REQUIRED",
                    azure_staging_provider_blockers(self.settings),
                )
                self.settings[field] = "YES"

    def test_unversioned_wrap_key_and_missing_identity_are_rejected(self):
        self.settings["AZURE_DEK_KEY_ID"] = self.settings["AZURE_DEK_KEY_ID"].rsplit("/", 1)[0]
        self.settings.pop("AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID")
        blockers = azure_staging_provider_blockers(self.settings)
        self.assertIn("AZURE_KEY_VAULT_VERSIONED_KEY_REQUIRED", blockers)
        self.assertIn("AZURE_KEY_VAULT_IDENTITY_INVALID", blockers)

    def test_ocr_host_multipage_and_nonfinite_timeout_are_rejected(self):
        self.settings.update(
            AZURE_DOCUMENT_AI_ENDPOINT="http://nexa-demo-fixture.cognitiveservices.azure.com",
            DOCUMENT_AI_ASYNC_MULTIPAGE_ENABLED="true",
            DOCUMENT_AI_TIMEOUT_SECONDS="NaN",
        )
        blockers = azure_staging_provider_blockers(self.settings)
        for code in ("AZURE_OCR_ENDPOINT_INVALID", "AZURE_OCR_ASYNC_MULTIPAGE_UNSUPPORTED", "AZURE_OCR_TIMEOUT_INVALID"):
            self.assertIn(code, blockers)

    def test_invalid_values_are_not_reflected_or_written(self):
        self.settings["DOCUMENT_STORAGE_AZURE_ACCOUNT"] = "fixture-private-value!"
        self.settings["DOCUMENT_STORAGE_ENCRYPTION_KEY"] = "  "
        before_env = dict(os.environ)
        blockers = azure_staging_provider_blockers(MappingProxyType(self.settings))
        self.assertIn("AZURE_BLOB_ACCOUNT_INVALID", blockers)
        self.assertIn("AZURE_BLOB_ENCRYPTION_SETTING_REQUIRED", blockers)
        self.assertNotIn("fixture-private-value", repr(blockers))
        self.assertEqual(dict(os.environ), before_env)

    def test_bounded_timeout_uses_inclusive_upper_limit(self):
        for value, invalid in (("0", True), ("120", False), ("120.01", True), ("garbage", True)):
            with self.subTest(value=value):
                self.settings["DOCUMENT_AI_TIMEOUT_SECONDS"] = value
                actual = azure_staging_provider_blockers(self.settings)
                self.assertEqual("AZURE_OCR_TIMEOUT_INVALID" in actual, invalid)
