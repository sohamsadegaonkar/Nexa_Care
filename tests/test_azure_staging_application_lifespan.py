"""Exercise the real lifespan and normal provider factories with no cloud I/O."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app import main
from app.ai.azure_document_intelligence import AzureDocumentIntelligenceProvider
from app.ai.extractor import get_medical_document_extractor
from app.core.azure_staging_runtime_scope import AzureStagingRequestScopeMiddleware
from app.core.config import ConfigError, get_document_storage_config
from app.core.production_runtime import RuntimePreflightError
from app.services import azure_document_storage as blob_module, azure_key_vault_envelope as vault_module
from app.services.azure_document_storage import AzureEncryptedDocumentStorage
from app.services.azure_key_vault_envelope import AzureKeyVaultEnvelopeProvider
from app.services.crypto_kms import get_encryption_provider
from app.services.document_storage import get_document_storage
from scripts.azure_staging_launch_candidate import prepare_azure_staging_launch_candidate
from tests.test_azure_document_intelligence import _pdf, _result
from tests.test_azure_staging_launch_candidate import environment, io_boundary

_PATIENT = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def harness(monkeypatch, io_boundary):
    app = FastAPI(lifespan=main.lifespan)
    app.add_middleware(AzureStagingRequestScopeMiddleware)
    io_boundary["postgres"].return_value = "synthetic_schema"
    io_boundary["clamd"].return_value = ("configured", "ready")
    legacy_supabase = Mock(side_effect=AssertionError("legacy Supabase attempted"))
    legacy_aws = AsyncMock(side_effect=AssertionError("legacy startup attempted"))
    monkeypatch.setattr(main, "get_supabase_config", legacy_supabase)
    monkeypatch.setattr(main, "run_production_startup_preflight", legacy_aws)
    monkeypatch.setattr(main, "_assert_fresh_staging_clients", lambda: None)
    monkeypatch.setattr(main, "get_async_engine", lambda: SimpleNamespace(dispose=AsyncMock()))
    monkeypatch.setattr(main, "get_async_redis_client", lambda: SimpleNamespace(close=AsyncMock()))

    async def wait_for_shutdown(_name, _worker, event):
        await event.wait()

    monkeypatch.setattr(main, "_supervise_worker", wait_for_shutdown)
    sdk = {
        "azure.identity": SimpleNamespace(ManagedIdentityCredential=Mock()),
        "azure.storage.blob": SimpleNamespace(ContainerClient=Mock()),
        "azure.core.exceptions": SimpleNamespace(ResourceNotFoundError=LookupError),
        "azure.keyvault.keys.crypto": SimpleNamespace(CryptographyClient=Mock()),
    }
    for module in (blob_module, vault_module):
        monkeypatch.setattr(module, "import_module", sdk.__getitem__)
    objects = {}

    def with_blob(_adapter, key, operation):
        def upload(data, *, overwrite, logging_enable):
            assert not overwrite and not logging_enable
            assert key not in objects
            objects[key] = data

        def download(**_kwargs):
            return SimpleNamespace(readall=lambda: objects[key])

        return operation(SimpleNamespace(upload_blob=upload, download_blob=download))

    monkeypatch.setattr(AzureEncryptedDocumentStorage, "_with_blob", with_blob)
    monkeypatch.setattr(AzureDocumentIntelligenceProvider, "_analyze", lambda _self, _data: _result())

    @app.get("/fixture")
    async def fixture_request():
        storage = get_document_storage()
        kms = get_encryption_provider()
        extractor = get_medical_document_extractor()
        assert type(storage) is AzureEncryptedDocumentStorage
        assert type(kms) is AzureKeyVaultEnvelopeProvider
        assert type(extractor) is AzureDocumentIntelligenceProvider
        doc = _pdf()
        stored = await storage.put_patient_document(doc, patient_id=_PATIENT, mime_type="application/pdf")
        data = await storage.get_patient_document_bytes(
            stored.storage_ref, patient_id=_PATIENT, expected_size=len(doc),
        )
        assert data == doc
        assert doc not in next(iter(objects.values()))
        result = await extractor.extract_bytes(data, mime_type="application/pdf", request_id="synthetic")
        return {"adapter": result.provider_adapter, "fields": len(result.document.field_evidence)}

    return app, legacy_supabase, legacy_aws


def test_ordinary_lifespan_and_request_use_checked_azure_factories(harness, io_boundary):
    app, legacy_supabase, legacy_aws = harness
    with patch.dict(os.environ, environment(), clear=True):
        with pytest.raises(ConfigError, match="not qualified"):
            get_document_storage_config()
        app.state.azure_startup_candidate = prepare_azure_staging_launch_candidate(os.environ)
        with TestClient(app) as client:
            r = client.get("/fixture")
            assert r.status_code == 200
            assert r.json() == {"adapter": "azure_document_intelligence", "fields": 2}
            assert app.state.runtime_preflight_report.migration_head == "synthetic_schema"
            assert app.state.provider_reconciliation_required is False
            with patch.dict(os.environ, {"NEXA_AZURE_STAGING_PROFILE": "hybrid"}):
                r = client.get("/fixture")
                assert r.status_code == 503 and r.json()["detail"] == "AZURE_STAGING_NOT_READY"
        assert app.state.azure_runtime_scope is None
        assert app.state.runtime_preflight_report is None
        assert TestClient(app).get("/fixture").status_code == 503
    legacy_supabase.assert_not_called()
    legacy_aws.assert_not_called()
    for name, double in io_boundary.items():
        if name != "exec":
            double.assert_awaited_once()


def test_env_flags_do_not_qualify_direct_asgi_startup(harness, io_boundary):
    app, _, _ = harness
    with patch.dict(os.environ, environment() | {"NEXA_AZURE_STAGING_HOSTED_QUALIFIED": "YES"}, clear=True):
        with pytest.raises(RuntimePreflightError, match="^AZURE_ONLY_STAGING_HOSTED_QUALIFICATION_REQUIRED$"):
            with TestClient(app):
                pytest.fail("traffic should not open")
        assert TestClient(app).get("/fixture").status_code == 503
    for double in io_boundary.values():
        double.assert_not_called()


def test_probe_failure_does_not_bind_factories_or_allow_traffic(harness, io_boundary):
    app, _, _ = harness
    io_boundary["ocr"].side_effect = RuntimeError("SDK secrets should not appear in errors")
    with patch.dict(os.environ, environment(), clear=True):
        app.state.azure_startup_candidate = prepare_azure_staging_launch_candidate(os.environ)
        with pytest.raises(RuntimePreflightError, match="^AZURE_OCR_SYNTHETIC_EXTRACTION_UNVERIFIED$"):
            with TestClient(app):
                pytest.fail("traffic should not open")
        assert TestClient(app).get("/fixture").status_code == 503
        with pytest.raises(ConfigError, match="not qualified"):
            get_document_storage_config()
    io_boundary["artifact"].assert_not_awaited()


def test_configuration_drift_before_qualification_runs_no_probes(harness, io_boundary):
    app, _, _ = harness
    with patch.dict(os.environ, environment(), clear=True):
        app.state.azure_startup_candidate = prepare_azure_staging_launch_candidate(os.environ)
        os.environ["DOCUMENT_STORAGE_AZURE_ACCOUNT"] = "nexademowrong"
        with pytest.raises(RuntimePreflightError, match="^AZURE_STAGING_SETTINGS_CHANGED$"):
            with TestClient(app):
                pytest.fail("traffic should not open")
    for double in io_boundary.values():
        double.assert_not_called()


def test_cached_runtime_clients_cannot_be_reused_for_staging(monkeypatch):
    monkeypatch.setattr(
        main, "get_async_engine",
        SimpleNamespace(cache_info=lambda: SimpleNamespace(currsize=1)),
    )
    with pytest.raises(RuntimePreflightError, match="^AZURE_STAGING_REQUIRES_FRESH_PROCESS$"):
        main._assert_fresh_staging_clients()


def test_whole_qualification_deadline_blocks_request_scope(harness, monkeypatch):
    app, _, _ = harness

    async def deadline(coroutine, *, timeout):
        coroutine.close()
        assert timeout == 240
        raise TimeoutError("private error")

    monkeypatch.setattr(main.asyncio, "wait_for", deadline)
    with patch.dict(os.environ, environment(), clear=True):
        app.state.azure_startup_candidate = prepare_azure_staging_launch_candidate(os.environ)
        with pytest.raises(RuntimePreflightError, match="^AZURE_STAGING_QUALIFICATION_DEADLINE$"):
            with TestClient(app):
                pytest.fail("traffic should not open")
        assert TestClient(app).get("/fixture").status_code == 503
