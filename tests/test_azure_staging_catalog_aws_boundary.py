"""Regression checks for untouched AWS catalog configuration, with no signing or I/O."""

import os
import unittest
from unittest.mock import patch, sentinel

from app.services.medication_catalog_signing import (
    AwsKmsMedicationCatalogSigningProvider,
    MedicationCatalogSigningError,
    build_production_medication_catalog_signer,
)
from scripts.azure_staging_catalog_signer_selection import (
    select_azure_staging_catalog_signer_candidate,
)


class AzureStagingCatalogAwsBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.fixtures = {
            "AWS_REGION": "ap-south-1",
            "MEDICATION_CATALOG_SIGNING_KEY_ID": "alias/synthetic-aws-catalog",
            "AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": "YES",
            "AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID": (
                "https://nexa-demo-cat-fixture.vault.azure.net/keys/nexa-demo-catalog-signing/"
                + "1" * 32
            ),
        }

    def test_legacy_environment_factory_stays_on_aws_despite_azure_settings(self):
        for scope in (
            {"ENVIRONMENT": "staging"},
            {
                "ENVIRONMENT": "staging",
                "NEXA_AZURE_STAGING_PROFILE": "hybrid",
                "MEDICATION_CATALOG_SIGNING_PROVIDER": "aws",
            },
            {"ENVIRONMENT": "pilot"},
            {"ENVIRONMENT": "production"},
        ):
            with self.subTest(scope=scope):
                with (
                    patch.dict(os.environ, self.fixtures | scope, clear=True),
                    patch("boto3.client", return_value=sentinel.aws_client) as client,
                    patch(
                        "scripts.azure_staging_catalog_signer_selection."
                        "read_azure_staging_catalog_signing_config"
                    ) as reader,
                ):
                    self.assertIsNone(select_azure_staging_catalog_signer_candidate(os.environ))
                    reader.assert_not_called()
                    provider = build_production_medication_catalog_signer()
                    client.assert_called_once_with("kms", region_name="ap-south-1")
                self.assertIsInstance(provider, AwsKmsMedicationCatalogSigningProvider)
                self.assertEqual(provider.key_identifier, "alias/synthetic-aws-catalog")
                self.assertEqual(provider.signature_algorithm, "ECDSA_SHA_256")

    def test_azure_reference_never_substitutes_for_missing_historical_aws_reference(self):
        settings = self.fixtures | {"ENVIRONMENT": "pilot"}
        del settings["MEDICATION_CATALOG_SIGNING_KEY_ID"]
        with patch.dict(os.environ, settings, clear=True), patch("boto3.client") as client:
            with self.assertRaises(MedicationCatalogSigningError) as error:
                build_production_medication_catalog_signer()
            client.assert_not_called()
        self.assertEqual(error.exception.code, "CATALOG_SIGNING_KEY_REQUIRED")
