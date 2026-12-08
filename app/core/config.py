"""Centralized configuration for Nexa Care.

Security posture:
- Secrets are loaded from environment variables (ideally via a local `.env` file that is NOT committed).
- Fail-fast validation prevents booting the API with missing credentials.

Note: This module only *loads* config; it does not open DB/Redis connections yet.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from app.core.azure_staging_runtime_scope import allows_azure_provider_environment

PROJECT_ROOT = Path(__file__).resolve().parents[2]
# Resolve the repository .env independently of the process working directory.
# Real deployment environment variables retain precedence over the local file.
load_dotenv(PROJECT_ROOT / ".env", override=False)


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def _require_env(name: str) -> str:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        raise ConfigError(f"Missing required environment variable: {name}")
    return value


@dataclass(frozen=True)
class SupabaseConfig:
    url: str
    key: str


@dataclass(frozen=True)
class RedisConfig:
    url: str


@dataclass(frozen=True)
class OtpRateLimitConfig:
    hmac_secret: str


@dataclass(frozen=True)
class ProviderRegistrationConfig:
    """Secret material for provider-bootstrap request fingerprinting."""

    idempotency_hmac_secret: str


@dataclass(frozen=True)
class ProviderContactAssuranceConfig:
    """Independent HMAC key for provider contact-verification proof material."""

    hmac_secret: str


@dataclass(frozen=True)
class PatientGrantReferenceConfig:
    """Independent HMAC key for opaque patient grant reference generation."""

    hmac_secret: str


@dataclass(frozen=True)
class HandshakeConfig:
    pepper_secret: str


@dataclass(frozen=True)
class ClinicConfig:
    api_key: str


@dataclass(frozen=True)
class DatabaseConfig:
    url: str
    echo_sql: bool = False
    ssl_ca_path: Path | None = None


@dataclass(frozen=True)
class DocumentExtractionConfig:
    provider: str
    environment: str
    api_url: str | None = None
    api_key: str | None = None
    aws_region: str = "ap-south-1"
    timeout_seconds: float = 30.0
    provider_max_attempts: int = 3
    job_max_attempts: int = 3
    azure_endpoint: str | None = None
    azure_identity_client_id: str | None = None
    async_multipage_enabled: bool = False
    reconciliation_max_attempts: int = 3
    reconciliation_window_seconds: int = 900
    reconciliation_batch_size: int = 25
    reconciliation_interval_seconds: int = 2


@dataclass(frozen=True)
class DocumentStorageConfig:
    provider: str
    environment: str
    local_root: Path | None = None
    encryption_key: str | None = None
    s3_bucket: str | None = None
    s3_region: str | None = None
    s3_kms_key_id: str | None = None
    azure_account: str | None = None
    azure_container: str | None = None
    azure_managed_identity_client_id: str | None = None


logger = logging.getLogger("nexa_config")


class RuntimeEnvironment(str, Enum):
    LOCAL = "local"
    DEVELOPMENT = "development"
    TEST = "test"
    ALPHA = "alpha"
    STAGING = "staging"
    PREVIEW = "preview"
    PILOT = "pilot"
    PRODUCTION = "production"

    @property
    def is_production_like(self) -> bool:
        return self in {self.STAGING, self.PREVIEW, self.PILOT, self.PRODUCTION}

    @property
    def is_test(self) -> bool:
        return self is self.TEST

    @property
    def is_demo_allowed(self) -> bool:
        return self in {self.LOCAL, self.DEVELOPMENT, self.TEST, self.ALPHA}

    @property
    def allows_simulator(self) -> bool:
        return self in {self.LOCAL, self.DEVELOPMENT, self.TEST}


_LEGACY_ENVIRONMENT_ALIASES = {"alpha-demo": "alpha"}
_SAFE_DEMO_ENVIRONMENTS = frozenset(
    env.value for env in RuntimeEnvironment if env.is_demo_allowed
)
_PRODUCTION_LIKE_ENVIRONMENTS = frozenset(
    env.value for env in RuntimeEnvironment if env.is_production_like
)


def _normalize_environment(raw: str) -> str:
    normalized = raw.strip().lower()
    if normalized in _LEGACY_ENVIRONMENT_ALIASES:
        logger.warning(
            "Deprecated runtime environment name used; migrate to canonical ENVIRONMENT value"
        )
        return _LEGACY_ENVIRONMENT_ALIASES[normalized]
    return normalized


def get_runtime_environment() -> RuntimeEnvironment:
    canonical_raw = os.getenv("ENVIRONMENT")
    legacy_raw = os.getenv("ENV")
    if canonical_raw and legacy_raw:
        canonical = _normalize_environment(canonical_raw)
        legacy = _normalize_environment(legacy_raw)
        if canonical != legacy:
            raise ConfigError("ENVIRONMENT and legacy ENV disagree")
        value = canonical
        logger.warning(
            "Legacy ENV is deprecated; remove it after migration to ENVIRONMENT"
        )
    elif canonical_raw:
        value = _normalize_environment(canonical_raw)
    elif legacy_raw:
        value = _normalize_environment(legacy_raw)
        logger.warning("Legacy ENV is deprecated; configure ENVIRONMENT instead")
    else:
        raise ConfigError(
            "ENVIRONMENT must explicitly identify the runtime environment"
        )
    try:
        return RuntimeEnvironment(value)
    except ValueError as exc:
        raise ConfigError("Unsupported ENVIRONMENT value") from exc


def runtime_environment() -> str:
    return get_runtime_environment().value


def get_break_glass_mfa_max_age_seconds() -> int:
    raw = os.getenv("BREAK_GLASS_MFA_MAX_AGE_SECONDS", "600")
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError("BREAK_GLASS_MFA_MAX_AGE_SECONDS must be an integer") from exc
    if not 60 <= value <= 1800:
        raise ConfigError("BREAK_GLASS_MFA_MAX_AGE_SECONDS must be between 60 and 1800")
    return value


def get_document_extraction_config() -> DocumentExtractionConfig:
    """Validate the explicitly selected extraction provider, fail closed."""

    environment = runtime_environment()
    if not environment:
        raise ConfigError(
            "ENVIRONMENT (or ENV) must explicitly identify the runtime environment"
        )
    provider = _require_env("DOCUMENT_EXTRACTION_PROVIDER").strip().lower()
    if provider not in {"remote", "demo", "aws_textract", "azure_document_intelligence"}:
        raise ConfigError(
            "Unsupported DOCUMENT_EXTRACTION_PROVIDER"
        )

    async_raw = (
        os.getenv("DOCUMENT_AI_ASYNC_MULTIPAGE_ENABLED", "false").strip().lower()
    )
    if async_raw in {"1", "true", "yes", "on"}:
        async_multipage_enabled = True
    elif async_raw in {"0", "false", "no", "off"}:
        async_multipage_enabled = False
    else:
        raise ConfigError("DOCUMENT_AI_ASYNC_MULTIPAGE_ENABLED must be a boolean")
    try:
        reconciliation_max_attempts = int(
            os.getenv("DOCUMENT_AI_RECONCILIATION_MAX_ATTEMPTS", "3")
        )
        reconciliation_window_seconds = int(
            os.getenv("DOCUMENT_AI_RECONCILIATION_WINDOW_SECONDS", "900")
        )
        reconciliation_batch_size = int(
            os.getenv("DOCUMENT_AI_RECONCILIATION_BATCH_SIZE", "25")
        )
        reconciliation_interval_seconds = int(
            os.getenv("DOCUMENT_AI_RECONCILIATION_INTERVAL_SECONDS", "2")
        )
    except ValueError as exc:
        raise ConfigError(
            "Document AI reconciliation configuration is invalid"
        ) from exc
    if not 1 <= reconciliation_max_attempts <= 5:
        raise ConfigError(
            "DOCUMENT_AI_RECONCILIATION_MAX_ATTEMPTS must be between 1 and 5"
        )
    if not 60 <= reconciliation_window_seconds <= 86400:
        raise ConfigError(
            "DOCUMENT_AI_RECONCILIATION_WINDOW_SECONDS must be between 60 and 86400"
        )
    if not 1 <= reconciliation_batch_size <= 100:
        raise ConfigError(
            "DOCUMENT_AI_RECONCILIATION_BATCH_SIZE must be between 1 and 100"
        )
    if not 1 <= reconciliation_interval_seconds <= 60:
        raise ConfigError(
            "DOCUMENT_AI_RECONCILIATION_INTERVAL_SECONDS must be between 1 and 60"
        )
    if provider == "demo":
        if environment not in _SAFE_DEMO_ENVIRONMENTS:
            raise ConfigError(
                f"Demo document extraction is forbidden in environment '{environment}'"
            )
        return DocumentExtractionConfig(
            provider=provider,
            environment=environment,
            async_multipage_enabled=async_multipage_enabled,
            reconciliation_max_attempts=reconciliation_max_attempts,
            reconciliation_window_seconds=reconciliation_window_seconds,
            reconciliation_batch_size=reconciliation_batch_size,
            reconciliation_interval_seconds=reconciliation_interval_seconds,
        )

    try:
        timeout_seconds = float(os.getenv("DOCUMENT_AI_TIMEOUT_SECONDS", "30"))
        legacy_max_attempts = os.getenv("DOCUMENT_AI_MAX_ATTEMPTS")
        provider_max_attempts = int(
            os.getenv("DOCUMENT_AI_PROVIDER_MAX_ATTEMPTS", legacy_max_attempts or "3")
        )
        job_max_attempts = int(
            os.getenv("DOCUMENT_AI_JOB_MAX_ATTEMPTS", legacy_max_attempts or "3")
        )
    except ValueError as exc:
        raise ConfigError(
            "Document extraction timeout/retry configuration is invalid"
        ) from exc
    if timeout_seconds <= 0 or not (
        1 <= provider_max_attempts <= 5 and 1 <= job_max_attempts <= 5
    ):
        raise ConfigError(
            "Document extraction timeout must be positive and retry budgets must be 1..5"
        )
    if legacy_max_attempts is not None and (
        os.getenv("DOCUMENT_AI_PROVIDER_MAX_ATTEMPTS") is None
        or os.getenv("DOCUMENT_AI_JOB_MAX_ATTEMPTS") is None
    ):
        logger.warning(
            "DOCUMENT_AI_MAX_ATTEMPTS is deprecated; configure separate provider and job retry budgets"
        )
    if provider == "azure_document_intelligence":
        if not allows_azure_provider_environment(environment):
            raise ConfigError("Azure extraction is not qualified for this environment")
        if os.getenv("AZURE_DOCUMENT_AI_SYNTHETIC_ONLY") != "YES":
            raise ConfigError("Azure extraction requires synthetic-only opt-in")
        if async_multipage_enabled:
            raise ConfigError("Azure extraction does not support async multipage jobs")
        endpoint = _require_env("AZURE_DOCUMENT_AI_ENDPOINT")
        client_id = _require_env("AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID")
        if not re.fullmatch(
            r"https://nexa-demo-[a-z0-9-]+\.cognitiveservices\.azure\.com",
            endpoint,
        ):
            raise ConfigError("A dedicated Azure Document Intelligence endpoint is required")
        if not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            client_id,
        ):
            raise ConfigError("Explicit Azure extraction managed identity UUID required")
        if timeout_seconds > 120:
            raise ConfigError("Azure extraction timeout must be at most 120 seconds")
        return DocumentExtractionConfig(
            provider=provider,
            environment=environment,
            azure_endpoint=endpoint,
            azure_identity_client_id=client_id,
            timeout_seconds=timeout_seconds,
            provider_max_attempts=1,
            job_max_attempts=job_max_attempts,
        )
    if provider == "aws_textract":
        aws_region = os.getenv("DOCUMENT_AI_AWS_REGION", "ap-south-1").strip()
        if not aws_region:
            raise ConfigError("DOCUMENT_AI_AWS_REGION must not be empty")
        return DocumentExtractionConfig(
            provider=provider,
            environment=environment,
            aws_region=aws_region,
            timeout_seconds=timeout_seconds,
            provider_max_attempts=provider_max_attempts,
            job_max_attempts=job_max_attempts,
            async_multipage_enabled=async_multipage_enabled,
            reconciliation_max_attempts=reconciliation_max_attempts,
            reconciliation_window_seconds=reconciliation_window_seconds,
            reconciliation_batch_size=reconciliation_batch_size,
            reconciliation_interval_seconds=reconciliation_interval_seconds,
        )

    api_url = _require_env("DOCUMENT_AI_API_URL").strip()
    api_key = _require_env("DOCUMENT_AI_API_KEY").strip()
    if environment in _PRODUCTION_LIKE_ENVIRONMENTS and not api_url.lower().startswith(
        "https://"
    ):
        raise ConfigError(
            "DOCUMENT_AI_API_URL must use HTTPS in production-like environments"
        )
    return DocumentExtractionConfig(
        provider=provider,
        environment=environment,
        api_url=api_url,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
        provider_max_attempts=provider_max_attempts,
        job_max_attempts=job_max_attempts,
        async_multipage_enabled=async_multipage_enabled,
        reconciliation_max_attempts=reconciliation_max_attempts,
        reconciliation_window_seconds=reconciliation_window_seconds,
        reconciliation_batch_size=reconciliation_batch_size,
        reconciliation_interval_seconds=reconciliation_interval_seconds,
    )


def get_document_storage_config() -> DocumentStorageConfig:
    environment = runtime_environment()
    if not environment:
        raise ConfigError(
            "ENVIRONMENT (or ENV) must explicitly identify the runtime environment"
        )
    provider = _require_env("DOCUMENT_STORAGE_PROVIDER").strip().lower()
    if provider == "local":
        if environment not in _SAFE_DEMO_ENVIRONMENTS:
            raise ConfigError(
                f"Local document storage is forbidden in environment '{environment}'"
            )
        root = Path(_require_env("DOCUMENT_STORAGE_LOCAL_ROOT")).expanduser().resolve()
        key = _require_env("DOCUMENT_STORAGE_ENCRYPTION_KEY")
        return DocumentStorageConfig(
            provider=provider,
            environment=environment,
            local_root=root,
            encryption_key=key,
        )
    if provider == "s3":
        return DocumentStorageConfig(
            provider=provider,
            environment=environment,
            encryption_key=_require_env("DOCUMENT_STORAGE_ENCRYPTION_KEY"),
            s3_bucket=_require_env("DOCUMENT_STORAGE_S3_BUCKET"),
            s3_region=_require_env("DOCUMENT_STORAGE_S3_REGION"),
            s3_kms_key_id=_require_env("DOCUMENT_STORAGE_S3_KMS_KEY_ID"),
        )
    if provider == "azure_blob":
        # Hosted staging also requires a dependency-checked application scope.
        if not allows_azure_provider_environment(environment):
            raise ConfigError("Azure document storage is not qualified for this environment")
        if os.getenv("DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY") != "YES":
            raise ConfigError("Azure document storage requires explicit synthetic-only opt-in")
        account = _require_env("DOCUMENT_STORAGE_AZURE_ACCOUNT")
        container = _require_env("DOCUMENT_STORAGE_AZURE_CONTAINER")
        if not re.fullmatch(r"[a-z0-9]{3,24}", account):
            raise ConfigError("Invalid Azure storage account name")
        if not re.fullmatch(r"nexa-demo-[a-z0-9]+(?:-[a-z0-9]+)*", container) or len(container) > 63:
            raise ConfigError("Use a dedicated nexa-demo- Azure container")
        return DocumentStorageConfig(
            provider=provider,
            environment=environment,
            encryption_key=_require_env("DOCUMENT_STORAGE_ENCRYPTION_KEY"),
            azure_account=account,
            azure_container=container,
            azure_managed_identity_client_id=os.getenv(
                "DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID"
            ) or None,
        )
    raise ConfigError("DOCUMENT_STORAGE_PROVIDER must be 'local', 's3' or 'azure_blob'")


def get_supabase_config() -> SupabaseConfig:
    """Load Supabase connection info from environment.

    Expected variables:
    - SUPABASE_URL
    - SUPABASE_KEY
    """

    return SupabaseConfig(
        url=_require_env("SUPABASE_URL"),
        key=_require_env("SUPABASE_KEY"),
    )


def get_redis_config() -> RedisConfig:
    """Load Upstash Redis URL from environment.

    Expected variables:
    - UPSTASH_REDIS_URL
    """

    return RedisConfig(url=_require_env("UPSTASH_REDIS_URL"))


def get_otp_rate_limit_config() -> OtpRateLimitConfig:
    """Load the independent secret used to pseudonymize OTP limiter keys."""

    secret = _require_env("OTP_RATE_LIMIT_HMAC_SECRET")
    if len(secret.encode("utf-8")) < 32:
        raise ConfigError("OTP_RATE_LIMIT_HMAC_SECRET must be at least 32 bytes")
    return OtpRateLimitConfig(hmac_secret=secret)


def get_provider_registration_config() -> ProviderRegistrationConfig:
    """Load the independent secret for provider-registration idempotency.

    The registration request contains a password.  Its durable idempotency
    fingerprint must therefore use a domain-separated server-side HMAC rather
    than retaining a plain SHA-256 password digest in PostgreSQL.
    """

    secret = _require_env("PROVIDER_REGISTRATION_IDEMPOTENCY_HMAC_SECRET")
    if len(secret.encode("utf-8")) < 32:
        raise ConfigError(
            "PROVIDER_REGISTRATION_IDEMPOTENCY_HMAC_SECRET must be at least 32 bytes"
        )
    return ProviderRegistrationConfig(idempotency_hmac_secret=secret)


def get_provider_contact_assurance_config() -> ProviderContactAssuranceConfig:
    """Load the secret that binds provider contact-verification challenges.

    Both the destination binding and verifier are HMACed because an email
    address, telephone number, or short verifier must never be recoverable
    from a database row or mutation-idempotency fingerprint.
    """

    secret = _require_env("PROVIDER_CONTACT_ASSURANCE_HMAC_SECRET")
    if len(secret.encode("utf-8")) < 32:
        raise ConfigError(
            "PROVIDER_CONTACT_ASSURANCE_HMAC_SECRET must be at least 32 bytes"
        )
    return ProviderContactAssuranceConfig(hmac_secret=secret)


def get_patient_grant_reference_config() -> PatientGrantReferenceConfig:
    """Load the independent secret for opaque patient grant references.

    This key is used to derive deterministic HMAC tokens for patient-facing
    grant references (gref_v2_...) without exposing database primary keys or
    internal identifiers to clients.
    """

    secret = _require_env("PATIENT_GRANT_REFERENCE_HMAC_SECRET")
    if len(secret.encode("utf-8")) < 32:
        raise ConfigError(
            "PATIENT_GRANT_REFERENCE_HMAC_SECRET must be at least 32 bytes"
        )
    return PatientGrantReferenceConfig(hmac_secret=secret)


def get_handshake_config() -> HandshakeConfig:
    """Load the server-side HMAC pepper used to verify biometric bindings
    (see app/services/biometric_registry.py).

    Expected variable:
    - HANDSHAKE_PEPPER_SECRET

    This value must never be derivable from nfc_uid or bio_seed, and must
    never be written to the database -- only held in environment/secrets
    config. Rotating it invalidates every existing biometric binding,
    since old verifiers can no longer be recomputed and matched -- treat
    rotation as a full re-enrollment event, not a routine secret rotation.
    """

    return HandshakeConfig(pepper_secret=_require_env("HANDSHAKE_PEPPER_SECRET"))


def get_clinic_config() -> ClinicConfig:
    """Load the legacy shared facility-level credential (Phase 0).

    Deprecated: provider routes now authenticate individual clinicians via
    ``get_provider_context`` and ``provider_credential``. Retained only for
    scripts that have not yet migrated.

    Expected variable:
    - CLINIC_API_KEY
    """

    return ClinicConfig(api_key=_require_env("CLINIC_API_KEY"))


@dataclass(frozen=True)
class KMSConfig:
    kek_root_secret: str | None
    encryption_backend: str = "local"
    kms_key_id: str | None = None
    aws_region: str | None = None
    azure_key_id: str | None = None
    azure_identity_client_id: str | None = None


def get_kms_config() -> KMSConfig:
    """Load configuration for the Key Management System (KMS).

    Expected variables:
    - KEK_ROOT_SECRET — root secret used to derive the Key Encryption Key (KEK)
    - ENCRYPTION_BACKEND — optional 'local' (default) or 'kms'
    """
    backend = os.getenv("ENCRYPTION_BACKEND", "local").strip().lower()
    root_secret = os.getenv("KEK_ROOT_SECRET")
    if backend == "azure_key_vault":
        if not allows_azure_provider_environment(runtime_environment()):
            raise ConfigError("Azure Key Vault wrapping is not qualified for this environment")
        if os.getenv("AZURE_KMS_SYNTHETIC_ONLY") != "YES":
            raise ConfigError("Azure Key Vault wrapping requires synthetic-only opt-in")
        key_id = _require_env("AZURE_DEK_KEY_ID")
        client_id = _require_env("AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID")
        if not re.fullmatch(
            r"https://nexa-demo-[a-z0-9-]{1,14}\.vault\.azure\.net/keys/nexa-demo-dek/[0-9a-f]{32}",
            key_id,
        ) or len(key_id) > 128:
            raise ConfigError("A dedicated version-pinned Azure DEK wrapping key is required")
        if not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            client_id,
        ):
            raise ConfigError("Explicit Azure KMS managed identity UUID required")
        return KMSConfig(
            kek_root_secret=root_secret,
            encryption_backend=backend,
            azure_key_id=key_id,
            azure_identity_client_id=client_id,
        )
    if backend == "local" and not root_secret:
        raise ConfigError("Missing required environment variable: KEK_ROOT_SECRET")
    key_id = os.getenv("KMS_KEY_ID")
    region = os.getenv("AWS_REGION")
    if backend == "kms" and (not key_id or not region):
        raise ConfigError("ENCRYPTION_BACKEND=kms requires KMS_KEY_ID and AWS_REGION")
    return KMSConfig(
        kek_root_secret=root_secret,
        encryption_backend=backend,
        kms_key_id=key_id,
        aws_region=region,
    )


def get_database_config() -> DatabaseConfig:
    """Load async Postgres connection settings for the provider layer.

    Expected variables:
    - DATABASE_URL — async SQLAlchemy URL, e.g.
      ``postgresql+asyncpg://user:pass@host:5432/nexa_care``
    - DATABASE_ECHO_SQL — optional ``true`` to log SQL statements
    - DATABASE_SSL_CA_PATH — optional path to Amazon RDS CA bundle PEM
    """

    echo_raw = os.getenv("DATABASE_ECHO_SQL", "false").strip().lower()
    ca_raw = os.getenv("DATABASE_SSL_CA_PATH", "").strip()
    ca_path = Path(ca_raw).expanduser().resolve() if ca_raw else None
    return DatabaseConfig(
        url=_require_env("DATABASE_URL"),
        echo_sql=echo_raw in {"1", "true", "yes", "on"},
        ssl_ca_path=ca_path,
    )


# ---------------------------------------------------------------------------
# Patient legal document configuration
# ---------------------------------------------------------------------------

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9-]{1,63}$")


def _is_valid_legal_url(value: str) -> bool:
    """Validate a configured legal-document URL without network access."""
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    try:
        parsed = urlparse(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        # Accessing ``port`` rejects malformed and out-of-range numeric ports.
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False

    host_port = parsed.netloc.rsplit("@", 1)[-1]
    if host_port.endswith(":"):
        return False

    hostname = parsed.hostname
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass

    if len(hostname) > 253 or hostname.endswith("."):
        return False
    labels = hostname.split(".")
    return bool(labels) and all(
        _DNS_LABEL_RE.fullmatch(label)
        and not label.startswith("-")
        and not label.endswith("-")
        for label in labels
    )


@dataclass(frozen=True)
class PatientLegalDocumentConfig:
    """Server-owned legal document version/digest/URL configuration.

    Validated at call time by ``get_patient_legal_config()`` so that
    invalid legal configuration fails closed for legal endpoints only
    without crashing unrelated Nexa backend startup.
    """

    terms_version: str
    terms_sha256: str
    terms_url: str
    privacy_version: str
    privacy_sha256: str
    privacy_url: str


def get_patient_legal_config() -> PatientLegalDocumentConfig:
    """Load and validate patient legal document configuration.

    Required environment variables:
    - PATIENT_TERMS_VERSION, PATIENT_TERMS_SHA256, PATIENT_TERMS_URL
    - PATIENT_PRIVACY_VERSION, PATIENT_PRIVACY_SHA256, PATIENT_PRIVACY_URL

    Raises ``ConfigError`` if any value is missing or malformed.
    """
    terms_version = _require_env("PATIENT_TERMS_VERSION")
    terms_sha256 = _require_env("PATIENT_TERMS_SHA256")
    terms_url = _require_env("PATIENT_TERMS_URL")
    privacy_version = _require_env("PATIENT_PRIVACY_VERSION")
    privacy_sha256 = _require_env("PATIENT_PRIVACY_SHA256")
    privacy_url = _require_env("PATIENT_PRIVACY_URL")

    if not _SHA256_HEX_RE.match(terms_sha256):
        raise ConfigError(
            "PATIENT_TERMS_SHA256 must be exactly 64 lowercase hex characters."
        )
    if not _SHA256_HEX_RE.match(privacy_sha256):
        raise ConfigError(
            "PATIENT_PRIVACY_SHA256 must be exactly 64 lowercase hex characters."
        )
    for label, url_val in [
        ("PATIENT_TERMS_URL", terms_url),
        ("PATIENT_PRIVACY_URL", privacy_url),
    ]:
        if not _is_valid_legal_url(url_val):
            raise ConfigError(f"{label} must be an HTTP or HTTPS URL.")

    return PatientLegalDocumentConfig(
        terms_version=terms_version,
        terms_sha256=terms_sha256,
        terms_url=terms_url,
        privacy_version=privacy_version,
        privacy_sha256=privacy_sha256,
        privacy_url=privacy_url,
    )
