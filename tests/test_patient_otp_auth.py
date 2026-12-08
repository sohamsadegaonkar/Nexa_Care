from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import jwt
import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db_session
from app.core.supabase import get_supabase_client as real_get_supabase_client
from app.core.rate_limiter import OtpRateLimitBackendUnavailable, OtpRateLimitExceeded
from app.main import app
from app.services.patient_auth_service import (
    claim_device_enrollment_token,
    decode_patient_access_token,
    finalize_device_enrollment_token,
    issue_device_enrollment_token,
    issue_patient_access_token,
    normalize_indian_phone,
)
from app.services.patient_session_authority import PatientSessionAuthorityUnavailable

client = TestClient(app)
JWT_SECRET = "patient-test-secret-that-is-at-least-32-characters"
SESSION_A = "session-a-authority-1234567890"
SESSION_B = "session-b-authority-1234567890"


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def setex(self, key: str, _ttl: int, value: str) -> bool:
        self.values[key] = value
        return True

    def get(self, key: str):
        return self.values.get(key)

    def set(
        self, key: str, value: str, *, nx: bool = False, ex: int | None = None
    ) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    def delete(self, *keys: str) -> int:
        count = 0
        for key in keys:
            count += int(self.values.pop(key, None) is not None)
        return count


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("8000000001", "+918000000001"),
        ("91 80000 00001", "+918000000001"),
        ("+91-80000-00001", "+918000000001"),
    ],
)
def test_indian_phone_normalization(raw: str, expected: str) -> None:
    assert normalize_indian_phone(raw) == expected


