"""Select the offline synthetic Azure Layout candidate, not an extraction result."""

from collections.abc import Mapping
from enum import StrEnum


class OcrCandidateStatus(StrEnum):
    """Value-safe input eligibility only; no readiness or extraction outcome."""

    OUT_OF_SCOPE = "out_of_scope"
    UNSUPPORTED_INPUT = "unsupported_input"
    ELIGIBLE_CANDIDATE = "eligible_candidate"


def classify_ocr_candidate(
    settings: Mapping[str, str], document_bytes: bytes, *, mime_type: str
) -> OcrCandidateStatus:
    """Classify input without returning payload, MIME, configuration or parser details."""
    if (
        settings.get("ENVIRONMENT") != "staging"
        or settings.get("NEXA_AZURE_STAGING_PROFILE") != "azure-only"
        or settings.get("DOCUMENT_EXTRACTION_PROVIDER", "").strip().lower()
        != "azure_document_intelligence"
        or settings.get("AZURE_DOCUMENT_AI_SYNTHETIC_ONLY") != "YES"
        or settings.get("DOCUMENT_AI_ASYNC_MULTIPAGE_ENABLED", "false").strip().lower()
        not in {"0", "false", "no", "off"}
    ):
        return OcrCandidateStatus.OUT_OF_SCOPE

    # Share the actual adapter's parser so eligibility cannot drift from ingestion.
    from app.ai.azure_document_intelligence import validate_azure_layout_input
    from app.ai.extractor import InvalidDocumentError

    try:
        validate_azure_layout_input(document_bytes, mime_type)
    except InvalidDocumentError:
        return OcrCandidateStatus.UNSUPPORTED_INPUT
    return OcrCandidateStatus.ELIGIBLE_CANDIDATE


def select_ocr_provider(
    settings: Mapping[str, str], document_bytes: bytes, *, mime_type: str
) -> str | None:
    """Compatibility wrapper: return the candidate name only for eligible input."""
    status = classify_ocr_candidate(settings, document_bytes, mime_type=mime_type)
    return "azure_document_intelligence" if status is OcrCandidateStatus.ELIGIBLE_CANDIDATE else None
