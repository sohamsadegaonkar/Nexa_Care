"""Account-wide MFA shadow experiment (#103). No session or throttle authority."""

from __future__ import annotations

import asyncio
import hmac
import logging
from dataclasses import dataclass, field
from enum import Enum
from uuid import UUID

from redis.asyncio import Redis

from app.core.rate_limiter import atomic_fixed_window

logger = logging.getLogger("nexa_logger")


class Signal(Enum):
    BELOW = "below"
    CROSSING = "crossing"
    ABOVE = "above"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class FailureWindow:
    # Local experiment parameters, never read from a request or environment.
    redis: Redis = field(repr=False)
    pseudonym_key: bytes = field(repr=False)
    threshold: int
    seconds: int
    operation_timeout_seconds: float = 1.0  # Synthetic experiment only.

    def __post_init__(self) -> None:
        if (
            len(self.pseudonym_key) < 32
            or self.threshold < 2
            or not 1 <= self.seconds <= 900
            or not 0 < self.operation_timeout_seconds <= 1.0
        ):
            raise ValueError("Invalid shadow window")

    def key(self, provider_id: UUID) -> str:
        digest = hmac.digest(
            self.pseudonym_key, b"provider-mfa-v1:" + provider_id.bytes, "sha256"
        )
        return "shadow:provider-mfa:v1:" + digest.hex()

    async def observe(self, provider_id: UUID) -> Signal:
        """Only called after rejection. Never clear or extend on another attempt."""
        try:
            count, ttl = await asyncio.wait_for(
                atomic_fixed_window(self.redis, self.key(provider_id), self.seconds),
                timeout=self.operation_timeout_seconds,
            )
        except Exception:
            return Signal.UNKNOWN
        if count < 1 or not 0 <= ttl <= self.seconds:
            return Signal.UNKNOWN
        if count == self.threshold:
            return Signal.CROSSING
        return Signal.ABOVE if count > self.threshold else Signal.BELOW


# No deployment switch. Only synthetic tests install a window in this process.
_shadow: FailureWindow | None = None


async def observe_rejection(provider_id: UUID) -> None:
    if _shadow is None:
        return
    signal = await _shadow.observe(provider_id)
    if signal is Signal.CROSSING:
        logger.warning("provider_mfa_shadow_threshold_crossed")
    elif signal is Signal.UNKNOWN:
        logger.warning("provider_mfa_shadow_unavailable")