@pytest.mark.parametrize("raw", ["123", "+14155552671", "5975073895", "not-a-phone"])
def test_invalid_phone_rejected(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_indian_phone(raw)


def test_patient_jwt_claims_and_tamper_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATIENT_JWT_SECRET", JWT_SECRET)
    token, _ = issue_patient_access_token("patient-1", "supabase-user-1")
    claims = decode_patient_access_token(token)
    assert claims is not None
    assert claims["sub"] == "patient-1"
    assert claims["actor_type"] == "patient"
    assert claims["auth_method"] == "phone_otp"
    assert decode_patient_access_token(token + "tampered") is None


def test_expired_patient_jwt_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATIENT_JWT_SECRET", JWT_SECRET)
    expired = jwt.encode(
        {
            "sub": "p",
            "patient_id": "p",
            "actor_type": "patient",
            "auth_method": "phone_otp",
            "exp": 1,
        },
        JWT_SECRET,
        algorithm="HS256",
    )
    assert decode_patient_access_token(expired) is None


@pytest.mark.asyncio
async def test_enrollment_token_scope_session_binding_expiry_and_replay() -> None:
    redis = FakeRedis()
    active_session = AsyncMock(return_value={"status": "active"})
    with (
        patch(
            "app.services.patient_auth_service.get_redis_client", return_value=redis
        ),
        patch(
            "app.services.patient_auth_service.resolve_patient_session_id",
            new=active_session,
        ),
    ):
        token = await issue_device_enrollment_token("patient-1", SESSION_A)
        stored = next(
            value for key, value in redis.values.items() if "claim" not in key
        )
        stored_payload = json.loads(stored)
        assert stored_payload["scope"] == "device_enrollment"
        assert stored_payload["auth_session_id"] == SESSION_A

        assert (
            await claim_device_enrollment_token(token, "patient-2", SESSION_A) is None
        )
        assert (
            await claim_device_enrollment_token(token, "patient-1", SESSION_B) is None
        )
        assert await claim_device_enrollment_token(token, "patient-1", None) is None

        claim = await claim_device_enrollment_token(token, "patient-1", SESSION_A)
        assert claim is not None
        assert await finalize_device_enrollment_token(
            token, claim, patient_id="patient-1", auth_session_id=SESSION_A
        )
        assert (
            await claim_device_enrollment_token(token, "patient-1", SESSION_A) is None
        )

        expired = await issue_device_enrollment_token("patient-1", SESSION_B)
        redis.values.clear()
        assert (
            await claim_device_enrollment_token(expired, "patient-1", SESSION_B) is None
        )


def _allow_rate_limits():
    return patch(
        "app.api.v2.auth_routes._otp_rate_limiter.check",
        new=AsyncMock(return_value=None),
    )


def test_otp_send_is_generic_and_disables_user_creation() -> None:
    auth = MagicMock()
    supabase = SimpleNamespace(auth=auth)
    check = AsyncMock(return_value=None)
    with (
        patch("app.api.v2.auth_routes._otp_rate_limiter.check", new=check),
        patch("app.api.v2.auth_routes.get_supabase_client", return_value=supabase),
    ):
        response = client.post("/api/v2/auth/otp/send", json={"phone": "8000000001"})
    assert response.status_code == 200
    assert response.json() == {
        "message": "If this phone is registered, an OTP will be sent."
    }
    auth.sign_in_with_otp.assert_called_once_with(
        {"phone": "+918000000001", "options": {"should_create_user": False}}
    )
    assert check.await_args.kwargs["action"] == "send"
    assert check.await_args.kwargs["normalized_phone"] == "+918000000001"


def test_otp_send_rate_limit() -> None:
    with patch(
        "app.api.v2.auth_routes._otp_rate_limiter.check",
        new=AsyncMock(side_effect=OtpRateLimitExceeded("limited")),
    ):
        response = client.post("/api/v2/auth/otp/send", json={"phone": "8000000001"})
    assert response.status_code == 429


def test_otp_redis_failure_is_fail_closed_at_route() -> None:
    with patch(
        "app.api.v2.auth_routes._otp_rate_limiter.check",
        new=AsyncMock(side_effect=OtpRateLimitBackendUnavailable("down")),
    ):
        response = client.post("/api/v2/auth/otp/send", json={"phone": "8000000001"})
    assert response.status_code == 503


def test_otp_send_unknown_phone_remains_generic() -> None:
    error = RuntimeError("user missing")
    error.status = 400
    auth = MagicMock()
    auth.sign_in_with_otp.side_effect = error
    with (
        _allow_rate_limits(),
        patch(
            "app.api.v2.auth_routes.get_supabase_client",
            return_value=SimpleNamespace(auth=auth),
        ),
    ):
        response = client.post("/api/v2/auth/otp/send", json={"phone": "8000000001"})
    assert response.status_code == 200
    assert "registered" in response.json()["message"]


def test_successful_otp_verification_creates_live_session_before_enrollment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATIENT_JWT_SECRET", JWT_SECRET)
    patient = SimpleNamespace(patient_uuid=UUID("123e4567-e89b-12d3-a456-426614174001"))
    identity = SimpleNamespace(patient_id=patient.patient_uuid, revoked_at=None)
    db = AsyncMock()
    db.scalar.side_effect = [identity, patient]
    app.dependency_overrides[get_db_session] = lambda: db
    auth = MagicMock()
    auth.verify_otp.return_value = SimpleNamespace(
        user=SimpleNamespace(phone="+918000000001", id="supabase-user-1"),
        session=SimpleNamespace(access_token="supabase-session-token"),
    )
    access_token, expires_at = issue_patient_access_token(
        str(patient.patient_uuid),
        "supabase-user-1",
        session_id=SESSION_A,
        session_epoch=0,
    )
    issue_session = AsyncMock(return_value=(access_token, expires_at, SESSION_A))
    issue_enrollment = AsyncMock(return_value="enroll-token")
    try:
        with (
            _allow_rate_limits(),
            patch(
                "app.api.v2.auth_routes.get_supabase_client",
                return_value=SimpleNamespace(auth=auth),
            ),
            patch(
                "app.api.v2.auth_routes.issue_patient_access_session",
                new=issue_session,
            ),
            patch(
                "app.api.v2.auth_routes.issue_device_enrollment_token",
                new=issue_enrollment,
            ),
            patch(
                "app.services.patient_device_recovery_transactions.patient_has_device_history",
                new=AsyncMock(return_value=False),
            ),
        ):
            response = client.post(
                "/api/v2/auth/otp/verify",
                json={"phone": "8000000001", "otp": "123456"},
            )
    finally:
        app.dependency_overrides.pop(get_db_session, None)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["patient_id"] == str(patient.patient_uuid)
    assert body["device_enrollment_token"] == "enroll-token"
    assert body["device_authority_state"] == "bootstrap_enrollment"
    claims = decode_patient_access_token(body["access_token"])
    assert claims is not None
    assert claims["patient_id"] == body["patient_id"]
    assert claims["sid"] == SESSION_A
    assert claims["session_epoch"] == 0
    issue_session.assert_awaited_once_with(str(patient.patient_uuid), "supabase-user-1")
    issue_enrollment.assert_awaited_once_with(str(patient.patient_uuid), SESSION_A)
    compiled_queries = " ".join(str(call.args[0]) for call in db.scalar.call_args_list)
    assert "patient_auth_identities.provider_subject" in compiled_queries
    assert "WHERE patients.phone" not in compiled_queries


@pytest.mark.asyncio
async def test_existing_device_history_does_not_mint_bootstrap_authority() -> None:
    from app.api.v2 import auth_routes

    issue_enrollment = AsyncMock(return_value="must-not-be-issued")
    with (
        patch(
            "app.services.patient_device_recovery_transactions.patient_has_device_history",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "app.api.v2.auth_routes.issue_device_enrollment_token",
            new=issue_enrollment,
        ),
    ):
        enrollment_token, authority_state = await auth_routes._patient_device_login_authority(
            AsyncMock(),
            patient_id="123e4567-e89b-12d3-a456-426614174001",
            session_id=SESSION_A,
        )
    assert enrollment_token is None
    assert authority_state == "existing_device_required"
    issue_enrollment.assert_not_awaited()


def test_otp_verification_fails_closed_when_session_authority_is_unavailable() -> None:
    patient = SimpleNamespace(patient_uuid=UUID("123e4567-e89b-12d3-a456-426614174001"))
    identity = SimpleNamespace(patient_id=patient.patient_uuid, revoked_at=None)
    db = AsyncMock()
    db.scalar.side_effect = [identity, patient]
    app.dependency_overrides[get_db_session] = lambda: db
    auth = MagicMock()
    auth.verify_otp.return_value = SimpleNamespace(
        user=SimpleNamespace(phone="+918000000001", id="supabase-user-1"),
        session=SimpleNamespace(access_token="supabase-session-token"),
    )
    try:
        with (
            _allow_rate_limits(),
            patch(
                "app.api.v2.auth_routes.get_supabase_client",
                return_value=SimpleNamespace(auth=auth),
            ),
            patch(
                "app.api.v2.auth_routes.issue_patient_access_session",
                new=AsyncMock(
                    side_effect=PatientSessionAuthorityUnavailable("redis down")
                ),
            ),
        ):
            response = client.post(
                "/api/v2/auth/otp/verify",
                json={"phone": "8000000001", "otp": "123456"},
            )
    finally:
        app.dependency_overrides.pop(get_db_session, None)
    assert response.status_code == 503
    assert response.json()["detail"] == {
        "error_code": "PATIENT_SESSION_AUTHORITY_UNAVAILABLE",
        "retryable": True,
    }


@pytest.mark.parametrize("status_code", [400, 401])
def test_invalid_or_expired_otp(status_code: int) -> None:
    error = RuntimeError("provider details must stay private")
    error.status = status_code
    auth = MagicMock()
    auth.verify_otp.side_effect = error
    with (
        _allow_rate_limits(),
        patch(
            "app.api.v2.auth_routes.get_supabase_client",
            return_value=SimpleNamespace(auth=auth),
        ),
    ):
        response = client.post(
            "/api/v2/auth/otp/verify",
            json={"phone": "8000000001", "otp": "123456"},
        )
    assert response.status_code == 401
    assert "provider details" not in response.text


def test_matching_phone_without_identity_mapping_is_rejected() -> None:
    db = AsyncMock()
    db.scalar.return_value = None
    app.dependency_overrides[get_db_session] = lambda: db
    auth = MagicMock()
    auth.verify_otp.return_value = SimpleNamespace(
        user=SimpleNamespace(phone="+918000000001", id="supabase-user-1"),
        session=SimpleNamespace(access_token="supabase-session-token"),
    )
    try:
        with (
            _allow_rate_limits(),
            patch(
                "app.api.v2.auth_routes.get_supabase_client",
                return_value=SimpleNamespace(auth=auth),
            ),
        ):
            response = client.post(
                "/api/v2/auth/otp/verify",
                json={"phone": "8000000001", "otp": "123456"},
            )
    finally:
        app.dependency_overrides.pop(get_db_session, None)
    assert response.status_code == 403


def test_revoked_identity_mapping_is_rejected() -> None:
    db = AsyncMock()
    # The query requires revoked_at IS NULL, so a revoked row resolves as absent.
    db.scalar.return_value = None
    app.dependency_overrides[get_db_session] = lambda: db
    auth = MagicMock()
    auth.verify_otp.return_value = SimpleNamespace(
        user=SimpleNamespace(phone="+918000000001", id="revoked-subject"),
        session=SimpleNamespace(access_token="supabase-session-token"),
    )
    try:
        with (
            _allow_rate_limits(),
            patch(
                "app.api.v2.auth_routes.get_supabase_client",
                return_value=SimpleNamespace(auth=auth),
            ),
        ):
            response = client.post(
                "/api/v2/auth/otp/verify",
                json={"phone": "8000000001", "otp": "123456"},
            )
    finally:
        app.dependency_overrides.pop(get_db_session, None)
    assert response.status_code == 403
    assert "revoked_at IS NULL" in str(db.scalar.call_args.args[0])


def test_deleted_or_missing_mapped_patient_is_rejected() -> None:
    patient_id = UUID("123e4567-e89b-12d3-a456-426614174001")
    db = AsyncMock()
    db.scalar.side_effect = [
        SimpleNamespace(patient_id=patient_id, revoked_at=None),
        None,
    ]
    app.dependency_overrides[get_db_session] = lambda: db
    auth = MagicMock()
    auth.verify_otp.return_value = SimpleNamespace(
        user=SimpleNamespace(phone="+918000000001", id="supabase-user-1"),
        session=SimpleNamespace(access_token="supabase-session-token"),
    )
    try:
        with (
            _allow_rate_limits(),
            patch(
                "app.api.v2.auth_routes.get_supabase_client",
                return_value=SimpleNamespace(auth=auth),
            ),
        ):
            response = client.post(
                "/api/v2/auth/otp/verify",
                json={"phone": "8000000001", "otp": "123456"},
            )
    finally:
        app.dependency_overrides.pop(get_db_session, None)
    assert response.status_code == 403
    assert "patients.is_deleted IS false" in str(db.scalar.call_args_list[1].args[0])


def test_otp_paths_are_in_openapi_and_provider_mfa_remains_registered() -> None:
    paths = app.openapi()["paths"]
    assert "/api/v2/auth/otp/send" in paths
    assert "/api/v2/auth/otp/verify" in paths
    assert "/api/v2/auth/patient/logout" in paths
    assert "/api/v2/auth/patient/logout-all" in paths
    assert "/api/v2/auth/login" in paths
    assert "/api/v2/auth/mfa/verify" in paths


def test_azure_staging_signin_honors_allowlist_and_never_calls_legacy_client(monkeypatch):
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("NEXA_AZURE_STAGING_PROFILE", "azure-only")
    monkeypatch.setenv("STAGING_OTP_PHONE_ALLOWLIST", "+918000000001")
    with (
        _allow_rate_limits(),
        patch("app.api.v2.auth_routes.send_existing_user_otp") as send,
        patch("app.api.v2.auth_routes.get_supabase_client", side_effect=AssertionError("legacy")),
    ):
        blocked = client.post("/api/v2/auth/otp/send", json={"phone": "8000000002"})
        assert blocked.status_code == 403
        send.assert_not_called()
        allowed = client.post("/api/v2/auth/otp/send", json={"phone": "8000000001"})
        assert allowed.status_code == 200
        send.assert_called_once_with("+918000000001")


def test_azure_staging_verified_but_unlinked_subject_cannot_get_nexa_session(monkeypatch):
    from app.core.azure_staging_phone_auth import VerifiedPhone

    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("NEXA_AZURE_STAGING_PROFILE", "azure-only")
    monkeypatch.setenv("STAGING_OTP_PHONE_ALLOWLIST", "+918000000001")
    db = AsyncMock()
    db.scalar.return_value = None
    subject = "84d9ce07-2b13-42ac-a315-5609549e4111"
    app.dependency_overrides[get_db_session] = lambda: db
    try:
        with (
            _allow_rate_limits(),
            patch("app.api.v2.auth_routes.verify_existing_user_otp",
                  return_value=VerifiedPhone("+918000000001", subject)),
            patch("app.api.v2.auth_routes.get_supabase_client", side_effect=AssertionError("legacy")),
            patch("app.api.v2.auth_routes.issue_patient_access_session", new_callable=AsyncMock) as issue,
        ):
            denied = client.post("/api/v2/auth/otp/verify", json={"phone": "8000000001", "otp": "123456"})
            assert denied.status_code == 403
            issue.assert_not_awaited()
        db.scalar.assert_awaited_once()
        check = db.scalar.call_args.args[0]
        assert subject in check.compile().params.values()
        assert "revoked_at IS NULL" in str(check)
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_azure_staging_legacy_client_is_denied_even_if_already_cached(monkeypatch):
    from app.core import supabase

    monkeypatch.setenv("NEXA_AZURE_STAGING_PROFILE", "hybrid")
    legacy = MagicMock()
    with (
        patch.object(supabase, "get_supabase_config", return_value=SimpleNamespace(url="unused", key="unused")),
        patch.object(supabase, "create_client", return_value=legacy) as create,
    ):
        supabase._get_legacy_supabase_client.cache_clear()
        try:
            assert real_get_supabase_client() is legacy
            monkeypatch.setenv("NEXA_AZURE_STAGING_PROFILE", "azure-only")
            with pytest.raises(RuntimeError, match="^AZURE_STAGING_LEGACY_SUPABASE_DISABLED$"):
                real_get_supabase_client()
            create.assert_called_once()
        finally:
            supabase._get_legacy_supabase_client.cache_clear()


def test_azure_staging_linked_subject_receives_nexa_session(monkeypatch):
    import json
    from app.core import azure_staging_phone_auth

    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("NEXA_AZURE_STAGING_PROFILE", "azure-only")
    monkeypatch.setenv("STAGING_OTP_PHONE_ALLOWLIST", "+918000000001")
    monkeypatch.setenv("NEXA_STAGING_AUTH_PROJECT_REF", "a" * 20)
    monkeypatch.setenv("NEXA_STAGING_AUTH_PUBLISHABLE_KEY", "sb_publishable_" + "b" * 20)
    monkeypatch.setenv("PATIENT_JWT_SECRET", JWT_SECRET)
    subject = "84d9ce07-2b13-42ac-a315-5609549e4111"
    patient = SimpleNamespace(patient_uuid=UUID("123e4567-e89b-12d3-a456-426614174001"))
    db = AsyncMock()
    db.scalar.side_effect = [SimpleNamespace(patient_id=patient.patient_uuid, revoked_at=None), patient]
    token, expires = issue_patient_access_token(
        str(patient.patient_uuid), subject, session_id=SESSION_A, session_epoch=0,
    )
    issue_session = AsyncMock(return_value=(token, expires, SESSION_A))
    transport = MagicMock()
    transport.getresponse.return_value = SimpleNamespace(
        status=200,
        read=lambda _: json.dumps({
            "access_token": "provider-only-token",
            "user": {"id": subject, "phone": "+918000000001"},
        }).encode(),
    )
    app.dependency_overrides[get_db_session] = lambda: db
    try:
        with (
            _allow_rate_limits(),
            patch.object(azure_staging_phone_auth, "HTTPSConnection", return_value=transport) as connect,
            patch("app.api.v2.auth_routes.get_supabase_client", side_effect=AssertionError("legacy")),
            patch("app.api.v2.auth_routes.issue_patient_access_session", new=issue_session),
            patch("app.api.v2.auth_routes.issue_device_enrollment_token",
                  new=AsyncMock(return_value="synthetic-enrollment")),
            patch("app.services.patient_device_recovery_transactions.patient_has_device_history",
                  new=AsyncMock(return_value=False)),
        ):
            sent = client.post("/api/v2/auth/otp/send", json={"phone": "8000000001"})
            verified = client.post("/api/v2/auth/otp/verify", json={"phone": "8000000001", "otp": "123456"})
            assert sent.status_code == verified.status_code == 200
            assert connect.call_count == 2
            assert all(call.args == ("a" * 20 + ".supabase.co",) for call in connect.call_args_list)
            requests = transport.request.call_args_list
            assert [call.args for call in requests] == [("POST", "/auth/v1/otp"), ("POST", "/auth/v1/verify")]
            assert json.loads(requests[0].kwargs["body"])["create_user"] is False
            assert transport.close.call_count == 2
    finally:
        app.dependency_overrides.pop(get_db_session, None)
    body = verified.json()
    assert "provider-only-token" not in verified.text
    assert body["device_authority_state"] == "bootstrap_enrollment"
    assert body["device_enrollment_token"] == "synthetic-enrollment"
    claims = decode_patient_access_token(body["access_token"])
    assert claims is not None and claims["sid"] == SESSION_A
    assert claims["patient_id"] == str(patient.patient_uuid)
    issue_session.assert_awaited_once_with(str(patient.patient_uuid), subject)
