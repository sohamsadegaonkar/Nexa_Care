"""Restore the real registry gate under the blanket unit fixture."""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, Request

from app.api.v2 import fhir_routes, patient_routes
from app.core import consent_gate
from app.models.erasure_tombstone import ErasureStatus
from app.services.crypto_kms import EncryptionProvider
from tests.registered_routes import registered_routes
from tests.test_emergency_summary import (
    _break_glass_capability,
    sample_provider_context,
)

pytestmark = pytest.mark.asyncio
_REAL_GATE = EncryptionProvider._check_erasure_registry


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(
        EncryptionProvider, "_check_erasure_registry", staticmethod(_REAL_GATE)
    )
    audit = AsyncMock(return_value=None)
    monkeypatch.setattr(consent_gate, "append_audit_log_or_503", audit)
    return audit


def registry_row(status):
    row = MagicMock()
    row.scalar_one_or_none.return_value = status
    return row


@pytest.mark.parametrize(
    "state", [s.value for s in ErasureStatus] + ["unexpected", "offline"]
)
async def test_all_blocks_deny_before_export_and_emergency_reads(
    registry, monkeypatch, state
):
    provider = sample_provider_context()
    pid = uuid.uuid4()
    db = AsyncMock()
    if state == "offline":
        db.execute.side_effect = ConnectionError("synthetic-detail")
    else:
        db.execute.return_value = registry_row(state)
    token = _break_glass_capability(provider, str(pid), ["vitals"])
    monkeypatch.setattr(
        patient_routes.consent_engine, "validate", AsyncMock(return_value=token)
    )
    summary, fetch = AsyncMock(), AsyncMock()
    monkeypatch.setattr(patient_routes, "build_emergency_summary", summary)
    monkeypatch.setattr(fhir_routes, "_fetch_clinical_records", fetch)
    with pytest.raises(HTTPException) as emergency:
        await patient_routes.get_emergency_summary(pid, "synthetic", provider, db)
    with pytest.raises(HTTPException) as export:
        await fhir_routes.export_fhir_bundle(pid, provider, provider, db)
    expected = 503 if state in {"unexpected", "offline"} else 410
    for error in (emergency, export):
        assert error.value.status_code == expected
        assert str(pid) not in str(error.value.detail)
        assert "synthetic-detail" not in str(error.value.detail)
    summary.assert_not_awaited()
    fetch.assert_not_awaited()
    assert registry.await_count == 2
    assert all(
        c.kwargs["event_type"] == "PATIENT_RECORD_VIEW_FAILED"
        for c in registry.await_args_list
    )


@pytest.mark.parametrize("failure", ["query", "late_erasure", "ledger"])
async def test_emergency_preparation_must_finish_before_success(
    registry, monkeypatch, failure
):
    provider = sample_provider_context()
    pid = uuid.uuid4()
    token = _break_glass_capability(provider, str(pid), ["vitals"])
    monkeypatch.setattr(
        patient_routes.consent_engine, "validate", AsyncMock(return_value=token)
    )
    db = AsyncMock()
    db.execute.side_effect = [
        registry_row(None),
        registry_row("requested" if failure == "late_erasure" else None),
    ]
    summary = AsyncMock(
        return_value=SimpleNamespace(
            patient_id=str(pid), categories={}, retrieved_at=datetime.now(timezone.utc)
        )
    )
    if failure == "query":
        summary.side_effect = HTTPException(503, detail="unavailable")
    audit = AsyncMock(side_effect=HTTPException(503, detail="unavailable"))
    monkeypatch.setattr(patient_routes, "build_emergency_summary", summary)
    monkeypatch.setattr(patient_routes, "append_audit_log_or_503", audit)
    with pytest.raises(HTTPException) as denied:
        await patient_routes.get_emergency_summary(pid, "synthetic", provider, db)
    assert denied.value.status_code == (410 if failure == "late_erasure" else 503)
    summary.assert_awaited_once()
    assert audit.await_count == int(failure == "ledger")


@pytest.mark.parametrize(
    "state", [None, "requested", "unknown", "operator_action_required"]
)
async def test_missing_erasure_evidence_cannot_record_success(monkeypatch, state):
    provider = sample_provider_context()
    pid = uuid.uuid4()
    db, kms = AsyncMock(), AsyncMock()
    evidence = (
        None
        if state is None
        else SimpleNamespace(
            status=state,
            assurance_level="active_access_blocked",
            wrapping_key_type="shared",
            retry_required=False,
            operator_action_required=False,
        )
    )
    db.execute.return_value = registry_row(evidence)
    kms.destroy_dek.return_value = True
    audit = AsyncMock(return_value=None)
    monkeypatch.setattr("app.observability.audit_ledger.append_audit_log_or_503", audit)
    cleanup = AsyncMock(return_value=0)
    monkeypatch.setattr(
        patient_routes, "delete_patient_external_record_sources", cleanup
    )
    request = patient_routes.ErasureRequest(
        confirmation=f"ERASE-{pid}", reason="private-synthetic"
    )
    response = await patient_routes.erase_patient_data(
        pid, request, provider, db, kms=kms
    )
    cleanup.assert_not_awaited()
    assert (
        audit.await_args.kwargs["metadata"]["patient_external_source_cleanup"]
        == "not_attempted"
    )
    assert response.operator_action_required
    assert not response.historical_backup_irrecoverability_proven
    assert [c.kwargs["status"] for c in audit.await_args_list] == [
        "STARTED",
        "OPERATOR_ACTION_REQUIRED",
    ]
    assert "private-synthetic" not in str(audit.await_args_list)


async def test_inventory_requires_one_consistent_patient_reference(monkeypatch):
    provider = sample_provider_context()
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    validate = AsyncMock()
    monkeypatch.setattr(consent_gate, "validate_consent_for_patient", validate)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path_params": {},
            "headers": [(b"x-patient-id", first.encode())],
            "query_string": f"patient_id={second}".encode(),
        }
    )
    with pytest.raises(HTTPException) as conflict:
        await consent_gate.require_consent("clinical_summary")(
            request, provider, "synthetic", AsyncMock()
        )
    assert conflict.value.status_code == 403
    validate.assert_not_awaited()


async def test_record_routes_keep_the_final_audit_wrapper():
    from app.main import app

    protected = [
        route
        for route in registered_routes(app)
        if "GET" in (getattr(route, "methods", None) or set())
        and any(
            getattr(dep.call, "__name__", "") in {"_consent_gate", "_self_access_gate"}
            for dep in getattr(getattr(route, "dependant", None), "dependencies", ())
        )
    ]
    assert len(protected) >= 13
    assert all(
        isinstance(
            getattr(route, "original_route", route), consent_gate.RecordReadRoute
        )
        for route in protected
    )
