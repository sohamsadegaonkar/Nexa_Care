"""Prove the isolated static contract without reaching a hosted service."""

import os
from unittest.mock import patch

from app.core.production_runtime import validate_production_configuration
from scripts import start_azure_staging_api
from scripts.azure_staging_startup_configuration_candidate import (
    azure_staging_startup_configuration_issues,
)
from tests.test_azure_staging_catalog_metadata_probe import PROBE_SETTINGS
from tests.test_slice_8a_production_runtime import valid_production_environment

_DB = "nexa-stg-123456789abcd.postgres.database.azure.com"
_REDIS = "nexa-stg-123456789abcd.malaysiawest.redis.azure.net"
_ID = "23456789-2345-4345-8345-23456789abcd"


def azure_config():
    env = valid_production_environment()
    for name in (
        "AWS_REGION", "KMS_KEY_ID", "AWS_PATIENT_SPECIFIC_KMS_KEYS",
        "DOCUMENT_AI_AWS_REGION", "DOCUMENT_STORAGE_S3_BUCKET",
        "DOCUMENT_STORAGE_S3_REGION", "DOCUMENT_STORAGE_S3_KMS_KEY_ID",
        "MEDICATION_CATALOG_SIGNING_KEY_ID", "SUPABASE_URL", "SUPABASE_KEY",
    ):
        env.pop(name)
    return env | PROBE_SETTINGS | {
        "NEXA_STAGING_AUTH_PROJECT_REF": "a" * 20,
        "NEXA_STAGING_AUTH_PUBLISHABLE_KEY": "sb_publishable_" + "b" * 20,
        "NEXA_AZURE_STAGING_POSTGRES_HOST": _DB,
        "DATABASE_URL": f"postgresql+asyncpg://nexa_api_runtime:synthetic@{_DB}:5432/nexacare_staging",
        "NEXA_AZURE_STAGING_REDIS_HOST": _REDIS,
        "UPSTASH_REDIS_URL": f"rediss://:synthetic@{_REDIS}:10000/0?ssl_check_hostname=true",
        "DOCUMENT_STORAGE_PROVIDER": "azure_blob",
        "DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY": "YES",
        "DOCUMENT_STORAGE_AZURE_ACCOUNT": "nexafixture",
        "DOCUMENT_STORAGE_AZURE_CONTAINER": "nexa-demo-fixture",
        "DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID": _ID,
        "ENCRYPTION_BACKEND": "azure_key_vault",
        "AZURE_KMS_SYNTHETIC_ONLY": "YES",
        "AZURE_DEK_KEY_ID": "https://nexa-demo-fixture.vault.azure.net/keys/nexa-demo-dek/" + "a" * 32,
        "AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID": _ID,
        "DOCUMENT_EXTRACTION_PROVIDER": "azure_document_intelligence",
        "AZURE_DOCUMENT_AI_SYNTHETIC_ONLY": "YES",
        "AZURE_DOCUMENT_AI_ENDPOINT": "https://nexa-demo-fixture.cognitiveservices.azure.com",
        "AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID": _ID,
        "PATIENT_SOURCE_CLAMD_MAX_BYTES": "20971520",
    }


def test_azure_static_success_does_not_activate_launcher_or_pass_legacy_validator(capsys):
    env = azure_config()
    assert azure_staging_startup_configuration_issues(env) == ()
    assert "DOCUMENT_STORAGE_PROVIDER: s3 required" in validate_production_configuration(env)
    assert validate_production_configuration(valid_production_environment()) == []
    with patch.dict(os.environ, env, clear=True), patch.object(start_azure_staging_api.os, "execv") as execv:
        assert start_azure_staging_api.main() == 1
        execv.assert_not_called()
    assert capsys.readouterr().err.strip() == "AZURE_ONLY_STAGING_KEY_VAULT_SELECTED_NOT_READY"


def test_non_synthetic_profiles_and_mixed_provider_credentials_fail_closed():
    config = azure_config()
    assert azure_staging_startup_configuration_issues(config | {"ENVIRONMENT": "production"}) == (
        "AZURE_ONLY_STAGING_SCOPE_REQUIRED",
    )
    assert azure_staging_startup_configuration_issues(config | {"NEXA_AZURE_STAGING_PROFILE": "hybrid"}) == (
        "AZURE_ONLY_STAGING_SCOPE_REQUIRED",
    )
    failures = azure_staging_startup_configuration_issues(config | {
        "DOCUMENT_STORAGE_PROVIDER": "s3", "AWS_CONFIG_FILE": "value-not-for-logs",
        "AWS_SESSION_TOKEN": "other-value-not-for-logs",
        "AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": "NO",
    })
    assert {
        "AZURE_BLOB_PROVIDER_REQUIRED", "AZURE_ONLY_AWS_CONFIGURATION_FORBIDDEN",
        "AWS_SESSION_TOKEN: static AWS credentials forbidden",
        "AZURE_CATALOG_SIGNER_SYNTHETIC_SCOPE_REQUIRED",
    } <= set(failures)
    assert "value-not-for-logs" not in repr(failures)


def test_tls_and_other_common_protections_are_not_removed():
    failures = azure_staging_startup_configuration_issues(azure_config() | {
        "TRUSTED_HOSTS": "*", "AUTO_COMMIT": "true",
        "DATABASE_SSL_CA_PATH": "", "FORWARDED_ALLOW_IPS": "0.0.0.0/0",
        "PATIENT_SOURCE_CLAMD_MAX_BYTES": "10485760",
        "UPSTASH_REDIS_URL": "redis://:fixture@127.0.0.1:6379/0",
        "DATABASE_URL": "postgresql+asyncpg://admin:fixture@127.0.0.1/nexacare_staging",
        "AZURE_CATALOG_VERIFY_IDENTITY_CLIENT_ID": _ID,
    })
    assert {
        "TRUSTED_HOSTS: explicit hosts without wildcards required",
        "AUTO_COMMIT: must be false", "DATABASE_SSL_CA_PATH: required",
        "FORWARDED_ALLOW_IPS: explicit non-public networks required",
        "PATIENT_SOURCE_CLAMD_MAX_BYTES: must cover effective upload limit",
        "AZURE_STAGING_REDIS_TARGET_INVALID", "AZURE_STAGING_DATABASE_TARGET_INVALID",
        "AZURE_CATALOG_VERIFY_IDENTITY_NOT_DISTINCT",
    } <= set(failures)



def test_azure_static_auth_requires_publishable_key_and_denies_legacy_access():
    env = azure_config()
    for injected in (
        {"SUPABASE_KEY": "never-disclose-service-role"},
        {"SUPABASE_URL": "https://other-legacy-project.example.test"},
    ):
        issues = azure_staging_startup_configuration_issues(env | injected)
        assert issues == ("AZURE_ONLY_LEGACY_SUPABASE_CONFIGURATION_FORBIDDEN",)
    for broken in (
        {"NEXA_STAGING_AUTH_PROJECT_REF": ""},
        {"NEXA_STAGING_AUTH_PROJECT_REF": "https://auth.example.test"},
        {"NEXA_STAGING_AUTH_PUBLISHABLE_KEY": "sb_secret_" + "a" * 24},
    ):
        issues = azure_staging_startup_configuration_issues(env | broken)
        assert issues == ("AZURE_STAGING_PHONE_AUTH_CONFIGURATION_INVALID",)
        assert not any(value in str(issues) for value in broken.values() if value)
