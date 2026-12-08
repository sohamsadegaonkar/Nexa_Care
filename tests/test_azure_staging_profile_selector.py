import io
import os
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from scripts import start_azure_staging_api


class AzureStagingProfileSelectorTest(unittest.TestCase):
    def run_profile(self, profile, *, db_error=None, redis_error=None):
        environment = {} if profile is None else {"NEXA_AZURE_STAGING_PROFILE": profile}
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(start_azure_staging_api, "check_database", side_effect=db_error) as db,
            patch.object(start_azure_staging_api, "check_redis", side_effect=redis_error) as redis,
            patch.object(start_azure_staging_api, "azure_staging_provider_blockers") as preflight,
            patch.object(start_azure_staging_api.os, "execv") as execv,
            redirect_stderr(stderr),
        ):
            status = start_azure_staging_api.main()
            preflight.assert_not_called()
            db.assert_called_once_with(os.environ, migration=False)
            if db_error:
                redis.assert_not_called()
            else:
                redis.assert_called_once_with(os.environ)
        return status, execv, stderr.getvalue().strip()

    def test_unset_and_retired_profiles_cannot_start(self):
        for profile in (None, "hybrid"):
            with self.subTest(profile=profile):
                status, execv, stderr = self.run_profile(profile)
                self.assertEqual((status, stderr), (1, "AZURE_STAGING_PROFILE_INVALID"))
                execv.assert_not_called()

    def test_azure_only_is_blocked_without_falling_back(self):
        status, execv, stderr = self.run_profile("azure-only")
        self.assertEqual((status, stderr), (1, "AZURE_ONLY_STAGING_PROFILE_NOT_READY"))
        execv.assert_not_called()

    def test_unknown_profile_is_blocked_without_echoing_input(self):
        status, execv, stderr = self.run_profile("unknown-fixture-value")
        self.assertEqual((status, stderr), (1, "AZURE_STAGING_PROFILE_INVALID"))
        execv.assert_not_called()

    def test_database_guard_still_takes_precedence(self):
        status, execv, stderr = self.run_profile(
            "azure-only", db_error=ValueError("AZURE_STAGING_DATABASE_TARGET_REJECTED")
        )
        self.assertEqual((status, stderr), (1, "AZURE_STAGING_DATABASE_TARGET_REJECTED"))
        execv.assert_not_called()

    def test_redis_guard_still_takes_precedence(self):
        status, execv, stderr = self.run_profile(
            "azure-only", redis_error=ValueError("AZURE_STAGING_REDIS_TARGET_REJECTED")
        )
        self.assertEqual((status, stderr), (1, "AZURE_STAGING_REDIS_TARGET_REJECTED"))
        execv.assert_not_called()
