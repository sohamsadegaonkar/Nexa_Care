"""Synthetic, decodable provider sources and a hash-checking scanner double."""

import hashlib
import io
from unittest.mock import patch

from pypdf import PdfWriter

from app.security.patient_source_malware_scanner import (
    MalwareScanOutcome,
    MalwareScanResult,
)


def synthetic_pdf(label: str = "synthetic") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": label})
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


PDF = synthetic_pdf()
PDF_HASH = hashlib.sha256(PDF).hexdigest()


class SyntheticScanner:
    def __init__(self, outcome=MalwareScanOutcome.CLEAN, *, mismatch=False):
        self.outcome = outcome
        self.mismatch = mismatch
        self.calls = []

    async def scan(self, data, *, content_hash, mime_type):
        self.calls.append(data)
        assert content_hash == hashlib.sha256(data).hexdigest()
        return MalwareScanResult(
            self.outcome, "0" * 64 if self.mismatch else content_hash
        )


def scanner_patch(scanner=None):
    return patch(
        "app.services.patient_external_record_source_safety.get_patient_source_malware_scanner",
        new=lambda: scanner or SyntheticScanner(),
    )
