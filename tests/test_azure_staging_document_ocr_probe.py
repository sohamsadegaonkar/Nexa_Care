"""Offline SDK-shape tests for the real Azure Layout runtime and staging binding."""

from dataclasses import replace
import hashlib
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pypdf import PdfReader

from app.ai import azure_document_intelligence as azure
from app.ai.extractor import ProviderResponseError, get_medical_document_extractor
from app.core.config import ConfigError, get_document_extraction_config
from app.core.production_runtime import RuntimePreflightError
from scripts import azure_staging_runtime_composition_candidate as composition
from scripts.azure_staging_ocr_probe import bind_azure_staging_document_ocr_probe
from tests.test_azure_staging_startup_configuration_candidate import azure_config

ENDPOINT = "https://nexa-demo-ocrfixture.cognitiveservices.azure.com"
IDENTITY = "14db308f-1fef-4493-b866-2675870d502e"
FIXTURE_SHA = "6c02dd3d969cdf66bb5f6147f39cad11bd6beeec384ec0878d3e1315e8bb7475"
TARGET = composition.AzureProbeTarget(endpoint=ENDPOINT, identity_client_id=IDENTITY)


def _settings():
    return azure_config() | {
        "AZURE_DOCUMENT_AI_ENDPOINT": ENDPOINT,
        "AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID": IDENTITY,
    }


def _azure_result(*, model="prebuilt-layout", api="2024-11-30", marker=True, value="72 bpm",
                  include_identity=False, bad_span=False, no_geometry=False, extra_page=False):
    title = "NEXA OCR CANARY 4619" if marker else "WRONG CANARY"
    text = f"{title}\nHeart Rate:\n{value}\n"
    if include_identity:
        text += "Patient name\nNot a real person\n"
    def element(content, *, wrong_span=False):
        return NS(
            content=content,
            spans=[NS(offset=0 if wrong_span else text.index(content), length=len(content))],
            bounding_regions=[] if no_geometry else [NS(page_number=1, polygon=[4, 5, 20, 5, 20, 10, 4, 10])],
        )
    pairs = [NS(key=element("Heart Rate:"), value=element(value, wrong_span=bad_span))]
    if include_identity:
        pairs.append(NS(key=element("Patient name"), value=element("Not a real person")))
    return NS(
        model_id=model, api_version=api, content=text, key_value_pairs=pairs,
        pages=[NS(page_number=1, width=612, height=792)] * (2 if extra_page else 1),
    )


@pytest.fixture
def sdk(monkeypatch):
    state = NS(events=[], done=True, status="succeeded", response=_azure_result(), fail=False)

    class Context:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    class Identity(Context):
        def __init__(self, **kwargs):
            assert kwargs == {"client_id": IDENTITY}
            state.events.append("identity")

    class Request:
        def __init__(self, **kwargs):
            assert set(kwargs) == {"bytes_source"}
            assert hashlib.sha256(kwargs["bytes_source"]).hexdigest() == FIXTURE_SHA

    class Poller:
        def result(self, *, timeout):
            assert timeout == 30.0
            state.events.append("result")
            if state.fail:
                raise ValueError("raw Azure SDK error with endpoint and token")
            return state.response

        def done(self):
            state.events.append("done")
            return state.done

        def status(self):
            state.events.append("status")
            return state.status

    class Client(Context):
        def __init__(self, *, credential, **kwargs):
            assert isinstance(credential, Identity)
            assert kwargs == {
                "endpoint": ENDPOINT, "api_version": "2024-11-30", "logging_enable": False,
                "retry_total": 0, "connection_timeout": 10, "read_timeout": 30,
            }
            state.events.append("client")

        def begin_analyze_document(self, model, *, body, **kwargs):
            assert model == "prebuilt-layout"
            assert isinstance(body, Request)
            assert kwargs == {
                "features": ["keyValuePairs"], "string_index_type": "unicodeCodePoint", "logging_enable": False,
            }
            state.events.append("begin")
            return Poller()

    lookup = {
        "azure.identity": NS(ManagedIdentityCredential=Identity),
        "azure.ai.documentintelligence": NS(DocumentIntelligenceClient=Client),
        "azure.ai.documentintelligence.models": NS(AnalyzeDocumentRequest=Request),
    }
    monkeypatch.setattr(azure, "import_module", lookup.__getitem__)
    return state


