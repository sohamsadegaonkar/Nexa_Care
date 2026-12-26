"""Synthetic-only observer timeout and account correlation regressions."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.v2 import auth_routes, mfa_action_routes
from app.core.dependencies import ProviderStepUpPrincipal
from app.services import provider_auth_service as auth
from app.services import provider_mfa_anomaly as anomaly
from tests.test_auth_routes import MockRequest
from tests.test_provider_auth_service import (
    FakeRedis,
    make_credential,
    make_provider_rows,
)
from tests.test_provider_mfa_action import _mock_db_with_row
from tests.test_provider_mfa_anomaly import ClockRedis


class StalledRedis:
    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = False
        self.calls = 0

    async def eval(self, *_):
        self.calls += 1
        self.started.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.cancelled = True


@pytest.mark.asyncio
async def test_default_observer_latency_has_an_upper_bound():
    redis = StalledRedis()
    window = anomaly.FailureWindow(redis, bytes(range(32)), 3, 60)
    assert await asyncio.wait_for(window.observe(uuid4()), 2) is anomaly.Signal.UNKNOWN
    assert redis.cancelled and redis.calls == 1


@pytest.mark.asyncio
async def test_observer_timeout_unknown_without_retry():
    redis = StalledRedis()
    window = anomaly.FailureWindow(redis, bytes(range(32)), 3, 60, 0.01)
    assert await asyncio.wait_for(window.observe(uuid4()), 2) is anomaly.Signal.UNKNOWN
    assert redis.cancelled and redis.calls == 1


@pytest.mark.asyncio
async def test_observer_caller_cancellation_propagates():
    redis = StalledRedis()
    window = anomaly.FailureWindow(redis, bytes(range(32)), 3, 60)
    task = asyncio.create_task(window.observe(uuid4()))
    await asyncio.wait_for(redis.started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert redis.cancelled and redis.calls == 1


@pytest.mark.parametrize("seconds", [0, -1, 1.01, float("nan"), float("inf")])
def test_observer_rejects_invalid_timeout(seconds):
    with pytest.raises(ValueError):
        anomaly.FailureWindow(ClockRedis(), bytes(range(32)), 3, 60, seconds)


@pytest.mark.asyncio
async def test_login_and_action_share_only_the_bound_account(monkeypatch, caplog):
    first, _, _ = make_provider_rows()
    peer, _, _ = make_provider_rows()
    for provider in (first, peer):
        provider.credential = make_credential(provider)
        provider.credential.mfa_enabled = True
        provider.credential.mfa_secret_encrypted = "fixture"
    window = anomaly.FailureWindow(ClockRedis(), bytes(range(32)), 3, 60)
    monkeypatch.setattr(anomaly, "_shadow", window)
    local = FakeRedis()
    monkeypatch.setattr(auth, "get_redis_client", lambda: local)
    monkeypatch.setattr(
        auth, "consume_mfa_pending_token", AsyncMock(return_value=first.id)
    )
    monkeypatch.setattr(
        auth, "load_provider_with_affiliations", AsyncMock(return_value=first)
    )
    monkeypatch.setattr(auth, "decrypt_mfa_secret", lambda _: "fixture")
    monkeypatch.setattr(auth, "_matched_totp_counter", lambda *_: None)
    monkeypatch.setattr(auth_routes, "append_audit_log", AsyncMock(return_value=True))
    issue = AsyncMock()
    monkeypatch.setattr(auth_routes, "issue_provider_session_token", issue)
    for i in range(2):
        with pytest.raises(HTTPException) as denied:
            await auth_routes.provider_mfa_verify(
                auth_routes.ProviderMfaVerifyRequest(
                    mfa_token=f"fixture-{i}", totp_code="000000"
                ),
                MockRequest(
                    user_agent=f"fixture-agent-{i}", client_ip=f"192.0.2.{i+1}"
                ),
                db=AsyncMock(),
            )
        assert denied.value.status_code == 401
    monkeypatch.setattr(mfa_action_routes, "get_async_redis_client", lambda: local)
    monkeypatch.setattr(mfa_action_routes, "decrypt_mfa_secret", lambda _: "fixture")
    monkeypatch.setattr(
        mfa_action_routes, "verify_totp_code_once", AsyncMock(return_value=False)
    )
    mark = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr(mfa_action_routes, "mark_provider_session_mfa_verified", mark)
    monkeypatch.setattr(mfa_action_routes, "append_audit_log_or_503", audit)
    for provider in (first, peer):
        with pytest.raises(HTTPException) as denied:
            await mfa_action_routes.verify_action_mfa(
                mfa_action_routes.VerifyActionRequest(code="000000"),
                principal=ProviderStepUpPrincipal(
                    provider_id=provider.id,
                    session_authenticated=True,
                    session_token="fixture-step-up",
                    transport="bearer",
                ),
                db=_mock_db_with_row((provider, provider.credential)),
            )
        assert denied.value.detail == {"error_code": "INVALID_MFA_CODE"}
    assert window.redis.rows == {
        window.key(first.id): (3, 60),
        window.key(peer.id): (1, 60),
    }
    assert caplog.text.count("provider_mfa_shadow_threshold_crossed") == 1
    assert all(
        raw not in caplog.text
        for raw in (
            str(first.id),
            str(peer.id),
            "192.0.2.",
            "000000",
            "fixture-step-up",
        )
    )
    issue.assert_not_awaited()
    mark.assert_not_awaited()
    audit.assert_not_awaited()
