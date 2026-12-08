"""Managed-identity Azure Layout candidate: one synthetic form page only."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from importlib import import_module
from io import BytesIO
from typing import Any
from uuid import UUID

from PIL import Image
from pypdf import PdfReader

from app.ai.extraction_normalization import normalize_extracted_value
from app.ai.extractor import (
    ExtractionProvider,
    ExtractionProviderResult,
    InvalidDocumentError,
    ProviderResponseError,
    _complete_provider_result,
    _trace,
)
from app.core.config import DocumentExtractionConfig, get_document_extraction_config
from app.models.ai_models import (
    ExtractedMedicalDocument,
    ProviderAttemptOutcome,
    ProviderFieldEvidence,
)
from app.models.field_evidence import NormalizedBoundingBox

_PROVIDER = "azure_document_intelligence"
_API = "2024-11-30"
_MODEL = "prebuilt-layout"
_CONTRACT = "azure-layout-form/1.0"
_MODEL_ID = _API + "/" + _MODEL
_MAX_BYTES = 2 * 1024 * 1024
_LABELS = {
    "patient name": "patient_name",
    "name of patient": "patient_name",
    "patient phone": "phone",
    "patient mobile": "phone",
    "abha id": "aadhaar_abha_id",
    "hba1c": "hba1c",
    "blood glucose": "blood_glucose",
    "blood pressure": "blood_pressure",
    "heart rate": "heart_rate",
    "diagnosis": "diagnosis",
    "provisional diagnosis": "diagnosis",
    "medication": "medication",
}
_IDENTITY = frozenset({"patient_name", "phone", "aadhaar_abha_id"})


def validate_azure_layout_input(data: bytes, mime: str) -> None:
    """Validate the bounded local input before an Azure Layout request."""
    if not data or len(data) > _MAX_BYTES:
        raise InvalidDocumentError("Azure demo accepts documents up to 2 MiB")
    try:
        if mime == "application/pdf":
            reader = PdfReader(BytesIO(data), strict=True)
            if reader.is_encrypted or len(reader.pages) != 1:
                raise ValueError("Unsupported PDF")
        elif mime in {"image/png", "image/jpeg"}:
            with Image.open(BytesIO(data)) as image:
                if image.format != {"image/png": "PNG", "image/jpeg": "JPEG"}[mime]:
                    raise ValueError("Image type mismatch")
                if getattr(image, "n_frames", 1) != 1 or image.width * image.height > 16_000_000:
                    raise ValueError("Unsupported image")
                image.verify()
        else:
            raise ValueError("Unsupported type")
    except Exception:  # noqa: BLE001
        raise InvalidDocumentError("Azure demo requires one valid PDF or image page") from None


def _source(element: Any, text: str) -> tuple[str, tuple[tuple[int, int], ...]]:
    value = getattr(element, "content", None)
    if not isinstance(value, str) or not value.strip():
        raise ProviderResponseError("Missing Azure form content")
    ranges: list[tuple[int, int]] = []
    for span in getattr(element, "spans", None) or []:
        offset, length = span.offset, span.length
        if type(offset) is not int or type(length) is not int or (
            offset < 0 or length <= 0 or offset + length > len(text)
        ):
            raise ProviderResponseError("Invalid Azure source span")
        ranges.append((offset, length))
    if len(ranges) != 1:
        raise ProviderResponseError("Azure form content lacks exact source span")
    offset, length = ranges[0]
    if text[offset:offset + length] != value:
        raise ProviderResponseError("Azure form content does not match source span")
    return value, tuple(ranges)


def _geometry(elements: tuple[Any, Any], page: Any) -> NormalizedBoundingBox | None:
    width, height = getattr(page, "width", None), getattr(page, "height", None)
    if not isinstance(width, (int, float)) or not isinstance(height, (int, float)):
        return None
    if not math.isfinite(width) or not math.isfinite(height) or min(width, height) <= 0:
        return None
    points: list[tuple[float, float]] = []
    for element in elements:
        regions = getattr(element, "bounding_regions", None) or []
        if len(regions) != 1 or regions[0].page_number != 1:
            return None
        polygon = regions[0].polygon
        if not isinstance(polygon, list) or len(polygon) != 8:
            return None
        if any(not isinstance(x, (int, float)) or not math.isfinite(x) for x in polygon):
            return None
        points.extend((polygon[i] / width, polygon[i + 1] / height) for i in range(0, 8, 2))
    try:
        return NormalizedBoundingBox(
            left=min(x for x, _ in points), top=min(y for _, y in points),
            right=max(x for x, _ in points), bottom=max(y for _, y in points),
        )
    except ValueError:
        return None


def _parse(result: Any) -> ExtractedMedicalDocument:
    pages = getattr(result, "pages", None)
    text = getattr(result, "content", None)
    pairs = getattr(result, "key_value_pairs", None)
    if (
        getattr(result, "api_version", None) != _API
        or getattr(result, "model_id", None) != _MODEL
        or not isinstance(pages, list) or len(pages) != 1
        or pages[0].page_number != 1
        or not isinstance(text, str) or not text.strip() or len(text) > 100_000
        or not isinstance(pairs, list) or len(pairs) > 500
    ):
        raise ProviderResponseError("Azure response failed source/schema validation")
    evidence = []
    seen = set()
    for pair in pairs:
        key = getattr(pair, "key", None)
        value = getattr(pair, "value", None)
        label = getattr(key, "content", None)
        if not isinstance(label, str):
            raise ProviderResponseError("Invalid Azure form key")
        field = _LABELS.get(re.sub(r"[^a-z0-9]+", " ", label.casefold()).strip())
        if not field or value is None:
            continue
        raw_key, key_ranges = _source(key, text)
        raw_value, value_ranges = _source(value, text)
        if len(raw_value) > 4096:
            raise ProviderResponseError("Azure form value exceeds review boundary")
        identity = (field, key_ranges, value_ranges)
        if identity in seen:
            continue
        seen.add(identity)
        normalized = normalize_extracted_value(field, raw_value)
        box = _geometry((key, value), pages[0])
        digest = None
        if field not in _IDENTITY:
            digest = hashlib.sha256(
                json.dumps([field, raw_key, raw_value, key_ranges, value_ranges],
                           ensure_ascii=True, separators=(",", ":")).encode()
            ).hexdigest()
        evidence.append(ProviderFieldEvidence(
            canonical_field_name=field,
            raw_value=raw_value,
            source_text=raw_value,
            page_number=0,
            bounding_box=box,
            field_confidence=None,
            provider_name=_PROVIDER,
            provider_api_version=_MODEL_ID,
            extraction_timestamp=datetime.now(timezone.utc),
            evidence_hash=digest,
            source_type="KEY_VALUE_SET",
            normalized_value=normalized.value,
            raw_unit=normalized.raw_unit,
            normalized_unit=normalized.unit,
            incomplete=True,
        ))
    if not evidence:
        raise ProviderResponseError("No supported exact-label Azure form evidence")
    identity_values = {
        name: next((item.raw_value for item in evidence if item.canonical_field_name == name), "")
        for name in _IDENTITY
    }
    return ExtractedMedicalDocument(
        patient_name=identity_values.get("patient_name", ""),
        phone=identity_values.get("phone", ""),
        aadhaar_abha_id=identity_values.get("aadhaar_abha_id", ""),
        diagnoses=[], lab_results=[], prescriptions=[],
        extraction_confidence=None, field_evidence=evidence,
    )


def _analyze_azure_layout(
    *, endpoint: str, identity_id: str, data: bytes, timeout_seconds: float,
) -> Any:
    """Use the same byte-only managed-identity SDK path for extraction and canary."""
    try:
        identity = import_module("azure.identity").ManagedIdentityCredential
        client_type = import_module("azure.ai.documentintelligence").DocumentIntelligenceClient
        request = import_module("azure.ai.documentintelligence.models").AnalyzeDocumentRequest
        with identity(client_id=identity_id) as credential:
            with client_type(
                endpoint=endpoint, credential=credential,
                api_version=_API, logging_enable=False, retry_total=0,
                connection_timeout=10, read_timeout=min(30, timeout_seconds),
            ) as client:
                poller = client.begin_analyze_document(
                    _MODEL, body=request(bytes_source=data),
                    features=["keyValuePairs"], string_index_type="unicodeCodePoint",
                    logging_enable=False,
                )
                response = poller.result(timeout=timeout_seconds)
                if poller.done() is not True or str(poller.status()).casefold() != "succeeded":
                    raise ProviderResponseError("Azure analysis is not complete and successful")
                if response is None:
                    raise ProviderResponseError("Azure analysis returned no result")
                return response
    except Exception:  # noqa: BLE001
        raise ProviderResponseError("Azure extraction unavailable or incomplete") from None


_CANARY_LABEL = "Heart Rate"
_CANARY_VALUE = "72 bpm"
_CANARY_TITLE = "NEXA OCR CANARY 4619"
_CANARY_SHA256 = "6c02dd3d969cdf66bb5f6147f39cad11bd6beeec384ec0878d3e1315e8bb7475"


def _azure_layout_canary_pdf() -> bytes:
    # Deterministic one-page PDF: no arbitrary input, identity fields, or metadata.
    stream = (
        f"BT /F1 24 Tf 50 720 Td ({_CANARY_TITLE}) Tj ET\n"
        f"BT /F1 18 Tf 50 645 Td ({_CANARY_LABEL}:) Tj ET\n"
        f"BT /F1 18 Tf 200 645 Td ({_CANARY_VALUE}) Tj ET\n"
    ).encode("ascii")
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream",
    )
    buffer = BytesIO()
    buffer.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, entry in enumerate(objects, 1):
        offsets.append(buffer.tell())
        buffer.write(f"{number} 0 obj\n".encode("ascii") + entry + b"\nendobj\n")
    xref = buffer.tell()
    size = len(objects) + 1
    buffer.write(f"xref\n0 {size}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets:
        buffer.write(f"{offset:010d} 00000 n \n".encode("ascii"))
    buffer.write(f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return buffer.getvalue()


def checked_azure_layout_canary_identity(endpoint: str, identity_id: str, timeout_seconds: float) -> str:
    """Refuse non-Nexa endpoints, missing identities and invalid polling limits."""
    if (
        not re.fullmatch(r"https://nexa-demo-[a-z0-9-]+\.cognitiveservices\.azure\.com", endpoint)
        or len(endpoint) > 128
        or not math.isfinite(timeout_seconds)
        or not 0 < timeout_seconds <= 120
    ):
        raise ProviderResponseError("Dedicated Azure synthetic Layout target required")
    try:
        identity = UUID(identity_id)
        if identity.int == 0 or str(identity) != identity_id.lower():
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ProviderResponseError("Explicit Azure Layout managed identity required") from None
    return str(identity)


async def check_azure_layout_staging_canary(
    *, endpoint: str, identity_id: str, timeout_seconds: float,
) -> None:
    """Use a fixed synthetic form; never accept arbitrary document bytes or URLs."""
    identity = checked_azure_layout_canary_identity(endpoint, identity_id, timeout_seconds)
    fixture = _azure_layout_canary_pdf()
    if hashlib.sha256(fixture).hexdigest() != _CANARY_SHA256:
        raise ProviderResponseError("Azure synthetic Layout fixture integrity unverified")
    validate_azure_layout_input(fixture, "application/pdf")

    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                _analyze_azure_layout, endpoint=endpoint, identity_id=identity,
                data=fixture, timeout_seconds=timeout_seconds,
            ),
            timeout=timeout_seconds + 5,
        )
    except TimeoutError:
        raise ProviderResponseError("Azure extraction did not complete within deadline") from None
    document = _parse(response)
    markers = {" ".join(line.casefold().split()) for line in response.content.splitlines()}
    fields = document.field_evidence
    if (
        _CANARY_TITLE.casefold() not in markers
        or document.patient_name or document.phone or document.aadhaar_abha_id
        or len(fields) != 1 or fields[0].canonical_field_name != "heart_rate"
        or " ".join(fields[0].raw_value.casefold().split()) != _CANARY_VALUE.casefold()
        or fields[0].page_number != 0 or fields[0].bounding_box is None
    ):
        raise ProviderResponseError("Azure synthetic Layout fixture evidence mismatch")


class AzureDocumentIntelligenceProvider(ExtractionProvider):
    @property
    def adapter_identity(self) -> str:
        return _PROVIDER

    @property
    def contract_version(self) -> str:
        return _CONTRACT

    def __init__(self, config: DocumentExtractionConfig) -> None:
        validated = get_document_extraction_config()
        if (
            validated.provider != _PROVIDER or config != validated
            or not config.azure_endpoint or not config.azure_identity_client_id
        ):
            raise ValueError("Explicit validated synthetic Azure extraction config required")
        self.config = config

    def _analyze(self, data: bytes) -> Any:
        return _analyze_azure_layout(
            endpoint=self.config.azure_endpoint, identity_id=self.config.azure_identity_client_id,
            data=data, timeout_seconds=self.config.timeout_seconds,
        )

    async def extract_bytes(
        self, document_bytes: bytes, *, mime_type: str, request_id: str
    ) -> ExtractionProviderResult:
        del request_id
        validate_azure_layout_input(document_bytes, mime_type)
        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(self._analyze, document_bytes),
                timeout=self.config.timeout_seconds + 5,
            )
        except TimeoutError:
            raise ProviderResponseError("Azure extraction did not complete within deadline") from None
        document = _parse(response)
        return _complete_provider_result(
            document, adapter=_PROVIDER, contract_version=_CONTRACT,
            model_version=_MODEL_ID, traces=(
                _trace(subattempt=1, adapter=_PROVIDER, contract_version=_CONTRACT,
                       outcome=ProviderAttemptOutcome.SUCCEEDED, model_version=_MODEL_ID),
            ),
        )
