"""Auth-only transport for existing synthetic users in the Azure staging lane."""

from collections.abc import Mapping
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
import json
import os
import re
from uuid import UUID

_MAX_RESPONSE_BYTES = 64 * 1024


class StagingPhoneAuthError(RuntimeError):
    """Status-only provider failure; never expose provider bodies or credentials."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__("STAGING_PHONE_AUTH_REJECTED" if status_code < 500 else "STAGING_PHONE_AUTH_UNAVAILABLE")


@dataclass(frozen=True)
class VerifiedPhone:
    phone: str
    subject: str


def azure_only_selected() -> bool:
    return os.getenv("NEXA_AZURE_STAGING_PROFILE") == "azure-only"


def has_valid_staging_phone_auth_settings(settings: Mapping[str, str]) -> bool:
    """Validate the Auth-only configuration without resolving a client."""
    return (
        settings.get("NEXA_AZURE_STAGING_PROFILE") == "azure-only"
        and settings.get("ENVIRONMENT") == "staging"
        and re.fullmatch(r"[a-z0-9]{20}", settings.get("NEXA_STAGING_AUTH_PROJECT_REF", "")) is not None
        and re.fullmatch(
            r"sb_publishable_[A-Za-z0-9_-]{20,160}",
            settings.get("NEXA_STAGING_AUTH_PUBLISHABLE_KEY", ""),
        ) is not None
    )


def _approved_target() -> tuple[str, str]:
    values = dict(os.environ)
    if not has_valid_staging_phone_auth_settings(values):
        raise StagingPhoneAuthError(503)
    return f"{values['NEXA_STAGING_AUTH_PROJECT_REF']}.supabase.co", values[
        "NEXA_STAGING_AUTH_PUBLISHABLE_KEY"
    ]


def _post(operation: str, payload: dict, *, result_required: bool) -> dict:
    host, publishable_key = _approved_target()
    # No SDK state, ambient proxy, arbitrary host, redirects, or storage/data client.
    connection = HTTPSConnection(host, port=443, timeout=5)
    try:
        connection.request(
            "POST",
            f"/auth/v1/{operation}",
            body=json.dumps(payload).encode("utf-8"),
            headers={"apikey": publishable_key, "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            raise StagingPhoneAuthError(response.status if response.status in {400, 401, 403, 422} else 503)
        if not result_required:
            return {}
        body = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise StagingPhoneAuthError(503)
        result = json.loads(body)
        if not isinstance(result, dict):
            raise StagingPhoneAuthError(503)
        return result
    except (HTTPException, OSError, ValueError):
        raise StagingPhoneAuthError(503) from None
    finally:
        connection.close()


def send_existing_user_otp(phone: str) -> None:
    _post("otp", {"phone": phone, "create_user": False}, result_required=False)


def verify_existing_user_otp(phone: str, code: str) -> VerifiedPhone:
    result = _post("verify", {"phone": phone, "token": code, "type": "sms"}, result_required=True)
    user = result.get("user")
    token = result.get("access_token")
    if not isinstance(user, dict) or not isinstance(token, str) or not token:
        raise StagingPhoneAuthError(401)
    subject, verified_phone = user.get("id"), user.get("phone")
    if not isinstance(subject, str) or not isinstance(verified_phone, str) or not verified_phone:
        raise StagingPhoneAuthError(401)
    try:
        if UUID(subject).int == 0 or str(UUID(subject)) != subject:
            raise ValueError
    except ValueError:
        raise StagingPhoneAuthError(401) from None
    # Never return the provider's access/refresh tokens or its identity metadata.
    return VerifiedPhone(verified_phone, subject)
