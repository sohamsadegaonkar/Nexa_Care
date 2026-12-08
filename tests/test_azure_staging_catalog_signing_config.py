"""Offline syntax and scope tests. No key, SDK client, or credentials."""

from dataclasses import FrozenInstanceError
from types import MappingProxyType
import unittest

from app.services.medication_catalog_signing import (
    AwsKmsMedicationCatalogSigningProvider,
    MedicationCatalogSigningError,
    build_production_medication_catalog_signer,
)
from scripts.azure_staging_catalog_signing_config import read_azure_staging_catalog_signing_config


class AzureStagingCatalogSigningConfigTest(unittest.TestCase):
    prefix = "https://nexa-demo-cat-fixture.vault.azure.net/keys/nexa-demo-catalog-signing/"
    reference = prefix + "1" * 32
    key_field = "AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID"

    def setUp(self):
        self.settings = {
            "ENVIRONMENT": "staging",
            "NEXA_AZURE_STAGING_PROFILE": "azure-only",
            "AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": "YES",
            self.key_field: self.reference,
        }

    def assert_error(self, settings, code):
        with self.assertRaises(MedicationCatalogSigningError) as err:
            read_azure_staging_catalog_signing_config(settings)
        self.assertEqual((err.exception.code, str(err.exception)), (code, code))

    def test_reads_exact_immutable_reference_without_mutation_or_repr_exposure(self):
        saved = dict(self.settings)
        result = read_azure_staging_catalog_signing_config(MappingProxyType(self.settings))
        self.assertEqual(result.key_identifier, self.reference)
        self.assertEqual(self.settings, saved)
        self.assertNotIn(self.reference, repr(result))
        with self.assertRaises(FrozenInstanceError):
            result.key_identifier = "should-not-change"

    def test_requires_explicit_synthetic_azure_only_staging(self):
        for override in (
            {"ENVIRONMENT": "production"},
            {"ENVIRONMENT": "test"},
            {"NEXA_AZURE_STAGING_PROFILE": "hybrid"},
            {"NEXA_AZURE_STAGING_PROFILE": ""},
            {"AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": "yes"},
            {"AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": ""},
        ):
            with self.subTest(override=override):
                self.assert_error(
                    self.settings | override, "AZURE_CATALOG_SIGNER_SYNTHETIC_SCOPE_REQUIRED",
                )

    def test_never_falls_back_to_aws_or_dek_settings(self):
        settings = dict(self.settings)
        settings.pop(self.key_field)
        settings["MEDICATION_CATALOG_SIGNING_KEY_ID"] = "synthetic-aws-key"
        settings["AZURE_DEK_KEY_ID"] = (
            "https://nexa-demo-fixture.vault.azure.net/keys/nexa-demo-dek/" + "1" * 32
        )
        self.assert_error(settings, "CATALOG_SIGNING_KEY_REQUIRED")
        self.assert_error(
            settings | {self.key_field: settings["AZURE_DEK_KEY_ID"]},
            "AZURE_CATALOG_SIGNING_KEY_VERSION_REQUIRED",
        )

    def test_rejects_noncanonical_or_unpinned_catalog_references_without_values(self):
        for value in (
            self.prefix.rstrip("/"),
            self.prefix + "latest",
            self.prefix + "a" * 31,
            self.reference.replace("https://", "http://"),
            self.reference.replace(".vault.azure.net", ".invalid"),
            self.reference.replace("/nexa-demo-catalog-signing/", "/nexa-demo-dek/"),
            self.reference.replace("cat-fixture", "cat-" + "q" * 20),
            self.reference + "?fixture=private-value",
            " " + self.reference,
            "x" * 256,
        ):
            with self.subTest(value_length=len(value)):
                self.assert_error(
                    self.settings | {self.key_field: value},
                    "AZURE_CATALOG_SIGNING_KEY_VERSION_REQUIRED",
                )

    def test_historical_aws_builder_ignores_azure_reference(self):
        provider = build_production_medication_catalog_signer(
            self.settings | {
                "NEXA_AZURE_STAGING_PROFILE": "hybrid",
                "MEDICATION_CATALOG_SIGNING_KEY_ID": "synthetic-aws-catalog",
            },
            kms_client=object(),
        )
        self.assertIsInstance(provider, AwsKmsMedicationCatalogSigningProvider)
        self.assertEqual(provider.key_identifier, "synthetic-aws-catalog")
