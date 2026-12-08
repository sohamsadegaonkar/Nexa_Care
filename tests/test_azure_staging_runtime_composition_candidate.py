"""Offline tests for preflight composition; service effects use only doubles."""

import asyncio
from dataclasses import replace
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.services import azure_key_vault_envelope as wrapping

from scripts import azure_staging_runtime_composition_candidate as composition
from tests.test_azure_staging_startup_configuration_candidate import azure_config


PIN = composition.CatalogArtifactPin(UUID("efabcdef-0123-4567-89ab-cdefabcdef01"), "a" * 64)


def _observe(operation):
    async def probe(target):
        return composition.AzureProviderEvidence(operation, target)

    return AsyncMock(side_effect=probe)


@pytest.fixture
def bound():
    return composition.AzureStagingProviderProbes(
        blob_round_trip=_observe(composition.AzureProbeOperation.BLOB_ENCRYPTED_ROUND_TRIP),
        key_vault_wrap_unwrap=_observe(composition.AzureProbeOperation.KEY_VAULT_WRAP_UNWRAP),
        ocr_synthetic_extraction=_observe(composition.AzureProbeOperation.OCR_SYNTHETIC_EXTRACTION),
        catalog_artifact_signature=_observe(composition.AzureProbeOperation.CATALOG_ARTIFACT_SIGNATURE),
    )


@pytest.fixture(autouse=True)
def services(monkeypatch):
    engine = Mock(dispose=AsyncMock())
    cache = Mock(aclose=AsyncMock())
    pool = Mock(return_value=engine)
    redis = Mock(return_value=cache)
    pg_probe = AsyncMock(return_value="20261120_document_access")
    redis_probe = AsyncMock()
    scanner = AsyncMock(return_value=("configured", "ready"))
    metadata = AsyncMock()
    monkeypatch.setattr(composition, "create_async_engine", pool)
    monkeypatch.setattr(composition.Redis, "from_url", redis)
    monkeypatch.setattr(composition, "verify_database_runtime", pg_probe)
    monkeypatch.setattr(composition, "verify_redis_runtime", redis_probe)
    monkeypatch.setattr(composition, "patient_source_scanner_health", scanner)
    monkeypatch.setattr(composition, "check_azure_staging_catalog_metadata", metadata)
    return Mock(
        engine=engine, cache=cache, pool=pool, redis=redis,
        pg_probe=pg_probe, redis_probe=redis_probe, scanner=scanner, metadata=metadata,
    )


@pytest.mark.asyncio
async def test_missing_probes_pin_and_sync_probe_refuse_all_service_calls(services, bound):
    bogus_callback = Mock()
    with pytest.raises(composition.RuntimePreflightError) as rejected:
        await composition.check_azure_staging_runtime_composition(
            azure_config(), probes=composition.AzureStagingProviderProbes(blob_round_trip=bogus_callback)
        )
    assert rejected.value.code == "AZURE_STAGING_PROBE_BINDINGS_INCOMPLETE"
    assert rejected.value.issues == (
        "AZURE_BLOB_ENCRYPTED_ROUND_TRIP_PROBE_REQUIRED",
        "AZURE_OCR_SYNTHETIC_EXTRACTION_PROBE_REQUIRED",
        "AZURE_CATALOG_ARTIFACT_SIGNATURE_PROBE_REQUIRED",
        "AZURE_CATALOG_ARTIFACT_PIN_REQUIRED",
    )
    invalid = replace(PIN, manifest_sha256="not-a-digest-sensitive-detail")
    with pytest.raises(composition.RuntimePreflightError) as invalid_pin:
        await composition.check_azure_staging_runtime_composition(azure_config(), probes=bound, catalog=invalid)
    assert invalid_pin.value.issues == ("AZURE_CATALOG_ARTIFACT_PIN_REQUIRED",)
    assert "sensitive-detail" not in repr(invalid_pin.value)
    bogus_callback.assert_not_called()
    services.pool.assert_not_called()
    services.redis.assert_not_called()
    services.scanner.assert_not_awaited()
    services.metadata.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    {"ENVIRONMENT": "production"},
    {"NEXA_AZURE_STAGING_PROFILE": "hybrid"},
    {"AZURE_KMS_SYNTHETIC_ONLY": "NO"},
    {"AWS_SESSION_TOKEN": "sensitive-aws-session-example"},
    {"DATABASE_URL": "postgresql+asyncpg://nexa_api_runtime:test@127.0.0.1/nexacare_staging"},
])
async def test_never_reaches_provider_when_static_guards_refuse_scope(invalid, bound, services):
    with pytest.raises(composition.RuntimePreflightError) as rejected:
        await composition.check_azure_staging_runtime_composition(azure_config() | invalid, probes=bound, catalog=PIN)
    assert rejected.value.code == "AZURE_STAGING_STATIC_CONFIGURATION_INVALID"
    assert "sensitive-aws-session-example" not in repr(rejected.value.issues)
    services.pool.assert_not_called()
    bound.blob_round_trip.assert_not_awaited()


