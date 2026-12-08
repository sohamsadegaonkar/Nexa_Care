"""Local-image-only smoke test for the exact Azure Container Apps API command."""

from __future__ import annotations

import ast
import base64
from collections.abc import Mapping
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

_IMAGE = "nexa-azure-api:ci"
_DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
_ROOT = Path(__file__).resolve().parents[1]
_API_COMMAND = ("python", "/app/scripts/start_azure_staging_api.py")
_IMAGE_CHECK = """
from pathlib import Path
from azure.identity import ManagedIdentityCredential
from azure.storage.blob import ContainerClient
from azure.keyvault.keys import KeyClient
from azure.keyvault.keys.crypto import CryptographyClient
from azure.ai.documentintelligence import DocumentIntelligenceClient
from scripts.azure_staging_launch_candidate import prepare_azure_staging_launch_candidate
import boto3

for relative in (
    'scripts/container_start.sh',
    'scripts/start_azure_staging_api.py',
    'scripts/azure_staging_launch_candidate.py',
    'scripts/azure_staging_runtime_composition_candidate.py',
    'scripts/azure_staging_blob_probe.py',
    'scripts/azure_staging_ocr_probe.py',
    'scripts/azure_staging_catalog_artifact_probe.py',
    'app/services/azure_document_storage.py',
    'app/services/azure_key_vault_envelope.py',
    'app/services/azure_medication_catalog_signing.py',
    'app/ai/azure_document_intelligence.py',
):
    assert Path('/app', relative).is_file(), 'packaged startup file is missing'
assert Path('/etc/ssl/certs/ca-certificates.crt').is_file(), 'CA bundle is missing'
"""


class ContainerSmokeError(RuntimeError):
    """Explicit failure for a local image contract, without raw Docker output."""


def source_api_command(template: str) -> tuple[str, ...]:
    candidates = re.findall(
        r"(?m)^[ \t]+name: 'api'[ \t]*\n[ \t]+image: [^\n]+\n[ \t]+command: (\[[^\n]+\])[ \t]*$",
        template,
    )
    try:
        if len(candidates) == 1 and ast.literal_eval(candidates[0]) == list(_API_COMMAND):
            return _API_COMMAND
    except (SyntaxError, ValueError):
        pass
    raise ContainerSmokeError("ACA_API_COMMAND_CONTRACT_CHANGED")


def _key(value: bytes) -> str:
    return base64.urlsafe_b64encode(value * 32).decode("ascii")


def _synthetic_environment() -> dict[str, str]:
    suffix = "123456789abcd"
    postgres = f"nexa-stg-{suffix}.postgres.database.azure.com"
    redis = f"nexa-stg-{suffix}.malaysiawest.redis.azure.net"
    identity = "23456789-2345-4345-8345-23456789abcd"
    return {
        "ENVIRONMENT": "staging",
        "NEXA_AZURE_STAGING_PROFILE": "azure-only",
        "NEXA_AZURE_STAGING_POSTGRES_HOST": postgres,
        "DATABASE_URL": f"postgresql+asyncpg://nexa_api_runtime:synthetic@{postgres}:5432/nexacare_staging",
        "DATABASE_SSL_CA_PATH": "/etc/ssl/certs/ca-certificates.crt",
        "NEXA_AZURE_STAGING_REDIS_HOST": redis,
        "UPSTASH_REDIS_URL": f"rediss://:synthetic@{redis}:10000/0?ssl_check_hostname=true",
        "NEXA_STAGING_AUTH_PROJECT_REF": "a" * 20,
        "NEXA_STAGING_AUTH_PUBLISHABLE_KEY": "sb_publishable_" + "b" * 20,
        "HANDSHAKE_PEPPER_SECRET": "h" * 48,
        "MFA_ENCRYPTION_KEY": _key(b"m"),
        "PII_ENCRYPTION_KEY": _key(b"p"),
        "PATIENT_JWT_SECRET": "j" * 48,
        "OTP_RATE_LIMIT_HMAC_SECRET": "o" * 48,
        "PROVIDER_REGISTRATION_IDEMPOTENCY_HMAC_SECRET": "r" * 48,
        "PROVIDER_CONTACT_ASSURANCE_HMAC_SECRET": "c" * 48,
        "PATIENT_GRANT_REFERENCE_HMAC_SECRET": "g" * 48,
        "OPERATIONS_AUTH_TOKEN": "x" * 48,
        "CORS_ALLOWED_ORIGINS": "https://web.nexa.example.test",
        "TRUSTED_HOSTS": "api.nexa.example.test",
        "TRUSTED_PROXY_NETWORKS": "10.0.0.0/24",
        "FORWARDED_ALLOW_IPS": "10.0.0.0/24",
        "PUSH_STATUS_TRANSPORT": "poll",
        "AUTO_COMMIT": "false",
        "DATABASE_ECHO_SQL": "false",
        "PATIENT_SOURCE_MALWARE_SCANNER": "clamd",
        "PATIENT_SOURCE_CLAMD_HOST": "127.0.0.1",
        "PATIENT_SOURCE_CLAMD_PORT": "3310",
        "PATIENT_SOURCE_CLAMD_MAX_BYTES": "20971520",
        "DOCUMENT_STORAGE_PROVIDER": "azure_blob",
        "DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY": "YES",
        "DOCUMENT_STORAGE_AZURE_ACCOUNT": "nexademoimagefixture",
        "DOCUMENT_STORAGE_AZURE_CONTAINER": "nexa-demo-documents",
        "DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID": identity,
        "DOCUMENT_STORAGE_ENCRYPTION_KEY": _key(b"d"),
        "ENCRYPTION_BACKEND": "azure_key_vault",
        "AZURE_KMS_SYNTHETIC_ONLY": "YES",
        "AZURE_DEK_KEY_ID": "https://nexa-demo-fixture.vault.azure.net/keys/nexa-demo-dek/" + "a" * 32,
        "AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID": identity,
        "DOCUMENT_EXTRACTION_PROVIDER": "azure_document_intelligence",
        "AZURE_DOCUMENT_AI_SYNTHETIC_ONLY": "YES",
        "AZURE_DOCUMENT_AI_ENDPOINT": "https://nexa-demo-fixture.cognitiveservices.azure.com",
        "AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID": identity,
        "MEDICATION_CATALOG_SIGNING_PROVIDER": "azure_key_vault_catalog",
        "AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": "YES",
        "AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID": (
            "https://nexa-demo-cat-fixture.vault.azure.net/keys/nexa-demo-catalog-signing/" + "b" * 32
        ),
        "AZURE_CATALOG_VERIFY_IDENTITY_CLIENT_ID": "12345678-1234-4234-8234-123456789abc",
        "NEXA_AZURE_STAGING_CATALOG_RELEASE_ID": "f3832d5b-1691-48cf-a42a-04c07a6941ee",
        "NEXA_AZURE_STAGING_CATALOG_MANIFEST_SHA256": "c" * 64,
    }


