"""Disposable Redis proofs for MFA pending-token and session lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from app.services import provider_auth_service as auth
from tests.helpers.qualification_infra import require_loopback_redis_url


pytestmark = pytest.mark.redis


@pytest_asyncio.fixture
async def lifecycle_redis():
    url = os.getenv("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL is not configured")
    require_loopback_redis_url(url)
    client = Redis.from_url(url, decode_responses=True)
    try:
        await client.ping()
        yield client
    finally:
        await client.close()
        await client.connection_pool.disconnect()


@pytest.mark.asyncio
async def test_pending_token_consumed_once_across_concurrent_attempts(lifecycle_redis):
    first, other = uuid4(), uuid4()
    with patch.object(auth, "get_redis_client", return_value=lifecycle_redis):
        token = await auth.issue_mfa_pending_token(first)
        peer_token = await auth.issue_mfa_pending_token(other)
        keys = f"mfa_pending:{token}", f"mfa_pending:{peer_token}"
        try:
            results = await asyncio.gather(
                *(auth.consume_mfa_pending_token(token) for _ in range(8))
            )
            assert results.count(first) == 1
            assert results.count(None) == 7
            assert await lifecycle_redis.get(keys[0]) is None
            assert await auth.consume_mfa_pending_token(peer_token) == other
        finally:
            await lifecycle_redis.delete(*keys)


@pytest.mark.asyncio
async def test_provisional_session_activates_once_with_original_ttl(lifecycle_redis):
    provider = uuid4()
    with patch.object(auth, "get_redis_client", return_value=lifecycle_redis):
        token = await auth.issue_provider_session_token(
            provider, mfa_verified_at=datetime.now(timezone.utc), provisional=True
        )
        key = f"provider_session:{token}"
        try:
            expiry = await lifecycle_redis.execute_command("PEXPIRETIME", key)
            assert expiry > 0
            assert await auth.resolve_provider_session_context(token) is None
            assert not await auth.activate_provider_mfa_session(token, uuid4())
            assert not await auth.mark_provider_session_mfa_verified(token, provider)
            results = await asyncio.gather(
                *(auth.activate_provider_mfa_session(token, provider) for _ in range(8))
            )
            assert results.count(True) == 1
            session = await auth.resolve_provider_session_context(token)
            assert session is not None
            assert session["provider_id"] == str(provider)
            assert await lifecycle_redis.execute_command("PEXPIRETIME", key) == expiry
            assert await auth.mark_provider_session_mfa_verified(token, provider)
            assert await lifecycle_redis.execute_command("PEXPIRETIME", key) == expiry
        finally:
            await lifecycle_redis.delete(key)


class RevokeOrReplaceBeforeCas:
    def __init__(self, client, replacement=None):
        self.client = client
        self.replacement = replacement

    def __getattr__(self, name):
        return getattr(self.client, name)

    async def eval(self, script, numkeys, key, *args):
        if self.replacement is None:
            await self.client.delete(key)
        else:
            await self.client.set(key, self.replacement, keepttl=True)
        return await self.client.eval(script, numkeys, key, *args)


@pytest.mark.asyncio
@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize("replace", [True, False])
async def test_mfa_session_update_cannot_resurrect_revoked_or_overwrite_replaced(
    lifecycle_redis, staged, replace
):
    provider = uuid4()
    with patch.object(auth, "get_redis_client", return_value=lifecycle_redis):
        token = await auth.issue_provider_session_token(
            provider, mfa_verified_at=datetime.now(timezone.utc), provisional=staged
        )
        key = f"provider_session:{token}"
        replacement = json.dumps({"fixture_replacement": True}) if replace else None
        try:
            race = RevokeOrReplaceBeforeCas(lifecycle_redis, replacement)
            fn = (
                auth.activate_provider_mfa_session
                if staged
                else auth.mark_provider_session_mfa_verified
            )
            with patch.object(auth, "get_redis_client", return_value=race):
                assert not await fn(token, provider)
            assert await lifecycle_redis.get(key) == replacement
            assert await auth.resolve_provider_session_context(token) is None
        finally:
            await lifecycle_redis.delete(key)
