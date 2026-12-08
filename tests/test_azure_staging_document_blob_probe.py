"""Offline coverage of the real Blob binding and application transport."""

import base64
from dataclasses import replace
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.core.production_runtime import RuntimePreflightError
from app.services import azure_document_storage as storage
from app.services.document_storage import DocumentStorageError
from scripts import azure_staging_runtime_composition_candidate as composition
from scripts.azure_staging_blob_probe import bind_azure_staging_document_blob_probe
from tests.test_azure_staging_startup_configuration_candidate import azure_config

ACCOUNT = "nexademoqafixture"
CONTAINER = "nexa-demo-documents"
IDENTITY = "2601109e-f875-4a24-a1ed-a7a2618fbb01"
KEY = base64.urlsafe_b64encode(b"z" * 32).decode()
ETAG = '"0x8DABCAFF1"'
CHANGED_ETAG = '"0x8DABCAFF2"'
CONDITION = object()
TARGET = composition.AzureProbeTarget(
    endpoint=f"https://{ACCOUNT}.blob.core.windows.net",
    container=CONTAINER, identity_client_id=IDENTITY,
)


def _settings():
    return azure_config() | {
        "DOCUMENT_STORAGE_AZURE_ACCOUNT": ACCOUNT,
        "DOCUMENT_STORAGE_AZURE_CONTAINER": CONTAINER,
        "DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID": IDENTITY,
        "DOCUMENT_STORAGE_ENCRYPTION_KEY": KEY,
    }


@pytest.fixture
def sdk(monkeypatch):
    state = SimpleNamespace(
        io=[], objects={}, public_access=None, fault=None,
    )

    class NotFound(Exception):
        def __init__(self, code):
            self.error_code = code

    class Context:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    class Credential(Context):
        def __init__(self, **kwargs):
            assert kwargs == {
                "client_id": IDENTITY, "connection_timeout": 3, "read_timeout": 5, "retry_total": 0
            }
            state.io.append("credential")

    class Container(Context):
        def __init__(self, **kwargs):
            assert isinstance(kwargs.pop("credential"), Credential)
            assert kwargs == {
                "account_url": TARGET.endpoint, "container_name": CONTAINER, "logging_enable": False,
                "connection_timeout": 3, "read_timeout": 5, "retry_total": 0,
            }
            state.io.append("container")

        def get_container_properties(self, **kwargs):
            assert kwargs == {"logging_enable": False}
            return SimpleNamespace(public_access=state.public_access)

        def get_blob_client(self, name):
            assert re.fullmatch(r"_nexa-staging-canary/[a-f0-9]{32}\.bin", name)
            return Blob(name)

    class Blob(Context):
        def __init__(self, name):
            self.name = name

        def upload_blob(self, payload, **kwargs):
            assert kwargs == {"overwrite": False, "logging_enable": False}
            assert isinstance(payload, bytes) and len(payload) == 92
            assert self.name not in state.objects
            state.io.append("write")
            state.objects[self.name] = (ETAG, payload)
            if state.fault == "write-receipt-lost":
                raise RuntimeError("raw Azure error with URL and identity")
            if state.fault == "unusable-etag":
                return {"etag": "*"}
            return {"etag": ETAG}

        def download_blob(self, **kwargs):
            assert kwargs == {
                "offset": 0, "length": 93, "etag": ETAG,
                "match_condition": CONDITION, "logging_enable": False,
            }
            assert state.objects[self.name][0] == ETAG
            state.io.append("read")
            ciphertext = state.objects[self.name][1]
            if state.fault == "wrong-bytes":
                ciphertext = ciphertext[:-1] + bytes([ciphertext[-1] ^ 1])
            if state.fault == "replacement":
                state.objects[self.name] = (CHANGED_ETAG, b"new-version-not-ours")
            return SimpleNamespace(readall=lambda: ciphertext)

        def delete_blob(self, **kwargs):
            assert kwargs == {"etag": ETAG, "match_condition": CONDITION, "logging_enable": False}
            state.io.append("conditional-delete")
            if state.objects[self.name][0] != kwargs["etag"]:
                raise RuntimeError("If-Match failed")
            if state.fault == "delete-no-effect":
                return
            del state.objects[self.name]

        def get_blob_properties(self, **kwargs):
            assert kwargs == {"logging_enable": False}
            state.io.append("absence-check")
            if state.fault == "container-missing":
                raise NotFound("ContainerNotFound")
            if self.name not in state.objects:
                raise NotFound("BlobNotFound")
            return SimpleNamespace(etag=state.objects[self.name][0])

    sdk_modules = {
        "azure.identity": SimpleNamespace(ManagedIdentityCredential=Credential),
        "azure.storage.blob": SimpleNamespace(ContainerClient=Container),
        "azure.core.exceptions": SimpleNamespace(ResourceNotFoundError=NotFound),
        "azure.core": SimpleNamespace(MatchConditions=SimpleNamespace(IfNotModified=CONDITION)),
    }
    monkeypatch.setattr(storage, "import_module", sdk_modules.__getitem__)
    return state


@pytest.mark.asyncio
async def test_bound_canary_runs_shared_encrypted_storage_transport_and_preserves_neighbor(sdk, monkeypatch):
    unrelated = ("opaque-unrelated.bin", (CHANGED_ETAG, b"unrelated"))
    sdk.objects[unrelated[0]] = unrelated[1]
    settings = _settings()
    callback = bind_azure_staging_document_blob_probe(settings)
    monkeypatch.setenv("ENVIRONMENT", "staging")
    settings["DOCUMENT_STORAGE_AZURE_ACCOUNT"] = "nexademoambient"
    assert not sdk.io
    receipt = await callback(TARGET)
    assert receipt.operation is composition.AzureProbeOperation.BLOB_ENCRYPTED_ROUND_TRIP
    assert receipt.observed_target == TARGET
    assert sdk.io == ["credential", "container", "write", "read", "conditional-delete", "absence-check"]
    assert sdk.objects == dict([unrelated])
    # The live patient adapter must remain disabled in staging.
    with pytest.raises(storage.ConfigError, match="isolated synthetic development"):
        storage.AzureEncryptedDocumentStorage(storage.DocumentStorageConfig(provider="azure_blob", environment="staging"))


