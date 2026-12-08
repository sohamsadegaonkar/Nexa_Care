"""Synthetic local bytes only; no provider initialization or Azure requests."""

from io import BytesIO
from types import MappingProxyType
import unittest
from unittest.mock import patch

from PIL import Image
from pypdf import PdfWriter

from scripts.azure_staging_ocr_selection import (
    OcrCandidateStatus,
    classify_ocr_candidate,
    select_ocr_provider,
)


def _pdf(pages: int = 1, *, encrypted: bool = False) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    if encrypted:
        writer.encrypt("synthetic-fixture")
    with BytesIO() as buffer:
        writer.write(buffer)
        return buffer.getvalue()


def _image(format_name: str, size: tuple[int, int] = (8, 8)) -> bytes:
    with Image.new("RGB", size=size) as image, BytesIO() as buffer:
        image.save(buffer, format=format_name)
        return buffer.getvalue()


class AzureStagingOcrSelectionTest(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "ENVIRONMENT": "staging",
            "NEXA_AZURE_STAGING_PROFILE": "azure-only",
            "DOCUMENT_EXTRACTION_PROVIDER": "azure_document_intelligence",
            "AZURE_DOCUMENT_AI_SYNTHETIC_ONLY": "YES",
        }

    def test_pdf_png_and_jpeg_select_without_provider_initialization(self):
        from app.ai.azure_document_intelligence import AzureDocumentIntelligenceProvider

        frozen = MappingProxyType(self.settings)
        with patch.object(AzureDocumentIntelligenceProvider, "__init__") as init:
            for mime, contents in (
                ("application/pdf", _pdf()),
                ("image/png", _image("PNG")),
                ("image/jpeg", _image("JPEG")),
            ):
                with self.subTest(mime=mime):
                    self.assertEqual(
                        select_ocr_provider(frozen, contents, mime_type=mime),
                        "azure_document_intelligence",
                    )
            init.assert_not_called()

    def test_requires_explicit_synthetic_staging_and_does_not_fall_back(self):
        for changes in (
            {"ENVIRONMENT": "production"},
            {"ENVIRONMENT": "test"},
            {"NEXA_AZURE_STAGING_PROFILE": "hybrid"},
            {"AZURE_DOCUMENT_AI_SYNTHETIC_ONLY": "yes"},
            {"DOCUMENT_EXTRACTION_PROVIDER": "aws_textract"},
            {"DOCUMENT_EXTRACTION_PROVIDER": ""},
            {"DOCUMENT_AI_ASYNC_MULTIPAGE_ENABLED": "yes"},
            {"DOCUMENT_AI_ASYNC_MULTIPAGE_ENABLED": "unknown"},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(select_ocr_provider(
                    self.settings | changes, _pdf(), mime_type="application/pdf",
                ))

    def test_rejects_multi_page_encrypted_mislabeled_malformed_and_oversized_inputs(self):
        for mime, contents in (
            ("application/pdf", _pdf(2)),
            ("application/pdf", _pdf(encrypted=True)),
            ("application/pdf", b"synthetic-not-pdf"),
            ("application/pdf", b""),
            ("application/pdf", b"\x00" * (2 * 1024 * 1024 + 1)),
            ("image/jpeg", _image("PNG")),
            ("image/gif", _image("GIF")),
            ("image/png", _image("PNG", size=(4_001, 4_000))),
        ):
            with self.subTest(mime=mime, byte_count=len(contents)):
                self.assertIsNone(select_ocr_provider(self.settings, contents, mime_type=mime))

    def test_out_of_scope_is_reported_without_inspecting_bytes(self):
        from app.ai.azure_document_intelligence import validate_azure_layout_input

        settings = self.settings | {"NEXA_AZURE_STAGING_PROFILE": "hybrid"}
        with patch(
            "app.ai.azure_document_intelligence.validate_azure_layout_input",
            wraps=validate_azure_layout_input,
        ) as validator:
            status = classify_ocr_candidate(settings, b"synthetic-not-pdf", mime_type="application/pdf")
        self.assertIs(status, OcrCandidateStatus.OUT_OF_SCOPE)
        validator.assert_not_called()

    def test_unsupported_value_is_fixed_and_does_not_expose_input(self):
        status = classify_ocr_candidate(
            self.settings, b"synthetic-private-payload", mime_type="synthetic/private-value",
        )
        self.assertIs(status, OcrCandidateStatus.UNSUPPORTED_INPUT)
        self.assertEqual(str(status), "unsupported_input")

    def test_supported_document_is_only_an_eligible_candidate(self):
        status = classify_ocr_candidate(self.settings, _pdf(), mime_type="application/pdf")
        self.assertIs(status, OcrCandidateStatus.ELIGIBLE_CANDIDATE)
        self.assertEqual(str(status), "eligible_candidate")

    def test_unexpected_parser_error_is_not_reported_as_eligibility(self):
        with (
            patch(
                "app.ai.azure_document_intelligence.validate_azure_layout_input",
                side_effect=RuntimeError("synthetic unexpected fault"),
            ),
            self.assertRaises(RuntimeError),
        ):
            classify_ocr_candidate(self.settings, _pdf(), mime_type="application/pdf")

    def test_rejects_multiple_png_frames(self):
        with (
            Image.new("RGB", size=(8, 8), color="white") as first,
            Image.new("RGB", size=(8, 8), color="black") as second,
            BytesIO() as buffer,
        ):
            first.save(buffer, format="PNG", save_all=True, append_images=[second])
            self.assertIsNone(
                select_ocr_provider(self.settings, buffer.getvalue(), mime_type="image/png")
            )
