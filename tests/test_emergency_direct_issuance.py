"""The retired UUID issuer cannot disclose whether a named patient exists."""

import inspect
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.v2 import consent_routes as routes


@pytest.mark.asyncio
async def test_direct_issue_denies_even_an_admitted_clinician_without_patient_lookup():
    app = FastAPI()
    app.include_router(routes.router)
    endpoint = routes.issue_break_glass_consent_route
    dependency = inspect.signature(endpoint).parameters["provider"].default.dependency

    async def admitted():
        return object()  # No patient, facility or session values should be accessed.

    app.dependency_overrides[dependency] = admitted
    patient = str(uuid4())
    old_request = {
        "patient_id": patient,
        "reason_code": "LIFE_THREATENING_EMERGENCY",
        "justification": "Synthetic emergency requiring immediate assistance.",
    }
    cases = [
        old_request,
        {**old_request, "patient_id": str(uuid4()), "hospital_id": str(uuid4())},
        {**old_request, "provider_id": str(uuid4()), "role": "clinician"},
        {**old_request, "discovery_handle": "expired" * 7},
        {**old_request, "patient_id": "malformed"},
        {},
        old_request,
    ]
    with (
        patch.object(routes, "PatientDiscoveryService") as discovery,
        patch.object(routes, "_issue_break_glass_for_patient", new_callable=AsyncMock) as issue,
        patch.object(routes, "issue_break_glass", new_callable=AsyncMock) as mint,
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for body in cases:
                response = await client.post("/api/v2/consent/break-glass/issue", json=body)
                assert response.status_code == 403
                assert response.json() == {"detail": {"error_code": "BREAK_GLASS_DISCOVERY_REQUIRED"}}
        discovery.assert_not_called()
        issue.assert_not_called()
        mint.assert_not_called()
