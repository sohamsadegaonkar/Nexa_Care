"""Deletion gates for provider receipts and exact storage versions."""

from datetime import datetime, timezone

from sqlalchemy import func, select


def _expired(expiry, now):
    return (
        isinstance(expiry, datetime)
        and expiry.utcoffset() is not None
        and expiry <= now
    )


async def receipt_released(db, record):
    if record.response_payload.get("hold", False) is not False:
        return False
    expiry = record.retention_expires_at
    return expiry is None or _expired(
        expiry, await db.scalar(select(func.clock_timestamp()))
    )


def valid_version(value):
    return (
        isinstance(value, str)
        and value.isprintable()
        and value.strip() == value
        and value.lower() not in ("", "null")
    )


def s3_released(head, response):
    # HEAD can omit lock fields when metadata access is denied. Require a
    # positive legal-hold answer AND GetObjectRetention for this version.
    if head.get("ObjectLockLegalHoldStatus") != "OFF" or not isinstance(response, dict):
        return False
    retention = response.get("Retention")
    if not isinstance(retention, dict) or (
        retention and set(retention) != {"Mode", "RetainUntilDate"}
    ):
        return False
    if "ObjectLockMode" in head or "ObjectLockRetainUntilDate" in head:
        if retention != {
            "Mode": head.get("ObjectLockMode"),
            "RetainUntilDate": head.get("ObjectLockRetainUntilDate"),
        }:
            return False
    return not retention or (
        retention.get("Mode") in ("GOVERNANCE", "COMPLIANCE")
        and _expired(retention.get("RetainUntilDate"), datetime.now(timezone.utc))
    )


def s3_acknowledged(response, version):
    return (
        isinstance(response, dict)
        and response.get("VersionId") == version
        and response.get("DeleteMarker", False) is False
    )


def azure_released(props):
    if getattr(props, "has_legal_hold", None) is not False:
        return False
    policy = getattr(props, "immutability_policy", None)
    if policy is None or not hasattr(policy, "expiry_time"):
        return False
    if policy.expiry_time is None:
        return getattr(policy, "policy_mode", "unknown") is None
    return getattr(policy, "policy_mode", None) in ("Locked", "Unlocked") and _expired(
        policy.expiry_time, datetime.now(timezone.utc)
    )