@pytest.mark.asyncio
async def test_checks_bound_targets_and_uses_strict_connections_from_snapshot(services, bound):
    settings = azure_config()
    database_url = settings["DATABASE_URL"]
    redis_url = settings["UPSTASH_REDIS_URL"]
    scanner_result = ("configured", "ready")

    async def scanner(snapshot):
        with pytest.raises(TypeError):
            snapshot["ENVIRONMENT"] = "production"
        settings["DOCUMENT_STORAGE_AZURE_ACCOUNT"] = "unexpectedoutermutatedvalue"
        return scanner_result

    services.scanner.side_effect = scanner
    report = await composition.check_azure_staging_runtime_composition(settings, probes=bound, catalog=PIN)
    assert report.migration_head == "20261120_document_access"
    assert report.observed_checks == (
        "configuration", "postgres_schema", "redis", "clamd", "catalog_key_metadata",
        "blob_encrypted_round_trip", "key_vault_wrap_unwrap", "ocr_synthetic_extraction",
        "catalog_artifact_signature",
    )
    assert not hasattr(report, "production_like")
    assert database_url not in repr(report)
    assert redis_url not in repr(report)

    assert services.pool.call_args.args == (database_url,)
    db_tls = services.pool.call_args.kwargs["connect_args"]["ssl"]
    assert db_tls.check_hostname and db_tls.verify_mode == ssl.CERT_REQUIRED
    services.redis.assert_called_once_with(
        redis_url, decode_responses=True, ssl_cert_reqs="required",
        socket_connect_timeout=5, socket_timeout=10,
    )
    services.pg_probe.assert_awaited_once_with(services.engine)
    services.redis_probe.assert_awaited_once_with(services.cache)
    services.engine.dispose.assert_awaited_once()
    services.cache.aclose.assert_awaited_once()
    services.metadata.assert_awaited_once()

    blob = bound.blob_round_trip.await_args.args[0]
    assert blob.endpoint == "https://nexafixture.blob.core.windows.net"
    assert blob.container == "nexa-demo-fixture"
    assert blob.identity_client_id == settings["DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID"]
    wrapped = bound.key_vault_wrap_unwrap.await_args.args[0]
    assert wrapped.endpoint == settings["AZURE_DEK_KEY_ID"]
    ocr = bound.ocr_synthetic_extraction.await_args.args[0]
    assert ocr.endpoint == settings["AZURE_DOCUMENT_AI_ENDPOINT"]
    catalog = bound.catalog_artifact_signature.await_args.args[0]
    assert catalog.endpoint == settings["AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID"]
    assert catalog.identity_client_id == settings["AZURE_CATALOG_VERIFY_IDENTITY_CLIENT_ID"]
    assert catalog.catalog_artifact == PIN
    assert catalog.endpoint not in repr(catalog)
    assert catalog.identity_client_id not in repr(catalog)
    assert PIN.manifest_sha256 not in repr(PIN)


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "code", "closer"), [
    ("pg_probe", "AZURE_STAGING_POSTGRES_UNVERIFIED", "engine"),
    ("redis_probe", "AZURE_STAGING_REDIS_UNVERIFIED", "cache"),
    ("metadata", "AZURE_STAGING_CATALOG_KEY_METADATA_UNVERIFIED", None),
])
async def test_failed_dependency_does_not_run_any_azure_operation(services, bound, field, code, closer):
    getattr(services, field).side_effect = ValueError("redact-runtime-url-and-provider-token")
    with pytest.raises(composition.RuntimePreflightError) as rejected:
        await composition.check_azure_staging_runtime_composition(azure_config(), probes=bound, catalog=PIN)
    assert rejected.value.code == code
    assert rejected.value.__cause__ is None
    assert "redact-runtime-url" not in str(rejected.value)
    if closer == "engine":
        services.engine.dispose.assert_awaited_once()
        services.redis.assert_not_called()
    if closer == "cache":
        services.cache.aclose.assert_awaited_once()
        services.scanner.assert_not_awaited()
    bound.blob_round_trip.assert_not_awaited()