def _run(
    name: str,
    environment: Mapping[str, str],
    *,
    command: tuple[str, ...] | None = None,
    expected_stderr: str | None = None,
) -> None:
    if name not in {"sdk", "legacy", "db", "tls", "pin", "qualification"}:
        raise ValueError("Unknown offline test case")
    container = f"nexa-api-{name}-{uuid4().hex[:12]}"
    details = [
        *_DOCKER, "run", "--rm", "--pull", "never", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--name", container,
    ]
    for key, value in environment.items():
        # Explicit fixtures only. Never inherit credential vars into the image.
        details.extend(("-e", f"{key}={value}"))
    if command:
        details.extend(("--entrypoint", command[0], _IMAGE, *command[1:]))
    else:
        details.append(_IMAGE)

    try:
        run = subprocess.run(details, capture_output=True, text=True, check=False, timeout=15)
    except subprocess.TimeoutExpired:
        try:
            subprocess.run(
                [*_DOCKER, "rm", "-f", container], capture_output=True, check=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
            raise ContainerSmokeError(f"{name}: timeout and local-container cleanup unverified") from None
        raise ContainerSmokeError(f"{name}: ordered startup denial not observed before timeout") from None
    except OSError:
        raise ContainerSmokeError("LOCAL_DOCKER_UNAVAILABLE") from None

    expected_exit = 0 if expected_stderr is None else 1
    if run.returncode != expected_exit or run.stdout or run.stderr.splitlines() != (
        [] if expected_stderr is None else [expected_stderr]
    ):
        raise ContainerSmokeError(f"{name}: unexpected local image result (exit {run.returncode})")


def smoke(template: str) -> None:
    command = source_api_command(template)
    synthetic = _synthetic_environment()
    no_pin = {
        key: value for key, value in synthetic.items() if key not in {
            "NEXA_AZURE_STAGING_CATALOG_RELEASE_ID", "NEXA_AZURE_STAGING_CATALOG_MANIFEST_SHA256",
        }
    }
    _run("sdk", {}, command=("python", "-c", _IMAGE_CHECK))
    # Preserve the default shipped shell's original unsafe-staging denial.
    _run("legacy", {"ENVIRONMENT": "staging"}, expected_stderr="ERROR: unsafe container startup configuration")
    _run("db", {"ENVIRONMENT": "staging", "NEXA_AZURE_STAGING_PROFILE": "azure-only"}, command=command,
         expected_stderr="AZURE_STAGING_DATABASE_TARGET_REJECTED")
    _run("tls", synthetic | {"UPSTASH_REDIS_URL": synthetic["UPSTASH_REDIS_URL"].replace("rediss://", "redis://")},
         command=command, expected_stderr="AZURE_STAGING_REDIS_TARGET_REJECTED")
    _run("pin", no_pin, command=command, expected_stderr="AZURE_ONLY_STAGING_KEY_VAULT_SELECTED_NOT_READY")
    _run("qualification", synthetic, command=command, expected_stderr="AZURE_ONLY_STAGING_HOSTED_QUALIFICATION_REQUIRED")


def main() -> int:
    try:
        smoke((_ROOT / "deploy/azure/application.bicep").read_text(encoding="utf-8"))
    except ContainerSmokeError as error:
        print(f"AZURE_STAGING_CONTAINER_OFFLINE_SMOKE_FAILED: {error}", file=sys.stderr)
        return 1
    except OSError:
        print("AZURE_STAGING_CONTAINER_OFFLINE_SMOKE_FAILED: ACA_TEMPLATE_UNAVAILABLE", file=sys.stderr)
        return 1
    print("AZURE_STAGING_CONTAINER_OFFLINE_SMOKE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
