"""Offline verification of selection, priority, and the startup deny gate."""

import io
import os
import unittest
from contextlib import redirect_stderr
from types import MappingProxyType
from unittest.mock import patch

from scripts import start_azure_staging_api
from scripts.azure_staging_provider_preflight import (
    has_pinned_azure_staging_wrapping_key_reference,
)
from scripts.azure_staging_wrapping_selection import select_wrapping_provider


class AzureStagingWrappingSelectionTest(unittest.TestCase):
    key_prefix = "https://nexa-demo-fixture.vault.azure.net/keys/nexa-demo-dek/"
    pinned_key_reference = key_prefix + "1" * 32

    def setUp(self):
        self.settings = {
            "ENVIRONMENT": "staging",
            "NEXA_AZURE_STAGING_PROFILE": "azure-only",
            "ENCRYPTION_BACKEND": "azure_key_vault",
            "AZURE_KMS_SYNTHETIC_ONLY": "YES",
            "AZURE_DEK_KEY_ID": self.pinned_key_reference,
        }

    def test_explicit_staging_candidate_is_read_only(self):
        before = dict(self.settings)
        self.assertEqual(select_wrapping_provider(MappingProxyType(self.settings)), "azure_key_vault")
        self.assertEqual(self.settings, before)

    def test_non_target_profiles_and_environments_do_not_select(self):
        for setting in (
            {"ENVIRONMENT": "production"},
            {"ENVIRONMENT": "test"},
            {"NEXA_AZURE_STAGING_PROFILE": "hybrid"},
            {"NEXA_AZURE_STAGING_PROFILE": ""},
        ):
            with self.subTest(setting=setting):
                self.assertIsNone(select_wrapping_provider(self.settings | setting))

    def test_opt_in_and_backend_are_required_without_fallback(self):
        for setting in (
            {"AZURE_KMS_SYNTHETIC_ONLY": "yes"},
            {"AZURE_KMS_SYNTHETIC_ONLY": ""},
            {"ENCRYPTION_BACKEND": ""},
            {"ENCRYPTION_BACKEND": "kms"},
            {"ENCRYPTION_BACKEND": "local"},
        ):
            with self.subTest(setting=setting):
                self.assertIsNone(select_wrapping_provider(self.settings | setting))

    def test_key_reference_shape_matches_dedicated_version_pin(self):
        self.assertTrue(has_pinned_azure_staging_wrapping_key_reference(self.pinned_key_reference))
        for reference in (
            "",
            self.key_prefix.rstrip("/"),
            self.key_prefix + "latest",
            self.key_prefix + "1" * 31,
            self.pinned_key_reference.replace("https://", "http://"),
            self.pinned_key_reference.replace("nexa-demo-dek", "another-key"),
            self.pinned_key_reference.replace(".vault.azure.net", ".invalid"),
            self.pinned_key_reference + "?note=synthetic-test",
            " " + self.pinned_key_reference,
        ):
            with self.subTest(reference=reference):
                self.assertFalse(has_pinned_azure_staging_wrapping_key_reference(reference))

    def _complete_launcher_settings(self):
        suffix = "0123456789abc"
        postgres = f"nexa-stg-{suffix}.postgres.database.azure.com"
        redis = f"nexa-stg-{suffix}.malaysiawest.redis.azure.net"
        return self.settings | {
            "NEXA_AZURE_STAGING_POSTGRES_HOST": postgres,
            "DATABASE_URL": f"postgresql+asyncpg://nexa_api_runtime:synthetic@{postgres}/nexacare_staging",
            "NEXA_AZURE_STAGING_REDIS_HOST": redis,
            "UPSTASH_REDIS_URL": f"rediss://:synthetic@{redis}:10000/0?ssl_check_hostname=true",
            "DOCUMENT_STORAGE_PROVIDER": "azure_blob",
            "DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY": "YES",
            "DOCUMENT_STORAGE_AZURE_ACCOUNT": "nexafixture",
            "DOCUMENT_STORAGE_AZURE_CONTAINER": "nexa-demo-fixture",
            "DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID": "11111111-1111-1111-1111-111111111111",
            "DOCUMENT_STORAGE_ENCRYPTION_KEY": "synthetic-presence-only",
            "AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID": "11111111-1111-1111-1111-111111111111",
            "DOCUMENT_EXTRACTION_PROVIDER": "azure_document_intelligence",
            "AZURE_DOCUMENT_AI_SYNTHETIC_ONLY": "YES",
            "AZURE_DOCUMENT_AI_ENDPOINT": "https://nexa-demo-fixture.cognitiveservices.azure.com",
            "AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID": "11111111-1111-1111-1111-111111111111",
        }

    def test_launcher_preserves_blob_requirements_and_denies_selected_key_vault(self):
        settings = self._complete_launcher_settings()
        for overrides, expected in (
            ({}, "AZURE_ONLY_STAGING_KEY_VAULT_SELECTED_NOT_READY"),
            ({"AZURE_DEK_KEY_ID": ""}, "AZURE_KEY_VAULT_VERSIONED_KEY_REQUIRED"),
            ({"AZURE_DEK_KEY_ID": self.key_prefix + "latest"}, "AZURE_KEY_VAULT_VERSIONED_KEY_REQUIRED"),
            ({"AZURE_DEK_KEY_ID": "synthetic-private-value"}, "AZURE_KEY_VAULT_VERSIONED_KEY_REQUIRED"),
            ({"ENCRYPTION_BACKEND": "kms"}, "AZURE_ONLY_STAGING_BLOB_SELECTED_NOT_READY"),
            ({"DOCUMENT_STORAGE_AZURE_ACCOUNT": ""}, "AZURE_BLOB_ACCOUNT_INVALID"),
            ({"DATABASE_URL": ""}, "AZURE_STAGING_DATABASE_TARGET_REJECTED"),
            ({"UPSTASH_REDIS_URL": ""}, "AZURE_STAGING_REDIS_TARGET_REJECTED"),
        ):
            with self.subTest(expected=expected):
                stderr = io.StringIO()
                with (
                    patch.dict(os.environ, settings | overrides, clear=True),
                    patch.object(start_azure_staging_api.os, "execv") as execv,
                    redirect_stderr(stderr),
                ):
                    self.assertEqual(start_azure_staging_api.main(), 1)
                    execv.assert_not_called()
                self.assertEqual(stderr.getvalue().strip(), expected)

    def test_completeness_rejects_additional_missing_settings_without_exposing_values(self):
        settings = self._complete_launcher_settings() | {
            "AZURE_DOCUMENT_AI_ENDPOINT": "synthetic-private-value",
        }
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, settings, clear=True),
            patch.object(start_azure_staging_api.os, "execv") as execv,
            redirect_stderr(stderr),
        ):
            self.assertEqual(start_azure_staging_api.main(), 1)
            execv.assert_not_called()
        self.assertEqual(
            stderr.getvalue().strip(), "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE",
        )

    def test_missing_or_wrong_ocr_provider_names_only_the_fixed_requirement(self):
        for provider in ("", "synthetic-private-provider-value"):
            with self.subTest(provider_present=bool(provider)):
                settings = self._complete_launcher_settings()
                if provider:
                    settings["DOCUMENT_EXTRACTION_PROVIDER"] = provider
                else:
                    settings.pop("DOCUMENT_EXTRACTION_PROVIDER")
                stderr = io.StringIO()
                with (
                    patch.dict(os.environ, settings, clear=True),
                    patch.object(start_azure_staging_api.os, "execv") as execv,
                    redirect_stderr(stderr),
                ):
                    self.assertEqual(start_azure_staging_api.main(), 1)
                    execv.assert_not_called()
                self.assertEqual(stderr.getvalue().strip(), "AZURE_OCR_PROVIDER_REQUIRED")

    def test_unrecognized_validator_strings_are_never_printed(self):
        unexpected = "AZURE_OCR_PROVIDER_REQUIRED:synthetic-private-value"
        for blockers, expected in (
            ((unexpected,), "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE"),
            ((unexpected, "AZURE_OCR_PROVIDER_REQUIRED"), "AZURE_OCR_PROVIDER_REQUIRED"),
        ):
            with self.subTest(expected=expected):
                stderr = io.StringIO()
                with (
                    patch.dict(os.environ, self._complete_launcher_settings(), clear=True),
                    patch.object(start_azure_staging_api, "azure_staging_provider_blockers", return_value=blockers),
                    patch.object(start_azure_staging_api.os, "execv") as execv,
                    redirect_stderr(stderr),
                ):
                    self.assertEqual(start_azure_staging_api.main(), 1)
                    execv.assert_not_called()
                self.assertEqual(stderr.getvalue().strip(), expected)

    def test_empty_offline_blockers_cannot_unlock_startup(self):
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, self._complete_launcher_settings(), clear=True),
            patch.object(
                start_azure_staging_api, "azure_staging_provider_blockers", return_value=(),
            ) as preflight,
            patch.object(start_azure_staging_api.os, "execv") as execv,
            redirect_stderr(stderr),
        ):
            self.assertEqual(start_azure_staging_api.main(), 1)
            preflight.assert_called_once_with(os.environ)
            execv.assert_not_called()
        self.assertEqual(
            stderr.getvalue().strip(), "AZURE_ONLY_STAGING_KEY_VAULT_SELECTED_NOT_READY",
        )