def test_pinned_fixture_is_one_page_with_exact_test_fields_and_no_identity():
    fixture = azure._azure_layout_canary_pdf()
    assert hashlib.sha256(fixture).hexdigest() == FIXTURE_SHA
    reader = PdfReader(BytesIO(fixture), strict=True)
    assert len(reader.pages) == 1
    assert reader.metadata is None
    assert {
        "NEXA OCR CANARY 4619", "Heart Rate: 72 bpm"
    } == set(reader.pages[0].extract_text().strip().splitlines())


@pytest.mark.parametrize("overrides", [
    {"ENVIRONMENT": "production"}, {"NEXA_AZURE_STAGING_PROFILE": "hybrid"},
    {"DOCUMENT_EXTRACTION_PROVIDER": "textract"}, {"AZURE_DOCUMENT_AI_SYNTHETIC_ONLY": "NO"},
    {"DOCUMENT_AI_ASYNC_MULTIPAGE_ENABLED": "true"}, {"DOCUMENT_AI_TIMEOUT_SECONDS": "nan"},
    {"DOCUMENT_AI_TIMEOUT_SECONDS": "120.01"}, {"DOCUMENT_AI_TIMEOUT_SECONDS": "0"},
    {"AZURE_DOCUMENT_AI_ENDPOINT": "https://production.cognitiveservices.azure.com"},
    {"AZURE_DOCUMENT_AI_ENDPOINT": ENDPOINT + "/"},
    {"AZURE_DOCUMENT_AI_MANAGED_IDENTITY_CLIENT_ID": str(UUID(int=0))},
])
def test_refuses_wrong_scope_target_or_polling_limit_before_sdk_calls(sdk, overrides):
    with pytest.raises(RuntimePreflightError, match=r"^AZURE_DOCUMENT_OCR_PROBE_\w+_INVALID$"):
        bind_azure_staging_document_ocr_probe(_settings() | overrides)
    assert not sdk.events


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"endpoint": "https://nexa-demo-ocrunexpected.cognitiveservices.azure.com"},
    {"identity_client_id": "1f3aa944-fddd-4f11-8722-feeaf5b30511"},
])
async def test_refuses_different_requested_endpoint_or_identity(sdk, overrides):
    probe = bind_azure_staging_document_ocr_probe(_settings())
    with pytest.raises(RuntimePreflightError, match="^AZURE_DOCUMENT_OCR_PROBE_TARGET_MISMATCH$"):
        await probe(replace(TARGET, **overrides))
    assert not sdk.events


@pytest.mark.asyncio
async def test_uses_pinned_completed_sdk_result_without_activating_runtime(sdk, monkeypatch):
    settings = _settings()
    probe = bind_azure_staging_document_ocr_probe(settings)
    settings["AZURE_DOCUMENT_AI_ENDPOINT"] = "https://not-a-candidate.cognitiveservices.azure.com"
    assert not sdk.events
    receipt = await probe(TARGET)
    assert receipt.operation is composition.AzureProbeOperation.OCR_SYNTHETIC_EXTRACTION
    assert receipt.observed_target == TARGET
    assert sdk.events == ["identity", "client", "begin", "result", "done", "status"]
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.setenv("DOCUMENT_EXTRACTION_PROVIDER", "azure_document_intelligence")
    with pytest.raises(ConfigError, match="not qualified"):
        get_document_extraction_config()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["not-done", "failed", "empty", "exception"])
