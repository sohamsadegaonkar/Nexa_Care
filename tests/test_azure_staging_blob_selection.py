"""Offline tests for the Blob candidate and the actual staging launcher."""

import io
import os
import unittest
from contextlib import redirect_stderr
from types import MappingProxyType
from unittest.mock import patch

from scripts import start_azure_staging_api
from scripts.azure_staging_blob_selection import select_blob_provider


class AzureStagingBlobSelectionTest(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "ENVIRONMENT": "staging",
            "NEXA_AZURE_STAGING_PROFILE": "azure-only",
            "DOCUMENT_STORAGE_PROVIDER": "azure_blob",
            "DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY": "YES",
            "DOCUMENT_STORAGE_AZURE_ACCOUNT": "nexafixture",
            "DOCUMENT_STORAGE_AZURE_CONTAINER": "nexa-demo-fixture",
            "DOCUMENT_STORAGE_ENCRYPTION_KEY": "synthetic-presence-only",
            "DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID": "11111111-1111-1111-1111-111111111111",
        }

    def test_only_selects_the_explicit_synthetic_blob_candidate(self):
        snapshot = dict(self.settings)
        self.assertEqual(select_blob_provider(MappingProxyType(self.settings)), "azure_blob")
        self.assertEqual(self.settings, snapshot)

    def test_no_selection_outside_staging_or_azure_only(self):
        for invalid in (
            {"ENVIRONMENT": "production"},
            {"ENVIRONMENT": "test"},
            {"NEXA_AZURE_STAGING_PROFILE": "hybrid"},
            {"NEXA_AZURE_STAGING_PROFILE": ""},
        ):
            with self.subTest(invalid=invalid):
                self.assertIsNone(select_blob_provider(self.settings | invalid))

    def test_no_implicit_blob_selection_or_legacy_fallback(self):
        for provider in ("", "s3", "local"):
            with self.subTest(provider=provider):
                self.assertIsNone(
                    select_blob_provider(self.settings | {"DOCUMENT_STORAGE_PROVIDER": provider})
                )
        missing_provider = dict(self.settings)
        missing_provider.pop("DOCUMENT_STORAGE_PROVIDER")
        self.assertIsNone(select_blob_provider(missing_provider))

    def test_requires_exact_synthetic_opt_in(self):
        for value in ("", "yes", "NO"):
            with self.subTest(value=value):
                self.assertIsNone(select_blob_provider(
                    self.settings | {"DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY": value}
                ))

    def run_launcher(self, settings):
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, settings, clear=True),
            patch.object(start_azure_staging_api, "check_database"),
            patch.object(start_azure_staging_api, "check_redis"),
            patch.object(start_azure_staging_api.os, "execv") as execv,
            redirect_stderr(stderr),
        ):
            status = start_azure_staging_api.main()
        return status, stderr.getvalue().strip(), execv

    def test_selected_candidate_does_not_start_api(self):
        status, message, execv = self.run_launcher(self.settings)
        self.assertEqual((status, message), (1, "AZURE_ONLY_STAGING_BLOB_SELECTED_NOT_READY"))
        execv.assert_not_called()

    def test_missing_blob_requirements_fail_before_api_start(self):
        for name, expected in (
            ("DOCUMENT_STORAGE_AZURE_ACCOUNT", "AZURE_BLOB_ACCOUNT_INVALID"),
            ("DOCUMENT_STORAGE_AZURE_CONTAINER", "AZURE_BLOB_CONTAINER_INVALID"),
            ("DOCUMENT_STORAGE_ENCRYPTION_KEY", "AZURE_BLOB_ENCRYPTION_SETTING_REQUIRED"),
            ("DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID", "AZURE_BLOB_IDENTITY_INVALID"),
        ):
            with self.subTest(name=name):
                settings = dict(self.settings)
                settings.pop(name)
                status, message, execv = self.run_launcher(settings)
                self.assertEqual((status, message), (1, expected))
                execv.assert_not_called()

    def test_malformed_blob_settings_return_only_stable_codes(self):
        status, message, execv = self.run_launcher(self.settings | {
            "DOCUMENT_STORAGE_AZURE_ACCOUNT": "synthetic-INVALID-account",
            "DOCUMENT_STORAGE_AZURE_CONTAINER": "unscoped-synthetic-container",
            "DOCUMENT_STORAGE_ENCRYPTION_KEY": "  ",
            "DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID": "synthetic-invalid-id",
        })
        self.assertEqual(status, 1)
        self.assertEqual(message.split(", "), [
            "AZURE_BLOB_ACCOUNT_INVALID",
            "AZURE_BLOB_CONTAINER_INVALID",
            "AZURE_BLOB_ENCRYPTION_SETTING_REQUIRED",
            "AZURE_BLOB_IDENTITY_INVALID",
        ])
        execv.assert_not_called()

    def test_retired_profile_cannot_start_without_blob_settings(self):
        status, message, execv = self.run_launcher({"NEXA_AZURE_STAGING_PROFILE": "hybrid"})
        self.assertEqual((status, message), (1, "AZURE_STAGING_PROFILE_INVALID"))
        execv.assert_not_called()
