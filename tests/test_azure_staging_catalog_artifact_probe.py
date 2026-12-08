"""Offline SDK/DB doubles and real P-256 verification for the pinned catalog."""

from dataclasses import replace
import ssl
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils
import pytest

from app.core.production_runtime import RuntimePreflightError
from app.models.medication_catalog import MedicationCatalogReleaseStatus
from app.services.medication_catalog_manifest import build_release_manifest_bytes, sha256_hex
from app.services.medication_catalog_signing import CATALOG_SIGNATURE_ALGORITHM, signature_to_text
from scripts import azure_staging_catalog_artifact_probe as binding
from scripts import azure_staging_runtime_composition_candidate as composition
from scripts import check_azure_staging_catalog_metadata as metadata
from tests.test_azure_staging_catalog_metadata_probe import IDENTITY, KEY
from tests.test_azure_staging_startup_configuration_candidate import azure_config
from tests.test_medication_catalog_release_readiness import _entry, _evidence, _release


def _fixture():
    release = _release(status=MedicationCatalogReleaseStatus.ACTIVE.value)
    release.version = "nexa-staging-synthetic-catalog-r1"
    entry = _entry(release)
    evidence = _evidence(release, entry)
    key = ec.generate_private_key(ec.SECP256R1())
    manifest = build_release_manifest_bytes(release, [entry], {entry.id: evidence})
    release.canonical_manifest = manifest.decode()
    release.integrity_digest = sha256_hex(manifest)
    release.signature_algorithm = CATALOG_SIGNATURE_ALGORITHM
    release.artifact_key_id = KEY
    release.artifact_signature = signature_to_text(
        key.sign(bytes.fromhex(release.integrity_digest), ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    )
    pin = composition.CatalogArtifactPin(release.id, release.integrity_digest)
    return release, entry, evidence, pin, key.public_key().public_numbers()


@pytest.fixture
def infrastructure(monkeypatch):
    release, entry, evidence, pin, public_point = _fixture()
    events = []
    key = NS(
        id=KEY, key_type="EC", key_operations=["sign", "verify"],
        properties=NS(enabled=True, expires_on=None, not_before=None),
        key=NS(
            d=None, crv="P-256",
            x=public_point.x.to_bytes(32, "big"), y=public_point.y.to_bytes(32, "big"),
        ),
    )
    state = NS(
        release=release, entry=entry, evidence=evidence, pin=pin, events=events, key=key,
        active=True, duplicate=False, sql_scope=("nexacare_staging", "nexa_api_runtime", "on", "repeatable read"),
        key_error=False,
    )

    class Context:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    class Credential(Context):
        def __init__(self, **options):
            assert options == {
                "client_id": IDENTITY, "retry_total": 0, "connection_timeout": 5, "read_timeout": 10,
            }
            events.append("verifier-identity")

    class KeyClient(Context):
        def __init__(self, **options):
            assert isinstance(options.pop("credential"), Credential)
            assert options == {
                "vault_url": KEY.split("/keys/")[0], "logging_enable": False,
                "retry_total": 0, "connection_timeout": 5, "read_timeout": 10,
            }
            events.append("public-key-client")

        def get_key(self, name, *, version, logging_enable):
            assert (name, version, logging_enable) == ("nexa-demo-catalog-signing", "a" * 32, False)
            events.append("get-versioned-public-key")
            if state.key_error:
                raise ValueError("private SDK error includes credentials and URL")
            return state.key

    modules = {
        "azure.identity": NS(ManagedIdentityCredential=Credential),
        "azure.keyvault.keys": NS(KeyClient=KeyClient),
    }
    monkeypatch.setattr(metadata, "import_module", modules.__getitem__)

    async def dispose():
        events.append("dispose")

    engine = NS(dispose=dispose)

    def create_engine(url, **opts):
        assert url == azure_config()["DATABASE_URL"]
        assert opts["echo"] is False
        ssl_context = opts["connect_args"]["ssl"]
        assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
        events.append("private-db")
        return engine

    class Transaction:
        async def __aenter__(self):
            events.append("snapshot-start")

        async def __aexit__(self, *_):
            events.append("snapshot-close")

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            events.append("session-close")

        def begin(self):
            return Transaction()

        async def execute(self, query):
            text = str(query)
            if text.startswith("SET TRANSACTION"):
                assert text == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                events.append("read-only")
                return None
            if text.startswith("SELECT current_database()"):
                assert events[-1] == "read-only"
                events.append("assert-database-role-mode")
                return NS(one=lambda: state.sql_scope)
            assert text.startswith("SELECT "), text
            if "FROM medication_catalog_release " in text or "FROM medication_catalog_release\n" in text:
                assert "WHERE medication_catalog_release.status" in text
                assert "LIMIT" in text
                events.append("active-release")
                rows = [release] * (2 if state.duplicate else int(state.active))
            elif "FROM medication_catalog_entry " in text or "FROM medication_catalog_entry\n" in text:
                events.append("reproject-entries")
                rows = [entry]
            elif "FROM medication_catalog_evidence " in text or "FROM medication_catalog_evidence\n" in text:
                events.append("reproject-evidence")
                rows = evidence
            else:
                pytest.fail(f"unexpected query: {text}")
            return NS(scalars=lambda: NS(all=lambda: rows))

    def factory(bound, **kwargs):
        assert bound is engine and kwargs == {"expire_on_commit": False}
        return Session

    monkeypatch.setattr(binding, "create_async_engine", create_engine)
    monkeypatch.setattr(binding, "async_sessionmaker", factory)
    return state


def _target(pin):
    return composition.AzureProbeTarget(endpoint=KEY, identity_client_id=IDENTITY, catalog_artifact=pin)


@pytest.mark.asyncio
async def test_canonical_active_catalog_verification_under_read_only_azure_bindings(infrastructure):
    settings = azure_config()
    probe = binding.bind_azure_staging_catalog_artifact_probe(settings, catalog=infrastructure.pin)
    settings["DATABASE_URL"] = "not-the-bound-database"
    assert infrastructure.events == []
    receipt = await probe(_target(infrastructure.pin))
    assert receipt.operation is composition.AzureProbeOperation.CATALOG_ARTIFACT_SIGNATURE
    assert receipt.observed_target == _target(infrastructure.pin)
    assert infrastructure.events == [
        "private-db", "snapshot-start", "read-only", "assert-database-role-mode", "active-release",
        "verifier-identity", "public-key-client", "reproject-entries", "reproject-evidence",
        "get-versioned-public-key", "snapshot-close", "session-close", "dispose",
    ]


@pytest.mark.parametrize("overrides", [
    {"ENVIRONMENT": "production"}, {"NEXA_AZURE_STAGING_PROFILE": "hybrid"},
    {"MEDICATION_CATALOG_TEST_SIGNER": "test-only://medication-catalog-p256"},
    {"MEDICATION_CATALOG_SIGNING_KEY_ID": "aws-catalog-key"},
    {"AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": "NO"},
    {"MEDICATION_CATALOG_SIGNING_PROVIDER": "aws"},
    {"AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID": "test-only://medication-catalog-p256"},
    {"AZURE_CATALOG_PUBLISH_IDENTITY_CLIENT_ID": IDENTITY},
    {"AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID": IDENTITY},
    {"AZURE_CATALOG_VERIFY_IDENTITY_CLIENT_ID": str(UUID(int=0))},
    {"DATABASE_SSL_CA_PATH": ""},
    {"DATABASE_URL": "postgresql+asyncpg://not_runtime:example@127.0.0.1/nexacare_staging"},
])
def test_refuses_wrong_profile_pin_provider_or_database_before_io(infrastructure, overrides):
    with pytest.raises(RuntimePreflightError, match=r"^AZURE_CATALOG_ARTIFACT_PROBE_\w+_INVALID$"):
        binding.bind_azure_staging_catalog_artifact_probe(
            azure_config() | overrides, catalog=infrastructure.pin,
        )
    assert not infrastructure.events


@pytest.mark.asyncio
async def test_rejects_different_target_and_malformed_pin_before_all_io(infrastructure):
    pin = infrastructure.pin
    with pytest.raises(RuntimePreflightError, match="^AZURE_CATALOG_ARTIFACT_PIN_REQUIRED$"):
        binding.bind_azure_staging_catalog_artifact_probe(
            azure_config(), catalog=replace(pin, manifest_sha256="not-a-digest"),
        )
    probe = binding.bind_azure_staging_catalog_artifact_probe(azure_config(), catalog=pin)
    for different in (
        replace(_target(pin), endpoint=KEY[:-1] + "b"),
        replace(_target(pin), catalog_artifact=replace(pin, manifest_sha256="b" * 64)),
        replace(_target(pin), identity_client_id="c4f2a179-2760-4f0b-bf1a-a4645c08bb59"),
    ):
        with pytest.raises(RuntimePreflightError, match="^AZURE_CATALOG_ARTIFACT_PROBE_TARGET_MISMATCH$"):
            await probe(different)
    assert not infrastructure.events


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "multiple", "not-read-only", "wrong-role", "wrong-isolation", "wrong-id", "wrong-digest",
                                   "non-synthetic-release", "test-key", "absent-key"])