@pytest.mark.asyncio
async def test_scanner_state_not_ready_blocks_even_if_metadata_could_succeed(services, bound, monkeypatch):
    monkeypatch.setattr(composition, "_SCANNER_STARTUP_TIMEOUT_SECONDS", 0.01, raising=False)
    services.scanner.return_value = ("configured", "unavailable")
    with pytest.raises(composition.RuntimePreflightError, match="^AZURE_STAGING_SCANNER_UNVERIFIED$"):
        await composition.check_azure_staging_runtime_composition(azure_config(), probes=bound, catalog=PIN)
    services.metadata.assert_not_awaited()
    bound.blob_round_trip.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["false", "wrong-operation", "wrong-target", "wrong-identity", "wrong-pin"])
async def test_provider_cannot_substitute_weak_or_wrong_evidence(services, bound, failure):
    async def evidence(target):
        operation = composition.AzureProbeOperation.CATALOG_ARTIFACT_SIGNATURE
        if failure == "false":
            return True
        if failure == "wrong-operation":
            operation = composition.AzureProbeOperation.KEY_VAULT_WRAP_UNWRAP
        if failure == "wrong-target":
            target = replace(target, endpoint="wrong-target-not-in-output")
        if failure == "wrong-identity":
            target = replace(target, identity_client_id="9c3ab776-aef8-4d9a-828d-ef0123456789")
        if failure == "wrong-pin":
            target = replace(target, catalog_artifact=replace(PIN, manifest_sha256="b" * 64))
        return composition.AzureProviderEvidence(operation, target)

    with pytest.raises(composition.RuntimePreflightError, match="^AZURE_CATALOG_ARTIFACT_SIGNATURE_UNVERIFIED$"):
        await composition.check_azure_staging_runtime_composition(
            azure_config(), probes=replace(bound, catalog_artifact_signature=evidence), catalog=PIN,
        )
    services.metadata.assert_awaited_once()


@pytest.mark.asyncio
async def test_timed_out_callback_cancels_and_does_not_fall_through(monkeypatch, bound):
    finalized = asyncio.Event()

    async def hang(_target):
        try:
            await asyncio.Event().wait()
        finally:
            finalized.set()

    settings = azure_config()
    original_step = composition._step

    async def short_timeout(code, action, *, timeout_seconds):
        if code == "AZURE_OCR_SYNTHETIC_EXTRACTION_UNVERIFIED":
            timeout_seconds = 0.001
        return await original_step(code, action, timeout_seconds=timeout_seconds)

    # Keep the other checks strict; shorten only the known bounded path being exercised.
    async def invoke(code, action, **kwargs):
        return await short_timeout(code, action, timeout_seconds=kwargs.get("timeout_seconds", 35))

    monkeypatch.setattr(composition, "_step", invoke)
    with pytest.raises(composition.RuntimePreflightError, match="^AZURE_OCR_SYNTHETIC_EXTRACTION_UNVERIFIED$"):
        await composition.check_azure_staging_runtime_composition(
            settings, probes=replace(bound, ocr_synthetic_extraction=hang), catalog=PIN,
        )
    assert finalized.is_set()
    bound.catalog_artifact_signature.assert_not_awaited()


