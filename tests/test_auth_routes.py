"""Tests for provider-centric auth routes and bearer dependency."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import uuid
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from fastapi import HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials

from app.api.v2.auth_routes import (
    ProviderLoginMfaRequiredResponse,
    ProviderLoginRequest,
    ProviderMfaVerifyRequest,
    ProviderWebMfaRequest,
    _clear_web_auth_cookies,
    _set_web_auth_cookies,
    provider_login,
    provider_mfa_verify,
    provider_refresh,
    provider_web_login,
    provider_web_mfa_verify,
)
from app.core.dependencies import get_current_provider
from app.core.request_context import trace_id_var
from app.models.provider import AffiliationType
from app.models.provider_context import (
    AffiliationContext,
    HospitalContext,
    ProviderContext,
    ProviderIdentityContext,
)
from app.services.provider_auth_service import (
    ProviderAuthFailure,
    ProviderAuthResult,
    _consume_totp_counter,
    resolve_provider_session_context,
    verify_totp_code,
)


def run(coro):
    return asyncio.run(coro)


def set_cookie_headers(response: Response) -> list[str]:
    return [
        value.decode("latin-1")
        for key, value in response.raw_headers
        if key.lower() == b"set-cookie"
    ]


class MockRequest:
    """Minimal request stand-in for route tests."""

    def __init__(self, user_agent: str = "TestAgent/1.0", client_ip: str = "10.0.0.1"):
        self.headers = {"user-agent": user_agent}
        self.client = SimpleNamespace(host=client_ip)
        self.cookies = {}


def sample_provider_context() -> ProviderContext:
    provider_id = uuid.uuid4()
    hospital_id = uuid.uuid4()
    return ProviderContext(
        provider=ProviderIdentityContext(
            provider_id=provider_id,
            display_name="Provider",
            medical_registration_number=None,
            specialty=None,
            contact_email="provider@example.com",
        ),
        hospital=HospitalContext(
            hospital_id=hospital_id,
            facility_code="HOSP",
            display_name="Hospital",
        ),
        affiliation=AffiliationContext(
            affiliation_id=uuid.uuid4(),
            affiliation_type=AffiliationType.PERMANENT,
            department=None,
            roles=["doctor"],
            is_primary=True,
            valid_from=None,
            valid_until=None,
        ),
    )


class TestProviderLoginRoute(unittest.TestCase):
    @patch("app.api.v2.auth_routes.append_audit_log", new_callable=AsyncMock)
    @patch(
        "app.api.v2.auth_routes.issue_provider_session_token", new_callable=AsyncMock
    )
    @patch(
        "app.api.v2.auth_routes.authenticate_provider_password", new_callable=AsyncMock
    )
    def test_login_returns_bearer_token(
        self, mock_auth, mock_issue_token, mock_audit
    ) -> None:
        context = sample_provider_context()
        mock_auth.return_value = ProviderAuthResult(context)
        mock_issue_token.return_value = "session-token"
        payload = ProviderLoginRequest(
            login_identifier="provider@example.com",
            password="secret",
            hospital_id=context.hospital.hospital_id,
        )
        request = MockRequest(user_agent="TestAgent/1.0", client_ip="10.0.0.1")

        result = run(provider_login(payload, request=request, db=AsyncMock()))

        self.assertEqual(result.access_token, "session-token")
        self.assertEqual(result.token_type, "bearer")
        self.assertEqual(result.provider_uid, context.actor_uid)
        self.assertEqual(result.hospital_id, context.hospital.hospital_id)
        mock_issue_token.assert_awaited_once_with(
            context.provider.provider_id,
            user_agent="TestAgent/1.0",
            client_ip="10.0.0.1",
            mfa_verified_at=None,
        )
        self.assertEqual(
            mock_audit.await_args.kwargs["event_type"], "PROVIDER_LOGIN_SUCCEEDED"
        )

    @patch("app.api.v2.auth_routes.append_audit_log", new_callable=AsyncMock)
    @patch(
        "app.api.v2.auth_routes.authenticate_provider_password", new_callable=AsyncMock
    )
    def test_login_rejects_invalid_credentials(self, mock_auth, mock_audit) -> None:
        mock_auth.return_value = ProviderAuthResult(
            None, ProviderAuthFailure.INVALID_CREDENTIALS
        )
        payload = ProviderLoginRequest(
            login_identifier="provider@example.com", password="bad"
        )
        request = MockRequest()

        with self.assertRaises(HTTPException) as cm:
            run(provider_login(payload, request=request, db=AsyncMock()))

        self.assertEqual(cm.exception.status_code, 401)
        self.assertEqual(
            mock_audit.await_args.kwargs["event_type"], "PROVIDER_LOGIN_FAILED"
        )


class TestProviderWebCookies(unittest.TestCase):
    def test_session_and_csrf_cookies_support_cross_site_production(self) -> None:
        response = Response()

        _set_web_auth_cookies(
            response,
            "session-token",
            datetime.now(timezone.utc) + timedelta(hours=1),
        )

        cookies = set_cookie_headers(response)
        self.assertEqual(len(cookies), 2)
        for cookie in cookies:
            self.assertIn("Secure", cookie)
            self.assertIn("SameSite=none", cookie)
        session_cookie = next(
            cookie for cookie in cookies if cookie.startswith("nexa_provider_session=")
        )
        csrf_cookie = next(
            cookie for cookie in cookies if cookie.startswith("nexa_csrf=")
        )
        self.assertIn("HttpOnly", session_cookie)
        self.assertNotIn("HttpOnly", csrf_cookie)

    @patch("app.api.v2.auth_routes.provider_login", new_callable=AsyncMock)
    def test_mfa_pending_and_csrf_cookies_support_cross_site_production(
        self, mock_login
    ) -> None:
        mock_login.return_value = ProviderLoginMfaRequiredResponse(
            detail="MFA verification required",
            mfa_token="mfa-pending-token",
        )
        response = Response()

        result = run(
            provider_web_login(
                ProviderLoginRequest(
                    login_identifier="provider@example.com",
                    password="secret",
                ),
                MockRequest(),
                response,
                AsyncMock(),
            )
        )

        self.assertEqual(result.status, "mfa_required")
        cookies = set_cookie_headers(response)
        self.assertEqual(len(cookies), 2)
        for cookie in cookies:
            self.assertIn("Secure", cookie)
            self.assertIn("SameSite=none", cookie)
        pending_cookie = next(
            cookie for cookie in cookies if cookie.startswith("nexa_mfa_pending=")
        )
        csrf_cookie = next(
            cookie for cookie in cookies if cookie.startswith("nexa_csrf=")
        )
        self.assertIn("HttpOnly", pending_cookie)
        self.assertNotIn("HttpOnly", csrf_cookie)

    def test_cleared_web_cookies_retain_cross_site_security_attributes(self) -> None:
        response = Response()

        _clear_web_auth_cookies(response)

        cookies = set_cookie_headers(response)
        self.assertEqual(len(cookies), 3)
        for cookie in cookies:
            self.assertIn("Secure", cookie)
            self.assertIn("SameSite=none", cookie)


class TestGetCurrentProvider(unittest.TestCase):
    @patch(
        "app.core.dependencies.authenticate_provider_session", new_callable=AsyncMock
    )
    def test_bearer_token_returns_provider_context(self, mock_auth) -> None:
        context = sample_provider_context()
        mock_auth.return_value = ProviderAuthResult(context)
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="token")
        request = MockRequest(user_agent="TestAgent/1.0", client_ip="10.0.0.1")

        result = run(
            get_current_provider(
                request=request,
                credentials=credentials,
                hospital_id=None,
                db=AsyncMock(),
            )
        )

        self.assertEqual(result.provider, context.provider)
        self.assertEqual(result.hospital, context.hospital)
        self.assertEqual(result.affiliation, context.affiliation)
        self.assertIsNotNone(result.session_binding)
        mock_auth.assert_awaited_once()
        _, kwargs = mock_auth.await_args
        self.assertEqual(kwargs["user_agent"], "TestAgent/1.0")
        self.assertEqual(kwargs["client_ip"], "10.0.0.1")

    @patch("app.core.dependencies.append_audit_log", new_callable=AsyncMock)
    def test_missing_bearer_token_rejects(self, mock_audit) -> None:
        with self.assertRaises(HTTPException) as cm:
            run(
                get_current_provider(
                    request=MockRequest(),
                    credentials=None,
                    hospital_id=None,
                    db=AsyncMock(),
                )
            )

        self.assertEqual(cm.exception.status_code, 401)
        self.assertEqual(mock_audit.await_args.kwargs["status"], "MISSING_TOKEN")


class TestProviderRefresh(unittest.TestCase):
    @patch("app.api.v2.auth_routes.append_audit_log", new_callable=AsyncMock)
    @patch(
        "app.api.v2.auth_routes.refresh_provider_session_token", new_callable=AsyncMock
    )
    def test_refresh_rebinds_and_returns_new_token(
        self, mock_refresh, mock_audit
    ) -> None:
        context = sample_provider_context()
        mock_refresh.return_value = "refreshed-token"
        credentials = HTTPAuthorizationCredentials(
            scheme="Bearer", credentials="old-token"
        )

        result = run(
            provider_refresh(
                request=MockRequest(user_agent="NewAgent/2.0", client_ip="10.0.0.2"),
                credentials=credentials,
                provider=context,
            )
        )

        self.assertEqual(result.access_token, "refreshed-token")
        self.assertEqual(result.token_type, "bearer")
        mock_refresh.assert_awaited_once_with(
            "old-token",
            user_agent="NewAgent/2.0",
            client_ip="10.0.0.2",
        )
        self.assertEqual(
            mock_audit.await_args.kwargs["event_type"], "PROVIDER_SESSION_REFRESH"
        )


class TestMfaFlow(unittest.TestCase):
    @patch("app.api.v2.auth_routes.append_audit_log", new_callable=AsyncMock)
    @patch(
        "app.api.v2.auth_routes.authenticate_provider_password", new_callable=AsyncMock
    )
    def test_login_with_mfa_returns_pending_token(self, mock_auth, mock_audit) -> None:
        mock_auth.return_value = ProviderAuthResult(
            None,
            ProviderAuthFailure.MFA_REQUIRED,
            mfa_pending_token="mfa-pending-token",
        )
        payload = ProviderLoginRequest(
            login_identifier="provider@example.com", password="secret"
        )
        request = MockRequest()

        result = run(provider_login(payload, request=request, db=AsyncMock()))

        self.assertEqual(result.mfa_token, "mfa-pending-token")
        self.assertEqual(
            mock_audit.await_args.kwargs["event_type"], "PROVIDER_MFA_REQUIRED"
        )

    @patch("app.api.v2.auth_routes.append_audit_log", new_callable=AsyncMock)
    @patch(
        "app.api.v2.auth_routes.activate_provider_mfa_session", new_callable=AsyncMock
    )
    @patch(
        "app.api.v2.auth_routes.issue_provider_session_token", new_callable=AsyncMock
    )
    @patch("app.api.v2.auth_routes.complete_mfa_login", new_callable=AsyncMock)
    def test_mfa_verify_issues_bearer_token(
        self, mock_complete, mock_issue, mock_activate, mock_audit
    ) -> None:
        context = sample_provider_context()
        mock_complete.return_value = ProviderAuthResult(context)
        steps = []

        async def record(**kwargs):
            steps.append(kwargs["event_type"])
            return True

        async def issue(*args, **kwargs):
            steps.append("stage")
            return "final-session-token"

        async def activate(*args):
            steps.append("activate")
            return True

        mock_audit.side_effect = record
        mock_issue.side_effect = issue
        mock_activate.side_effect = activate
        payload = ProviderMfaVerifyRequest(
            mfa_token="mfa-pending-token", totp_code="123456"
        )
        request = MockRequest(user_agent="TestAgent/1.0", client_ip="10.0.0.1")

        result = run(provider_mfa_verify(payload, request=request, db=AsyncMock()))

        self.assertEqual(result.access_token, "final-session-token")
        mock_issue.assert_awaited_once_with(
            context.provider.provider_id,
            user_agent="TestAgent/1.0",
            client_ip="10.0.0.1",
            mfa_verified_at=mock_issue.await_args.kwargs["mfa_verified_at"],
            provisional=True,
        )
        self.assertIsNotNone(mock_issue.await_args.kwargs["mfa_verified_at"])
        mock_activate.assert_awaited_once_with(
            "final-session-token", context.provider.provider_id
        )
        mock_complete.assert_awaited_once()
        _, kwargs = mock_complete.await_args
        self.assertEqual(kwargs["client_ip"], "10.0.0.1")
        self.assertEqual(
            steps,
            [
                "PROVIDER_MFA_LOGIN_VERIFIED",
                "stage",
                "PROVIDER_MFA_LOGIN_ACTIVATION_AUTHORIZED",
                "activate",
            ],
        )
        for value in (
            "mfa-pending-token",
            "123456",
            "final-session-token",
            "10.0.0.1",
            "TestAgent/1.0",
        ):
            self.assertNotIn(value, repr(mock_audit.await_args_list))


class TestMfaAuditGates(unittest.TestCase):
    def setUp(self) -> None:
        self.context = sample_provider_context()
        self.payload = ProviderMfaVerifyRequest(
            mfa_token="synthetic-pending-token", totp_code="818181"
        )
        self.request = MockRequest(
            user_agent="SyntheticAgent", client_ip="192.0.2.55"
        )
        self.complete = self._mock("complete_mfa_login", ProviderAuthResult(self.context))
        self.issue = self._mock("issue_provider_session_token", "staged-token")
        self.audit = self._mock("append_audit_log", True)
        self.activate = self._mock("activate_provider_mfa_session", True)
        self.delete = self._mock("delete_provider_session_token", None)

    def _mock(self, name, value):
        patcher = patch(
            f"app.api.v2.auth_routes.{name}", new_callable=AsyncMock
        )
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        mocked.return_value = value
        return mocked

    def _assert_denied(self, expected_code) -> None:
        with self.assertRaises(HTTPException) as raised:
            run(provider_mfa_verify(self.payload, self.request, db=AsyncMock()))
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.detail["error_code"], expected_code)

    def test_same_client_trace_does_not_reuse_audit_evidence(self) -> None:
        trace_token = trace_id_var.set("trace-" + "a" * 32)
        try:
            run(provider_mfa_verify(self.payload, self.request, db=AsyncMock()))
            run(provider_mfa_verify(self.payload, self.request, db=AsyncMock()))
        finally:
            trace_id_var.reset(trace_token)
        keys = [
            call.kwargs["idempotency_key"]
            for call in self.audit.await_args_list
        ]
        self.assertEqual(len(keys), 4)
        self.assertEqual(len(set(keys)), 4)

    def test_first_audit_false_never_stages_or_activates(self) -> None:
        self.audit.return_value = False
        self._assert_denied("PROVIDER_MFA_AUDIT_UNAVAILABLE")
        self.audit.assert_awaited_once()
        self.issue.assert_not_awaited()
        self.activate.assert_not_awaited()
        self.delete.assert_not_awaited()

    def test_first_audit_exception_no_secret_and_never_stages(self) -> None:
        self.audit.side_effect = RuntimeError("synthetic-pending-token 818181")
        with self.assertLogs("nexa_logger", "WARNING") as logged:
            self._assert_denied("PROVIDER_MFA_AUDIT_UNAVAILABLE")
        self.issue.assert_not_awaited()
        self.activate.assert_not_awaited()
        self.assertNotIn("synthetic-pending-token", repr(logged.output))
        self.assertNotIn("818181", repr(logged.output))

    def test_second_audit_false_attempts_cleanup_without_activation(self) -> None:
        self.audit.side_effect = [True, False]
        self._assert_denied("PROVIDER_MFA_AUDIT_UNAVAILABLE")
        self.issue.assert_awaited_once()
        self.activate.assert_not_awaited()
        self.delete.assert_awaited_once_with("staged-token")

    def test_second_audit_exception_and_cleanup_exception_fail_closed(self) -> None:
        self.audit.side_effect = [True, RuntimeError("818181")]
        self.delete.side_effect = RuntimeError("staged-token 192.0.2.55")
        with self.assertLogs("nexa_logger", "WARNING") as logged:
            self._assert_denied("PROVIDER_MFA_AUDIT_UNAVAILABLE")
        self.activate.assert_not_awaited()
        self.delete.assert_awaited_once_with("staged-token")
        for value in ("818181", "staged-token", "192.0.2.55", "SyntheticAgent"):
            self.assertNotIn(value, repr(logged.output))

    def test_stage_failure_does_not_claim_activation_authorization(self) -> None:
        self.issue.side_effect = ConnectionError("synthetic backend down")
        self._assert_denied("PROVIDER_MFA_SESSION_UNAVAILABLE")
        self.audit.assert_awaited_once()
        self.activate.assert_not_awaited()

    def test_activation_denial_withholds_credentials_and_cleans_up(self) -> None:
        self.activate.return_value = False
        self._assert_denied("PROVIDER_MFA_SESSION_UNAVAILABLE")
        self.assertEqual(self.audit.await_count, 2)
        self.delete.assert_awaited_once_with("staged-token")

    def test_web_second_audit_denial_sets_no_auth_cookie(self) -> None:
        self.audit.side_effect = [True, False]
        response = Response()
        with self.assertRaises(HTTPException) as raised:
            run(
                provider_web_mfa_verify(
                    ProviderWebMfaRequest(totp_code="818181"),
                    self.request,
                    response,
                    pending_token="synthetic-pending-token",
                    db=AsyncMock(),
                )
            )
        self.assertEqual(raised.exception.status_code, 503)
        self.assertFalse(set_cookie_headers(response))
        self.activate.assert_not_awaited()
        self.delete.assert_awaited_once_with("staged-token")


class FakeMfaCleanupUnavailableRedis:
    """In-memory test double, not proof of Redis durability or atomicity."""

    def __init__(self):
        self.data = {}

    def setex(self, key, ttl, value):
        self.data[key] = value
        return True

    def get(self, key):
        return self.data.get(key)

    def delete(self, key):
        raise ConnectionError("synthetic deletion unavailable")


class TestFailedMfaAuditResidualSession(unittest.TestCase):
    def test_failed_cleanup_leaves_no_resolvable_session(self) -> None:
        fake = FakeMfaCleanupUnavailableRedis()
        context = sample_provider_context()
        payload = ProviderMfaVerifyRequest(
            mfa_token="synthetic-pending-token", totp_code="818181"
        )
        with (
            patch(
                "app.services.provider_auth_service.get_redis_client", return_value=fake
            ),
            patch(
                "app.api.v2.auth_routes.complete_mfa_login",
                new_callable=AsyncMock,
                return_value=ProviderAuthResult(context),
            ),
            patch(
                "app.api.v2.auth_routes.append_audit_log",
                new_callable=AsyncMock,
                side_effect=[True, False],
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                run(provider_mfa_verify(payload, MockRequest(), db=AsyncMock()))
            self.assertEqual(raised.exception.status_code, 503)
            self.assertEqual(len(fake.data), 1)
            key = next(iter(fake.data))
            self.assertTrue(key.startswith("provider_session:"))
            token = key.removeprefix("provider_session:")
            # Even if an undisclosed token were known, the residual record is
            # non-authoritative after the failed audit and unsuccessful delete.
            self.assertIsNone(run(resolve_provider_session_context(token)))


class FakeReplayRedis:
    def __init__(self) -> None:
        self.data = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True


class TestMfaReplayProtection(unittest.TestCase):
    @patch("app.services.provider_auth_service.get_redis_client")
    def test_totp_counter_can_only_be_consumed_once(self, mock_redis) -> None:
        provider_id = uuid.uuid4()
        fake = FakeReplayRedis()
        mock_redis.return_value = fake

        self.assertTrue(run(_consume_totp_counter(provider_id, 12345)))
        self.assertFalse(run(_consume_totp_counter(provider_id, 12345)))
        self.assertTrue(run(_consume_totp_counter(provider_id, 12346)))

    @patch(
        "app.services.provider_auth_service.get_redis_client",
        side_effect=ConnectionError("redis down"),
    )
    def test_totp_replay_store_unavailable_fails_closed(self, _mock_redis) -> None:
        self.assertFalse(run(_consume_totp_counter(uuid.uuid4(), 12345)))

    def test_invalid_totp_code_still_fails(self) -> None:
        self.assertFalse(verify_totp_code("", "000000"))


if __name__ == "__main__":
    unittest.main()