async def test_queued_partial_or_failed_operation_cannot_satisfy_canary(sdk, fault):
    if fault == "not-done":
        sdk.done = False
    elif fault == "failed":
        sdk.status = "failed"
    elif fault == "empty":
        sdk.response = None
    else:
        sdk.fail = True
    with pytest.raises(ProviderResponseError, match="unavailable or incomplete") as rejected:
        await bind_azure_staging_document_ocr_probe(_settings())(TARGET)
    assert "SDK error" not in str(rejected.value)
    assert sdk.events.count("begin") == 1  # No automatic retrigger on provider uncertainty.


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    {"model": "prebuilt-read"}, {"api": "2023-07-31"}, {"extra_page": True},
    {"marker": False}, {"value": "73 bpm"}, {"include_identity": True},
    {"bad_span": True}, {"no_geometry": True},
])
async def test_rejects_wrong_fixture_value_provenance_identity_model_or_page(sdk, result):
    sdk.response = _azure_result(**result)
    with pytest.raises(ProviderResponseError):
        await bind_azure_staging_document_ocr_probe(_settings())(TARGET)
    assert sdk.events[-2:] == ["done", "status"]


@pytest.mark.asyncio
async def test_modified_fixture_never_reaches_provider(sdk, monkeypatch):
    monkeypatch.setattr(azure, "_azure_layout_canary_pdf", lambda: b"%PDF tampered test")
    with pytest.raises(ProviderResponseError, match="fixture integrity unverified"):
        await bind_azure_staging_document_ocr_probe(_settings())(TARGET)
    assert not sdk.events


@pytest.mark.asyncio
async def test_existing_runtime_factory_uses_same_transport_and_refuses_false_completion(sdk, monkeypatch):
    for name, value in _settings().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.delenv("ENV", raising=False)
    runtime = get_medical_document_extractor(get_document_extraction_config())
    fixture = azure._azure_layout_canary_pdf()
    result = await runtime.extract_bytes(fixture, mime_type="application/pdf", request_id="canary-test")
    assert result.provider_adapter == "azure_document_intelligence"
    field = result.document.field_evidence[0]
    assert field.source_text == "72 bpm" and field.field_confidence is None and field.incomplete
    sdk.done = False
    with pytest.raises(ProviderResponseError, match="unavailable or incomplete"):
        await runtime.extract_bytes(fixture, mime_type="application/pdf", request_id="canary-test")


@pytest.mark.asyncio
async def test_composition_consumes_actual_bound_ocr_check_with_other_services_doubled(sdk, monkeypatch):
    def callback(operation):
        async def check(target):
            return composition.AzureProviderEvidence(operation, target)
        return check

    monkeypatch.setattr(composition, "_postgres", AsyncMock(return_value="20261120_document_access"))
    monkeypatch.setattr(composition, "_redis", AsyncMock())
    monkeypatch.setattr(composition, "patient_source_scanner_health", AsyncMock(return_value=("configured", "ready")))
    monkeypatch.setattr(composition, "check_azure_staging_catalog_metadata", AsyncMock())
    settings = _settings()
    result = await composition.check_azure_staging_runtime_composition(
        settings,
        probes=composition.AzureStagingProviderProbes(
            blob_round_trip=callback(composition.AzureProbeOperation.BLOB_ENCRYPTED_ROUND_TRIP),
            key_vault_wrap_unwrap=callback(composition.AzureProbeOperation.KEY_VAULT_WRAP_UNWRAP),
            ocr_synthetic_extraction=bind_azure_staging_document_ocr_probe(settings),
            catalog_artifact_signature=callback(composition.AzureProbeOperation.CATALOG_ARTIFACT_SIGNATURE),
        ),
        catalog=composition.CatalogArtifactPin(UUID("efabcdef-0123-4567-89ab-cdefabcdef01"), "a" * 64),
    )
    assert "ocr_synthetic_extraction" in result.observed_checks
    assert sdk.events == ["identity", "client", "begin", "result", "done", "status"]