@pytest.mark.asyncio
async def test_external_cancellation_propagates_instead_of_generating_report(bound):
    started = asyncio.Event()

    async def hang(_target):
        started.set()
        await asyncio.Event().wait()

    check = asyncio.create_task(composition.check_azure_staging_runtime_composition(
        azure_config(), probes=replace(bound, blob_round_trip=hang), catalog=PIN,
    ))
    await asyncio.wait_for(started.wait(), timeout=2)
    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check
    bound.key_vault_wrap_unwrap.assert_not_awaited()


@pytest.mark.asyncio
async def test_zero_identity_is_not_a_real_binding(bound, services):
    with pytest.raises(composition.RuntimePreflightError, match="^AZURE_STAGING_PROBE_IDENTITY_INVALID$"):
        await composition.check_azure_staging_runtime_composition(
            azure_config() | {"AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID": str(UUID(int=0))},
            probes=bound, catalog=PIN,
        )
    services.pool.assert_not_called()
    bound.ocr_synthetic_extraction.assert_not_awaited()


@pytest.fixture
def wrapping_sdk(monkeypatch):
    """Exercise real RSA-OAEP-256 locally behind the exact runtime SDK interface."""
    env = azure_config()
    key_id = env["AZURE_DEK_KEY_ID"]
    identity = env["AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID"]
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    oaep = padding.OAEP(
        mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None,
    )
    trace = SimpleNamespace(actions=[], fault=None)

    class Credential:
        def __init__(self, **options):
            assert options == {"client_id": identity, "retry_total": 0, "connection_timeout": 3, "read_timeout": 5}
            trace.actions.append("credential")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            trace.actions.append("credential-close")

    class Client:
        def __init__(self, selected_key, **options):
            assert selected_key == key_id
            assert isinstance(options.pop("credential"), Credential)
            assert options == {
                "retry_total": 0, "connection_timeout": 3,
                "read_timeout": 5, "logging_enable": False,
            }
            trace.actions.append("client")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            trace.actions.append("client-close")

        def wrap_key(self, algorithm, challenge, **options):
            assert algorithm == "RSA-OAEP-256"
            assert options == {"logging_enable": False}
            assert type(challenge) is bytes and len(challenge) == 64
            trace.actions.append("wrap")
            if trace.fault == "provider-error":
                raise ValueError("sensitive-provider-error")
            if trace.fault == "short-wrap":
                return SimpleNamespace(key_id=key_id, encrypted_key=b"not-rsa-ciphertext")
            wrapped = private_key.public_key().encrypt(challenge, oaep)
            if trace.fault == "wrong-wrap-key":
                return SimpleNamespace(key_id=key_id[:-1] + "b", encrypted_key=wrapped)
            return SimpleNamespace(key_id=key_id, encrypted_key=wrapped)

        def unwrap_key(self, algorithm, ciphertext, **options):
            assert algorithm == "RSA-OAEP-256"
            assert options == {"logging_enable": False}
            trace.actions.append("unwrap")
            original = private_key.decrypt(ciphertext, oaep)
            if trace.fault == "wrong-unwrap-key":
                return SimpleNamespace(key_id=key_id[:-1] + "b", key=original)
            if trace.fault == "wrong-bytes":
                original += b"wrong"
            return SimpleNamespace(key_id=key_id, key=original)

    def load(module):
        if module == "azure.identity":
            return SimpleNamespace(ManagedIdentityCredential=Credential)
        assert module == "azure.keyvault.keys.crypto"
        return SimpleNamespace(CryptographyClient=Client)

    monkeypatch.setattr(wrapping, "import_module", load)
    return trace