async def test_wrong_active_release_readonly_role_or_artifact_pin_never_reads_key(infrastructure, fault):
    pin = infrastructure.pin
    release = infrastructure.release
    expected = "AZURE_CATALOG_ARTIFACT_PIN_MISMATCH"
    if fault == "missing":
        infrastructure.active = False
        expected = "AZURE_CATALOG_ACTIVE_RELEASE_UNVERIFIED"
    elif fault == "multiple":
        infrastructure.duplicate = True
        expected = "AZURE_CATALOG_ACTIVE_RELEASE_UNVERIFIED"
    elif fault == "not-read-only":
        infrastructure.sql_scope = ("nexacare_staging", "nexa_api_runtime", "off", "repeatable read")
        expected = "AZURE_CATALOG_DATABASE_SCOPE_UNVERIFIED"
    elif fault == "wrong-role":
        infrastructure.sql_scope = ("nexacare_staging", "nexa_migrator", "on", "repeatable read")
        expected = "AZURE_CATALOG_DATABASE_SCOPE_UNVERIFIED"
    elif fault == "wrong-isolation":
        infrastructure.sql_scope = ("nexacare_staging", "nexa_api_runtime", "on", "read committed")
        expected = "AZURE_CATALOG_DATABASE_SCOPE_UNVERIFIED"
    elif fault == "wrong-id":
        release.id = UUID(int=1)
    elif fault == "wrong-digest":
        release.integrity_digest = "a" * 64
    elif fault == "non-synthetic-release":
        release.version = "release-without-synthetic-namespace"
    elif fault == "test-key":
        release.artifact_key_id = "test-only://medication-catalog-p256"
    else:
        release.artifact_key_id = None
    with pytest.raises(RuntimePreflightError, match=f"^{expected}$"):
        await binding.bind_azure_staging_catalog_artifact_probe(azure_config(), catalog=pin)(_target(pin))
    assert "get-versioned-public-key" not in infrastructure.events
    assert infrastructure.events[-3:] == ["snapshot-close", "session-close", "dispose"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["wrong-signature", "tampered-projection", "wrong-vault-key", "key-disabled",
                                   "malformed-signature", "sdk-error"])
