"""Synthetic tests for the disabled account MFA observer and login audit fence."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.v2 import auth_routes as routes
from app.services import provider_auth_service as auth
from app.services import provider_mfa_anomaly as anomaly
from tests.test_auth_routes import MockRequest, sample_provider_context
from tests.test_provider_auth_service import (
    FakeRedis,
    make_provider_rows,
    make_credential,
)


class ClockRedis:
    """Model only the return contract of the repository's fixed-window script."""

    def __init__(self):
        self.now = 0
        self.rows = {}

    async def eval(self, script, numkeys, key, seconds):
        await asyncio.sleep(0)
        count, expiry = self.rows.get(key, (0, 0))
        if expiry <= self.now:
            count, expiry = 0, self.now + seconds
        self.rows[key] = (count + 1, expiry)
        return count + 1, expiry - self.now


@pytest.fixture
def window(monkeypatch):
    assert anomaly._shadow is None
    value = anomaly.FailureWindow(ClockRedis(), bytes(range(32)), 3, 60)
    monkeypatch.setattr(anomaly, "_shadow", value)
    return value


@pytest.mark.asyncio
async def test_concurrent_rejections_do_not_extend_or_merge_accounts(window):
    first, other = uuid4(), uuid4()
    results = await asyncio.gather(*(window.observe(first) for _ in range(10)))
    assert results.count(anomaly.Signal.CROSSING) == 1
    assert results.count(anomaly.Signal.ABOVE) == 7
    assert await window.observe(other) is anomaly.Signal.BELOW
    window.redis.now = 59
    assert await window.observe(first) is anomaly.Signal.ABOVE
    window.redis.now = 60
    assert await window.observe(first) is anomaly.Signal.BELOW
    assert str(first) not in window.key(first)


@pytest.mark.asyncio
async def test_bound_account_not_ip_agent_or_claim(window, monkeypatch, caplog):
    provider, _, _ = make_provider_rows()
    provider.credential = make_credential(provider)
    provider.credential.mfa_enabled = True
    provider.credential.mfa_secret_encrypted = "fixture"
    local = FakeRedis()
    monkeypatch.setattr(auth, "get_redis_client", lambda: local)
    monkeypatch.setattr(
        auth, "consume_mfa_pending_token", AsyncMock(return_value=provider.id)
    )
    monkeypatch.setattr(
        auth, "load_provider_with_affiliations", AsyncMock(return_value=provider)
    )
    monkeypatch.setattr(auth, "decrypt_mfa_secret", lambda _: "fixture")
    monkeypatch.setattr(auth, "_matched_totp_counter", lambda *_: None)
    monkeypatch.setattr(routes, "append_audit_log", AsyncMock(return_value=True))
    issue = AsyncMock()
    monkeypatch.setattr(routes, "issue_provider_session_token", issue)
    for i in range(4):
        request = MockRequest(user_agent=f"fixture-{i}", client_ip=f"192.0.2.{i+1}")
        request.headers["x-mfa-verified"] = "true"
        payload = routes.ProviderMfaVerifyRequest(
            mfa_token=f"pending-{i}",
            totp_code="000000",
            provider_id=uuid4() if i == 0 else None,
        )
        with pytest.raises(HTTPException) as denied:
            await routes.provider_mfa_verify(payload, request, db=AsyncMock())
        assert denied.value.status_code == 401
    assert window.redis.rows == {window.key(provider.id): (3, 60)}
    assert caplog.text.count("provider_mfa_shadow_threshold_crossed") == 1
    assert all(
        raw not in caplog.text
        for raw in [str(provider.id), "192.0.2.", "pending-", "000000", "fixture-"]
    )
    issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_replay_authority_separate_from_evicted_shadow(window):
    provider = uuid4()
    replay = AsyncMock()
    replay.set.side_effect = [True, False, ConnectionError()]
    assert await auth._consume_totp_counter(provider, 10, replay)
    await window.observe(provider)
    window.redis.rows.clear()
    assert not await auth._consume_totp_counter(provider, 10, replay)
    assert not await auth._consume_totp_counter(provider, 11, replay)
    assert all(call.kwargs["nx"] for call in replay.set.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply", [ConnectionError("private"), (0, 60), (1, -1), (1, 61)]
)
async def test_store_error_is_unknown_and_redacted(window, reply, caplog):
    window.redis.eval = AsyncMock(side_effect=[reply])
    await anomaly.observe_rejection(uuid4())
    assert "provider_mfa_shadow_unavailable" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage", ["verification", "mint", "completion", "exception", "success"]
)
async def test_no_session_returned_without_both_audits(stage, monkeypatch, window):
    ctx = sample_provider_context()
    for _ in range(4):
        await window.observe(ctx.provider.provider_id)
    monkeypatch.setattr(
        routes,
        "complete_mfa_login",
        AsyncMock(return_value=auth.ProviderAuthResult(ctx)),
    )
    audit = AsyncMock(
        side_effect=[
            stage != "verification",
            RuntimeError() if stage == "exception" else stage != "completion",
        ]
    )
    issue = AsyncMock(
        return_value="fixture-session",
        side_effect=RuntimeError() if stage == "mint" else None,
    )
    burn = AsyncMock()
    activate = AsyncMock(return_value=True)
    monkeypatch.setattr(routes, "append_audit_log", audit)
    monkeypatch.setattr(routes, "issue_provider_session_token", issue)
    monkeypatch.setattr(routes, "delete_provider_session_token", burn)
    monkeypatch.setattr(routes, "activate_provider_mfa_session", activate)
    payload = routes.ProviderMfaVerifyRequest(mfa_token="pending", totp_code="000000")
    operation = routes.provider_mfa_verify(payload, MockRequest(), db=AsyncMock())
    if stage == "success":
        assert (await operation).access_token == "fixture-session"
    else:
        with pytest.raises(HTTPException) as exc:
            await operation
        assert exc.value.status_code == 503
    assert issue.await_count == int(stage != "verification")
    assert activate.await_count == int(stage == "success")
    assert (
        audit.await_args_list[0].kwargs["event_type"] == "PROVIDER_MFA_LOGIN_VERIFIED"
    )
    assert audit.await_count == (1 if stage in ("verification", "mint") else 2)
    if stage in ("completion", "exception"):
        burn.assert_awaited_once_with("fixture-session")
    else:
        burn.assert_not_awaited()
    assert window.redis.rows[window.key(ctx.provider.provider_id)][0] == 4