@pytest.mark.asyncio
async def test_builtin_azure_wrapping_reuses_runtime_sdk_under_exact_staging_pin(bound, wrapping_sdk):
    report = await composition.check_azure_staging_runtime_composition(
        azure_config(), probes=replace(bound, key_vault_wrap_unwrap=None), catalog=PIN,
    )
    assert "key_vault_wrap_unwrap" in report.observed_checks
    assert wrapping_sdk.actions == [
        "credential", "client", "wrap", "client-close", "credential-close",
        "credential", "client", "unwrap", "client-close", "credential-close",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "wrong-wrap-key", "wrong-unwrap-key", "short-wrap", "wrong-bytes", "provider-error",
])
async def test_builtin_azure_wrapping_stops_on_wrong_key_malformed_or_corrupted_round_trip(bound, wrapping_sdk, fault):
    wrapping_sdk.fault = fault
    with pytest.raises(composition.RuntimePreflightError, match="^AZURE_KEY_VAULT_WRAP_UNWRAP_UNVERIFIED$") as error:
        await composition.check_azure_staging_runtime_composition(
            azure_config(), probes=replace(bound, key_vault_wrap_unwrap=None), catalog=PIN,
        )
    assert "sensitive-provider-error" not in str(error.value)
    assert "wrap" in wrapping_sdk.actions
    assert ("unwrap" in wrapping_sdk.actions) == (fault in {"wrong-unwrap-key", "wrong-bytes"})
    assert wrapping_sdk.actions[-2:] == ["client-close", "credential-close"]
    bound.ocr_synthetic_extraction.assert_not_awaited()


@pytest.mark.asyncio
async def test_wrapping_binding_is_not_invoked_when_other_required_provider_is_missing(bound, wrapping_sdk):
    with pytest.raises(composition.RuntimePreflightError) as refused:
        await composition.check_azure_staging_runtime_composition(
            azure_config(),
            probes=replace(bound, key_vault_wrap_unwrap=None, catalog_artifact_signature=None),
            catalog=PIN,
        )
    assert refused.value.issues == ("AZURE_CATALOG_ARTIFACT_SIGNATURE_PROBE_REQUIRED",)
    assert not wrapping_sdk.actions
    bound.blob_round_trip.assert_not_awaited()


async def test_scanner_can_become_ready_during_cold_start(services, bound, monkeypatch):
    monkeypatch.setattr(composition, "_SCANNER_STARTUP_RETRY_SECONDS", 0, raising=False)
    services.scanner.side_effect = [("configured", "unavailable"), ("configured", "ready")]
    report = await composition.check_azure_staging_runtime_composition(azure_config(), probes=bound, catalog=PIN)
    assert "clamd" in report.observed_checks
    assert services.scanner.await_count == 2
    services.metadata.assert_awaited_once()


async def test_unconfigured_scanner_fails_without_retry_or_provider_io(services, bound):
    services.scanner.side_effect = [("unavailable", "unavailable"), ("configured", "ready")]
    with pytest.raises(composition.RuntimePreflightError, match="^AZURE_STAGING_SCANNER_UNVERIFIED$"):
        await composition.check_azure_staging_runtime_composition(azure_config(), probes=bound, catalog=PIN)
    services.scanner.assert_awaited_once()
    services.metadata.assert_not_awaited()
    bound.blob_round_trip.assert_not_awaited()


async def test_scanner_probe_deadline_cancels_hung_health_check(services, bound, monkeypatch):
    monkeypatch.setattr(composition, "_SCANNER_STARTUP_TIMEOUT_SECONDS", 0.01, raising=False)
    finalized = asyncio.Event()

    async def hung_probe(_settings):
        try:
            await asyncio.Future()
        finally:
            finalized.set()

    services.scanner.side_effect = hung_probe
    with pytest.raises(composition.RuntimePreflightError, match="^AZURE_STAGING_SCANNER_UNVERIFIED$"):
        await composition.check_azure_staging_runtime_composition(azure_config(), probes=bound, catalog=PIN)
    assert finalized.is_set()
    services.metadata.assert_not_awaited()
    bound.blob_round_trip.assert_not_awaited()