@pytest.mark.parametrize("override", [
    {"ENVIRONMENT": "production"}, {"NEXA_AZURE_STAGING_PROFILE": "hybrid"},
    {"DOCUMENT_STORAGE_AZURE_SYNTHETIC_ONLY": "NO"},
    {"DOCUMENT_STORAGE_PROVIDER": "s3"},
    {"DOCUMENT_STORAGE_AZURE_ACCOUNT": "nexastgevidence11"},
    {"DOCUMENT_STORAGE_AZURE_CONTAINER": "nexa-staging-recovery"},
    {"DOCUMENT_STORAGE_AZURE_CONTAINER": "nexa-demo-backup"},
    {"DOCUMENT_STORAGE_AZURE_MANAGED_IDENTITY_CLIENT_ID": str(UUID(int=0))},
])
def test_wrong_environment_recovery_or_backup_target_rejected_before_instantiating_sdk(sdk, override):
    with pytest.raises(RuntimePreflightError, match=r"^AZURE_DOCUMENT_BLOB_PROBE_\w+_INVALID$"):
        bind_azure_staging_document_blob_probe(_settings() | override)
    assert not sdk.io


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [
    {"endpoint": "https://nexademounexpected.blob.core.windows.net"},
    {"container": "nexa-demo-other"},
    {"identity_client_id": "17ef2341-2d7f-4e7d-ba4e-1b81cc63c7ab"},
])
async def test_unmatched_requested_target_cannot_use_bound_resource(sdk, override):
    with pytest.raises(RuntimePreflightError, match="^AZURE_DOCUMENT_BLOB_PROBE_TARGET_MISMATCH$"):
        await bind_azure_staging_document_blob_probe(_settings())(replace(TARGET, **override))
    assert not sdk.io


@pytest.mark.asyncio
async def test_nonprivate_container_rejects_all_blob_operations(sdk):
    sdk.public_access = "blob"
    with pytest.raises(DocumentStorageError, match="container is not private"):
        await bind_azure_staging_document_blob_probe(_settings())(TARGET)
    assert sdk.io == ["credential", "container"]
    assert not sdk.objects


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["write-receipt-lost", "unusable-etag"])
async def test_no_blind_read_or_delete_if_write_cannot_be_bound_to_one_etag(sdk, fault):
    sdk.fault = fault
    with pytest.raises(DocumentStorageError, match="no cleanup attempted") as rejected:
        await bind_azure_staging_document_blob_probe(_settings())(TARGET)
    assert "raw Azure error" not in str(rejected.value)
    assert sdk.io == ["credential", "container", "write"]
    assert len(sdk.objects) == 1  # Attempted write may have created a random canary.


@pytest.mark.asyncio
async def test_tampered_ciphertext_fails_but_exact_version_is_cleaned_up(sdk):
    sdk.fault = "wrong-bytes"
    with pytest.raises(DocumentStorageError, match="ciphertext mismatch"):
        await bind_azure_staging_document_blob_probe(_settings())(TARGET)
    assert sdk.io[-2:] == ["conditional-delete", "absence-check"]
    assert not sdk.objects


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["replacement", "delete-no-effect", "container-missing"])
async def test_cleanup_must_preserve_replacements_and_verify_current_absence(sdk, fault):
    sdk.fault = fault
    with pytest.raises(DocumentStorageError, match="cleanup unverified"):
        await bind_azure_staging_document_blob_probe(_settings())(TARGET)
    if fault == "replacement":
        assert list(sdk.objects.values()) == [(CHANGED_ETAG, b"new-version-not-ours")]
    elif fault == "delete-no-effect":
        assert len(sdk.objects) == 1
    assert sdk.io.count("conditional-delete") == 1


@pytest.mark.asyncio
async def test_composition_consumes_real_bound_blob_entry_point_with_other_checks_mocked(sdk, monkeypatch):
    def bound(operation):
        async def other(target):
            return composition.AzureProviderEvidence(operation, target)
        return other

    monkeypatch.setattr(composition, "_postgres", AsyncMock(return_value="20261120_document_access"))
    monkeypatch.setattr(composition, "_redis", AsyncMock())
    monkeypatch.setattr(composition, "patient_source_scanner_health", AsyncMock(return_value=("configured", "ready")))
    monkeypatch.setattr(composition, "check_azure_staging_catalog_metadata", AsyncMock())
    settings = _settings()
    result = await composition.check_azure_staging_runtime_composition(
        settings,
        probes=composition.AzureStagingProviderProbes(
            blob_round_trip=bind_azure_staging_document_blob_probe(settings),
            key_vault_wrap_unwrap=bound(composition.AzureProbeOperation.KEY_VAULT_WRAP_UNWRAP),
            ocr_synthetic_extraction=bound(composition.AzureProbeOperation.OCR_SYNTHETIC_EXTRACTION),
            catalog_artifact_signature=bound(composition.AzureProbeOperation.CATALOG_ARTIFACT_SIGNATURE),
        ),
        catalog=composition.CatalogArtifactPin(UUID("efabcdef-0123-4567-89ab-cdefabcdef01"), "a" * 64),
    )
    assert "blob_encrypted_round_trip" in result.observed_checks
    assert not sdk.objects
