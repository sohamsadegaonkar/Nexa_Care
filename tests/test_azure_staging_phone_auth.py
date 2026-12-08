from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core import azure_staging_phone_auth as auth


REF = "synthprojectfixture1"
KEY = "sb_publishable_" + "test" * 8
PHONE = "+916000000001"
SUBJECT = "84d9ce07-2b13-42ac-a315-5609549e4111"


def response(status=200, result=None):
    data = json.dumps(result).encode() if result is not None else b""
    return SimpleNamespace(status=status, read=BytesIO(data).read)


def valid_result():
    return {"access_token": "never-return-me", "refresh_token": "never-return-me",
            "user": {"id": SUBJECT, "phone": PHONE, "user_metadata": {"ignored": True}}}


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    for name, value in {
        "ENVIRONMENT": "staging",
        "NEXA_AZURE_STAGING_PROFILE": "azure-only",
        "NEXA_STAGING_AUTH_PROJECT_REF": REF,
        "NEXA_STAGING_AUTH_PUBLISHABLE_KEY": KEY,
    }.items():
        monkeypatch.setenv(name, value)


def test_send_has_exact_auth_destination_and_cannot_create_users():
    with patch.object(auth, "HTTPSConnection") as conn:
        transport = conn.return_value
        transport.getresponse.return_value = response()
        auth.send_existing_user_otp(PHONE)
    conn.assert_called_once_with(f"{REF}.supabase.co", port=443, timeout=5)
    args, kwargs = transport.request.call_args
    assert args == ("POST", "/auth/v1/otp")
    assert json.loads(kwargs["body"]) == {"phone": PHONE, "create_user": False}
    assert kwargs["headers"] == {"apikey": KEY, "Content-Type": "application/json"}
    transport.close.assert_called_once()


@pytest.mark.parametrize("name,value", [
    ("ENVIRONMENT", "production"),
    ("NEXA_AZURE_STAGING_PROFILE", "hybrid"),
    ("NEXA_STAGING_AUTH_PROJECT_REF", "https://outside.invalid"),
    ("NEXA_STAGING_AUTH_PUBLISHABLE_KEY", "sb_secret_" + "x" * 30),
    ("NEXA_STAGING_AUTH_PUBLISHABLE_KEY", ""),
])
def test_invalid_scope_project_or_key_never_opens_connection(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with patch.object(auth, "HTTPSConnection") as conn, pytest.raises(auth.StagingPhoneAuthError) as exc:
        auth.send_existing_user_otp(PHONE)
    assert exc.value.status_code == 503
    conn.assert_not_called()


def test_verify_does_not_return_provider_tokens_or_metadata():
    with patch.object(auth, "HTTPSConnection") as conn:
        transport = conn.return_value
        transport.getresponse.return_value = response(result=valid_result())
        assert auth.verify_existing_user_otp(PHONE, "123456") == auth.VerifiedPhone(PHONE, SUBJECT)
    args, kwargs = transport.request.call_args
    assert args == ("POST", "/auth/v1/verify")
    assert json.loads(kwargs["body"]) == {"phone": PHONE, "token": "123456", "type": "sms"}
    transport.close.assert_called_once()


@pytest.mark.parametrize("code,expected", [(302, 503), (400, 400), (401, 401), (422, 422), (500, 503)])
def test_verify_rejects_provider_errors_without_redirect_or_provider_details(code, expected):
    with patch.object(auth, "HTTPSConnection") as conn, pytest.raises(auth.StagingPhoneAuthError) as exc:
        transport = conn.return_value
        transport.getresponse.return_value = response(code, {"not_for_logs": "private"})
        auth.verify_existing_user_otp(PHONE, "123456")
    assert exc.value.status_code == expected
    assert "private" not in str(exc.value)
    transport.request.assert_called_once()
    transport.close.assert_called_once()


@pytest.mark.parametrize("result", [
    {"user": {"id": SUBJECT, "phone": PHONE}},
    {"access_token": "opaque", "user": {"id": "not-a-uuid", "phone": PHONE}},
    {"access_token": "opaque", "user": {"id": SUBJECT, "phone": ""}},
])
def test_malformed_provider_identity_is_denied(result):
    with patch.object(auth, "HTTPSConnection") as conn, pytest.raises(auth.StagingPhoneAuthError) as exc:
        conn.return_value.getresponse.return_value = response(result=result)
        auth.verify_existing_user_otp(PHONE, "123456")
    assert exc.value.status_code == 401


def test_concurrent_verifies_use_independent_connections(monkeypatch):
    calls = []

    class Transport:
        def __init__(self, *args, **kwargs):
            self.phone = None
            calls.append(self)

        def request(self, method, url, body, headers):
            self.phone = json.loads(body)["phone"]

        def getresponse(self):
            result = valid_result()
            result["user"]["phone"] = self.phone
            return response(result=result)

        def close(self):
            pass

    monkeypatch.setattr(auth, "HTTPSConnection", Transport)
    phones = (PHONE, "+916000000002")
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda phone: auth.verify_existing_user_otp(phone, "123456"), phones))
    assert [item.phone for item in outcomes] == list(phones)
    assert len(calls) == 2 and calls[0] is not calls[1]