async def test_metadata_alone_is_never_artifact_evidence_and_errors_are_safe(infrastructure, fault):
    pin = infrastructure.pin
    release = infrastructure.release
    if fault == "wrong-signature":
        release.artifact_signature = signature_to_text(
            ec.generate_private_key(ec.SECP256R1()).sign(bytes.fromhex(pin.manifest_sha256), ec.ECDSA(
                utils.Prehashed(hashes.SHA256())
            ))
        )
    elif fault == "tampered-projection":
        infrastructure.entry.medication_display = "Synthetic projection tampered"
    elif fault == "wrong-vault-key":
        infrastructure.key.id = KEY[:-1] + "b"
    elif fault == "key-disabled":
        infrastructure.key.properties.enabled = False
    elif fault == "malformed-signature":
        release.artifact_signature = "!!!"
    else:
        infrastructure.key_error = True

    with pytest.raises(RuntimePreflightError, match="^AZURE_CATALOG_ARTIFACT_VERIFICATION_FAILED$") as error:
        await binding.bind_azure_staging_catalog_artifact_probe(azure_config(), catalog=pin)(_target(pin))
    assert "private SDK" not in str(error.value)
    assert error.value.__cause__ is None
    assert infrastructure.events[-3:] == ["snapshot-close", "session-close", "dispose"]


@pytest.mark.asyncio
async def test_consumed_by_composition_without_replacing_its_explicit_metadata_check(infrastructure, monkeypatch):
    def callback(operation):
        async def run(target):
            return composition.AzureProviderEvidence(operation, target)
        return run

    monkeypatch.setattr(composition, "_postgres", AsyncMock(return_value="20261120_document_access"))
    monkeypatch.setattr(composition, "_redis", AsyncMock())
    monkeypatch.setattr(composition, "patient_source_scanner_health", AsyncMock(return_value=("configured", "ready")))
    monkeypatch.setattr(composition, "check_azure_staging_catalog_metadata", AsyncMock())
    settings = azure_config()
    pin = infrastructure.pin
    composition_report = await composition.check_azure_staging_runtime_composition(
        settings, catalog=pin,
        probes=composition.AzureStagingProviderProbes(
            blob_round_trip=callback(composition.AzureProbeOperation.BLOB_ENCRYPTED_ROUND_TRIP),
            key_vault_wrap_unwrap=callback(composition.AzureProbeOperation.KEY_VAULT_WRAP_UNWRAP),
            ocr_synthetic_extraction=callback(composition.AzureProbeOperation.OCR_SYNTHETIC_EXTRACTION),
            catalog_artifact_signature=binding.bind_azure_staging_catalog_artifact_probe(settings, catalog=pin),
        ),
    )
    assert "catalog_artifact_signature" in composition_report.observed_checks
    composition.check_azure_staging_catalog_metadata.assert_awaited_once()
    assert infrastructure.events.count("get-versioned-public-key") == 1
