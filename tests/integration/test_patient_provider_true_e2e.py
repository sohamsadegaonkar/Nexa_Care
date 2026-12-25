"""Production-shaped provider/patient routine-access proof.

This suite intentionally uses real PostgreSQL, Redis, route dependencies,
audit persistence, provider login, and ECDSA P-256 verification.  It skips
unless the caller supplies loopback disposable infrastructure.
"""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import json
import os
import re
from typing import Any, AsyncIterator
from urllib.parse import urlsplit
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
import pyotp
from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import get_async_engine, get_session_factory
from app.core.redis import get_async_redis_client, get_redis_client
from app.core.security import encrypt_mfa_secret
from app.main import app
from app.models.nfc_card_registry import NFCCardRegistry
from app.models.patient import Patient
from app.models.patient_auth_identity import PatientAuthIdentity
from app.models.patient_device_keys import PatientDeviceKey
from app.models.patient_records import Vitals
from app.models.provider import (
    AffiliationTrustStatus,
    FacilityVerification,
    FacilityVerificationStatus,
    ProfessionalVerification,
    ProfessionalVerificationStatus,
    ProviderCredential,
    ProviderHospitalAffiliation,
    ProviderIdentity,
)
from app.services.consent_engine import get_consent_redis_client
from app.services.patient_auth_service import issue_patient_access_session
from app.services.provider_auth_service import hash_provider_password
from app.services.signed_consent_v3 import canonical_signed_consent_v3_payload
from tests.helpers.qualification_infra import (
    get_qualification_redis_url,
    postgres_database_url,
    require_disposable_database_name,
    require_loopback_postgres_url,
    require_loopback_redis_url,
    seed_qualification_provider_trust,
)


pytestmark = [pytest.mark.postgres, pytest.mark.redis, pytest.mark.asyncio]

_DB_NAME = "nexa_qual_ci_shared"
_PUBLIC_ID_RE = re.compile(r"^NC-[0-9A-F]{24}$")


@pytest.fixture(autouse=True)
def override_deps():
    """Shadow the global mock fixture: this suite requires production dependencies."""

    app.dependency_overrides.clear()
    try:
        yield
    finally:
        app.dependency_overrides.clear()


def _get_db_url() -> str:
    url = os.getenv("TEST_DATABASE_URL")
    if url:
        require_loopback_postgres_url(url)
        db_name = urlsplit(url).path.lstrip("/")
        require_disposable_database_name(db_name)
        return url
    return postgres_database_url(_DB_NAME)


def _get_redis_url() -> str:
    url = os.getenv("TEST_REDIS_URL")
    if url:
        require_loopback_redis_url(url)
        return url
    return get_qualification_redis_url()


async def _seed_graph(db_url: str) -> dict[str, object]:
    engine = create_async_engine(db_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    private_key = ec.generate_private_key(ec.SECP256R1())
    der_public_key = private_key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    hospital_id = uuid.uuid4()
    provider_id = uuid.uuid4()
    password = "E2E-disposable-password-123!"
    totp_secret = pyotp.random_base32()
    suffix = uuid.uuid4().hex
    patient_subject = f"e2e-patient-{suffix}"
    card_uid = f"E2E-{suffix[:20]}".upper()

    try:
        async with factory() as db:
            await seed_qualification_provider_trust(
                db,
                hospital_id=hospital_id,
                provider_id=provider_id,
                roles=["clinician"],
                issue_session=False,
            )
            cred = (
                await db.execute(
                    select(ProviderCredential).where(
                        ProviderCredential.provider_id == provider_id
                    )
                )
            ).scalar_one()
            cred.password_hash = hash_provider_password(password)
            cred.mfa_enabled = True
            cred.mfa_secret_encrypted = encrypt_mfa_secret(totp_secret)
            login_identifier = cred.login_identifier

            patient = Patient(is_deleted=False)
            db.add(patient)
            await db.flush()

            identity = PatientAuthIdentity(
                patient_id=patient.patient_uuid,
                provider="supabase",
                provider_subject=patient_subject,
            )
            db.add(identity)

            card = NFCCardRegistry(
                card_uid=card_uid,
                patient_id=patient.patient_uuid,
                issued_by=provider_id,
                status="active",
            )
            device = PatientDeviceKey(
                patient_id=patient.patient_uuid,
                device_public_key=der_public_key,
                device_label="Disposable E2E Device",
                platform="ios",
                key_algorithm="ECDSA-P256",
                status="active",
                enrolled_at=datetime.now(timezone.utc),
            )
            vital = Vitals(
                patient_id=patient.patient_uuid,
                type="BP",
                value="120/80",
                unit="mmHg",
                recorded_at=datetime.now(timezone.utc),
                source="manual",
                risk_level="LOW_RISK",
            )
            db.add_all([card, device, vital])
            await db.commit()
            return {
                "private_key": private_key,
                "patient_id": str(patient.patient_uuid),
                "patient_subject": patient_subject,
                "public_patient_id": patient.public_patient_id,
                "device_id": str(device.device_id),
                "device_key_id": str(device.id),
                "device_key_version": device.key_version,
                "device_key_fingerprint": device.public_key_fingerprint,
                "card_uid": card_uid,
                "provider_id": str(provider_id),
                "hospital_id": str(hospital_id),
                "login_identifier": login_identifier,
                "password": password,
                "totp_secret": totp_secret,
            }
    finally:
        await engine.dispose()


def _provider_headers(token: str, hospital_id: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Hospital-Id": hospital_id,
        "User-Agent": "Nexa-True-E2E/1.0",
    }


async def _approve(
    client: httpx.AsyncClient,
    *,
    patient_token: str,
    private_key: ec.EllipticCurvePrivateKey,
    request_id: str,
    patient_id: str,
    device_id: str,
    key_id: str,
    key_version: int,
    public_key_fingerprint: str,
) -> None:
    challenge = await client.get(
        f"/api/v2/consent/v3/challenge/{request_id}",
        headers={"Authorization": f"Bearer {patient_token}"},
    )
    assert challenge.status_code == 200, challenge.text
    data = challenge.json()
    assert data["protocol_version"] == "nexa-consent-v3"
    signing_bytes = canonical_signed_consent_v3_payload(
        request_id=request_id,
        patient_id=patient_id,
        provider_id=data["provider_id"],
        hospital_id=data["hospital_id"],
        challenge_nonce=data["challenge_nonce"],
        decision="approved",
        purpose=data["purpose"],
        scope=data["scope"],
        issued_at=data["issued_at"],
        expires_at=data["expires_at"],
        access_duration=data["access_duration"],
        consent_context_hash=data["consent_context_hash"],
        device_id=device_id,
        key_id=key_id,
        key_version=key_version,
        public_key_fingerprint=public_key_fingerprint,
    )
    digest = hashlib.sha256(signing_bytes).digest()
    signature = private_key.sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    response = await client.post(
        "/api/v2/consent/v3/approve-signed",
        headers={"Authorization": f"Bearer {patient_token}"},
        json={
            "protocol_version": "nexa-consent-v3",
            "request_id": request_id,
            "patient_id": patient_id,
            "decision": "approved",
            "challenge_nonce": data["challenge_nonce"],
            "consent_context_hash": data["consent_context_hash"],
            "signature": base64.b64encode(signature).decode("ascii"),
            "device_id": device_id,
            "key_id": key_id,
            "key_version": key_version,
            "public_key_fingerprint": public_key_fingerprint,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"
    assert response.json()["protocol_version"] == "nexa-consent-v3"
    assert "consent_token" not in response.json()


async def test_true_patient_provider_routine_access_e2e() -> None:
    db_url = _get_db_url()
    redis_url = _get_redis_url()

    env_overrides = {
        "TEST_DATABASE_URL": db_url,
        "DATABASE_URL": db_url,
        "TEST_REDIS_URL": redis_url,
        "UPSTASH_REDIS_URL": redis_url,
        "PATIENT_JWT_SECRET": os.getenv(
            "PATIENT_JWT_SECRET", "test-secret-at-least-32-chars-long-here!!"
        ),
        "OTP_RATE_LIMIT_HMAC_SECRET": os.getenv(
            "OTP_RATE_LIMIT_HMAC_SECRET", "test-secret-at-least-32-chars-long-here!!"
        ),
        "MFA_ENCRYPTION_KEY": os.getenv(
            "MFA_ENCRYPTION_KEY", Fernet.generate_key().decode("utf-8")
        ),
        "ENVIRONMENT": "test",
        "ENV": "test",
    }
    prev_env = {k: os.environ.get(k) for k in env_overrides}
    os.environ.update(env_overrides)

    get_async_engine.cache_clear()
    get_session_factory.cache_clear()
    get_redis_client.cache_clear()
    get_async_redis_client.cache_clear()
    get_consent_redis_client.cache_clear()
    redis = Redis.from_url(redis_url, decode_responses=True)
    await redis.flushdb()
    graph = await _seed_graph(db_url)
    assert _PUBLIC_ID_RE.fullmatch(str(graph["public_patient_id"]))
    patient_token, _, _ = await issue_patient_access_session(
        str(graph["patient_id"]), str(graph["patient_subject"])
    )

    engine = create_async_engine(db_url)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            login = await client.post(
                "/api/v2/auth/login",
                headers={"User-Agent": "Nexa-True-E2E/1.0"},
                json={
                    "login_identifier": graph["login_identifier"],
                    "password": graph["password"],
                    "hospital_id": graph["hospital_id"],
                },
            )
            assert login.status_code == 200, login.text
            mfa_token = login.json()["mfa_token"]

            mfa_verify = await client.post(
                "/api/v2/auth/mfa/verify",
                headers={"User-Agent": "Nexa-True-E2E/1.0"},
                json={
                    "mfa_token": mfa_token,
                    "totp_code": pyotp.TOTP(graph["totp_secret"]).now(),
                    "hospital_id": graph["hospital_id"],
                },
            )
            assert mfa_verify.status_code == 200, mfa_verify.text
            provider_token = mfa_verify.json()["access_token"]
            headers = _provider_headers(provider_token, str(graph["hospital_id"]))

            pre_consent = await client.get(
                f"/api/v2/patient/{graph['patient_id']}/summary", headers=headers
            )
            assert pre_consent.status_code == 403

            nfc = await client.post(
                "/api/v2/nfc/resolve",
                headers=headers,
                json={"card_uid": graph["card_uid"]},
            )
            assert nfc.status_code == 200, nfc.text
            discovery = nfc.json()
            assert set(discovery) == {"discovery_handle", "expires_at"}
            assert not any(
                field in discovery
                for field in (
                    "patient_id",
                    "patient_uuid",
                    "canonical_patient_id",
                    "public_patient_id",
                    "clinical_data",
                )
            )

            request = await client.post(
                "/api/v2/consent/v3/request",
                headers=headers,
                json={
                    "protocol_version": "nexa-consent-v3",
                    "discovery_handle": discovery["discovery_handle"],
                    "purpose": "treatment",
                    "scope": "clinical",
                    "access_duration_seconds": 900,
                },
            )
            assert request.status_code == 201, request.text
            request_data = request.json()
            assert request_data["status"] == "pending"
            request_id = request_data["request_id"]
            assert 110 <= await redis.ttl(f"consent_request:{request_id}") <= 120

            reused = await client.post(
                "/api/v2/consent/v3/request",
                headers=headers,
                json={
                    "protocol_version": "nexa-consent-v3",
                    "discovery_handle": discovery["discovery_handle"],
                    "purpose": "treatment",
                    "scope": "clinical",
                    "access_duration_seconds": 900,
                },
            )
            assert reused.status_code == 403

            await _approve(
                client,
                patient_token=patient_token,
                private_key=graph["private_key"],
                request_id=request_id,
                patient_id=str(graph["patient_id"]),
                device_id=str(graph["device_id"]),
                key_id=str(graph["device_key_id"]),
                key_version=int(graph["device_key_version"]),
                public_key_fingerprint=str(graph["device_key_fingerprint"]),
            )

            status_response = await client.get(
                f"/api/v2/consent/status/{request_id}", headers=headers
            )
            assert status_response.status_code == 200
            assert status_response.json()["status"] == "approved"

            claim = await client.post(
                f"/api/v2/consent/v3/{request_id}/claim-access", headers=headers
            )
            assert claim.status_code == 200, claim.text
            claim_data = claim.json()
            assert claim_data["patient_id"] == graph["patient_id"]
            assert claim_data["purpose"] == "treatment"
            assert claim_data["scope"] == "clinical"
            assert claim_data["consent_token"]

            replay = await client.post(
                f"/api/v2/consent/v3/{request_id}/claim-access", headers=headers
            )
            assert replay.status_code in {403, 409}

            summary = await client.get(
                f"/api/v2/patient/{claim_data['patient_id']}/summary",
                headers={**headers, "X-Consent-Token": claim_data["consent_token"]},
            )
            assert summary.status_code == 200, summary.text
            assert summary.json()["patient_id"] == graph["patient_id"]
            assert summary.json()["clinical_summary"]["latest_vitals"]

            full_scope = await client.get(
                f"/api/v2/patient/{claim_data['patient_id']}/structured-record",
                headers={**headers, "X-Consent-Token": claim_data["consent_token"]},
            )
            assert full_scope.status_code == 403

        stored_request = json.loads(await redis.get(f"consent_request:{request_id}"))
        assert stored_request["status"] == "approved"
        assert await redis.get(f"consent_access:claim:{request_id}")
        capability_keys = await redis.keys("consent_access:capability:*")
        assert len(capability_keys) == 1

        async with engine.connect() as conn:
            events = (
                await conn.execute(
                    text(
                        "SELECT action, details::text FROM public.audit_ledger "
                        "WHERE action IN ('NFC_CARD_RESOLVED', 'CONSENT_REQUEST_CREATED', "
                        "'CONSENT_APPROVED_SIGNED', 'CONSENT_ACCESS_CLAIMED', "
                        "'PATIENT_RECORD_READ_SUCCESS')"
                    )
                )
            ).all()
        names = {row[0] for row in events}
        assert {
            "NFC_CARD_RESOLVED",
            "CONSENT_REQUEST_CREATED",
            "CONSENT_APPROVED_SIGNED",
            "CONSENT_ACCESS_CLAIMED",
            "PATIENT_RECORD_READ_SUCCESS",
        } <= names
        audit_text = "\n".join(str(row[1]) for row in events)
        assert str(discovery["discovery_handle"]) not in audit_text
        assert str(claim_data["consent_token"]) not in audit_text
        assert str(graph["card_uid"]) not in audit_text
    finally:
        await engine.dispose()
        await redis.close()
        await get_async_redis_client().close()
        get_async_redis_client.cache_clear()
        await get_consent_redis_client().close()
        get_consent_redis_client.cache_clear()
        get_redis_client().close()
        get_redis_client.cache_clear()
        for k, v in prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@dataclass(slots=True)
class EstablishedClinicalAccess:
    client: httpx.AsyncClient
    headers: dict[str, str]
    auth_headers: dict[str, str]
    claim_data: dict[str, Any]
    graph: dict[str, Any]
    request_id: str
    factory: async_sessionmaker
    redis: Redis
    engine: Any


@asynccontextmanager
async def _established_clinical_access() -> AsyncIterator[EstablishedClinicalAccess]:
    """Establish one real routine clinical access flow up to successful record.read.

    This provisions a real loopback graph, authenticates the provider with password + MFA,
    resolves NFC card discovery, creates and signs patient consent with ECDSA P-256,
    claims the consent access capability, and proves baseline HTTP 200 record.read.
    The exact same session and consent capability are then yielded for post-consent
    authoritative trust invalidation testing.
    """
    db_url = _get_db_url()
    redis_url = _get_redis_url()

    env_overrides = {
        "TEST_DATABASE_URL": db_url,
        "DATABASE_URL": db_url,
        "TEST_REDIS_URL": redis_url,
        "UPSTASH_REDIS_URL": redis_url,
        "PATIENT_JWT_SECRET": os.getenv(
            "PATIENT_JWT_SECRET", "test-secret-at-least-32-chars-long-here!!"
        ),
        "OTP_RATE_LIMIT_HMAC_SECRET": os.getenv(
            "OTP_RATE_LIMIT_HMAC_SECRET", "test-secret-at-least-32-chars-long-here!!"
        ),
        "MFA_ENCRYPTION_KEY": os.getenv(
            "MFA_ENCRYPTION_KEY", Fernet.generate_key().decode("utf-8")
        ),
        "ENVIRONMENT": "test",
        "ENV": "test",
    }
    prev_env = {k: os.environ.get(k) for k in env_overrides}
    os.environ.update(env_overrides)

    get_async_engine.cache_clear()
    get_session_factory.cache_clear()
    get_redis_client.cache_clear()
    get_async_redis_client.cache_clear()
    get_consent_redis_client.cache_clear()

    redis = Redis.from_url(redis_url, decode_responses=True)
    await redis.flushdb()
    graph = await _seed_graph(db_url)
    assert _PUBLIC_ID_RE.fullmatch(str(graph["public_patient_id"]))
    patient_token, _, _ = await issue_patient_access_session(
        str(graph["patient_id"]), str(graph["patient_subject"])
    )

    engine = create_async_engine(db_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            login = await client.post(
                "/api/v2/auth/login",
                headers={"User-Agent": "Nexa-True-E2E/1.0"},
                json={
                    "login_identifier": graph["login_identifier"],
                    "password": graph["password"],
                    "hospital_id": graph["hospital_id"],
                },
            )
            assert login.status_code == 200, login.text
            mfa_token = login.json()["mfa_token"]

            mfa_verify = await client.post(
                "/api/v2/auth/mfa/verify",
                headers={"User-Agent": "Nexa-True-E2E/1.0"},
                json={
                    "mfa_token": mfa_token,
                    "totp_code": pyotp.TOTP(graph["totp_secret"]).now(),
                    "hospital_id": graph["hospital_id"],
                },
            )
            assert mfa_verify.status_code == 200, mfa_verify.text
            provider_token = mfa_verify.json()["access_token"]
            headers = _provider_headers(provider_token, str(graph["hospital_id"]))

            nfc = await client.post(
                "/api/v2/nfc/resolve",
                headers=headers,
                json={"card_uid": graph["card_uid"]},
            )
            assert nfc.status_code == 200, nfc.text
            discovery = nfc.json()

            request = await client.post(
                "/api/v2/consent/v3/request",
                headers=headers,
                json={
                    "protocol_version": "nexa-consent-v3",
                    "discovery_handle": discovery["discovery_handle"],
                    "purpose": "treatment",
                    "scope": "clinical",
                    "access_duration_seconds": 900,
                },
            )
            assert request.status_code == 201, request.text
            request_data = request.json()
            request_id = request_data["request_id"]

            await _approve(
                client,
                patient_token=patient_token,
                private_key=graph["private_key"],
                request_id=request_id,
                patient_id=str(graph["patient_id"]),
                device_id=str(graph["device_id"]),
                key_id=str(graph["device_key_id"]),
                key_version=int(graph["device_key_version"]),
                public_key_fingerprint=str(graph["device_key_fingerprint"]),
            )

            claim = await client.post(
                f"/api/v2/consent/v3/{request_id}/claim-access", headers=headers
            )
            assert claim.status_code == 200, claim.text
            claim_data = claim.json()
            auth_headers = {**headers, "X-Consent-Token": claim_data["consent_token"]}

            # Step T4: Baseline routine clinical access succeeds
            summary = await client.get(
                f"/api/v2/patient/{claim_data['patient_id']}/summary",
                headers=auth_headers,
            )
            assert summary.status_code == 200, summary.text
            assert summary.json()["patient_id"] == graph["patient_id"]

            yield EstablishedClinicalAccess(
                client=client,
                headers=headers,
                auth_headers=auth_headers,
                claim_data=claim_data,
                graph=graph,
                request_id=request_id,
                factory=factory,
                redis=redis,
                engine=engine,
            )
    finally:
        await engine.dispose()
        await redis.close()
        await get_async_redis_client().close()
        get_async_redis_client.cache_clear()
        await get_consent_redis_client().close()
        get_consent_redis_client.cache_clear()
        get_redis_client().close()
        get_redis_client.cache_clear()
        for k, v in prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


async def _assert_consent_remains_valid(redis: Redis, request_id: str) -> None:
    stored = json.loads(await redis.get(f"consent_request:{request_id}"))
    assert stored["status"] == "approved"
    assert await redis.get(f"consent_access:claim:{request_id}") is not None
    capability_keys = await redis.keys("consent_access:capability:*")
    assert len(capability_keys) == 1


async def _assert_clinical_eligibility_denial_audit(
    engine: Any, expected_denial_code: str
) -> None:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT details::text FROM public.audit_ledger "
                    "WHERE action = 'CLINICAL_ELIGIBILITY_DENIED' "
                    "ORDER BY timestamp DESC LIMIT 1"
                )
            )
        ).scalar_one_or_none()
        assert row is not None, "CLINICAL_ELIGIBILITY_DENIED audit event not found"
        assert expected_denial_code in row


async def test_true_e2e_post_consent_professional_verification_invalidation() -> None:
    """Case A: Authoritative professional verification suspension immediately denies clinical read."""
    async with _established_clinical_access() as ctx:
        # T5: Mutate professional verification to SUSPENDED in PostgreSQL
        async with ctx.factory() as db:
            prof = (
                await db.execute(
                    select(ProfessionalVerification).where(
                        ProfessionalVerification.provider_id
                        == uuid.UUID(str(ctx.graph["provider_id"]))
                    )
                )
            ).scalar_one()
            prof.status = ProfessionalVerificationStatus.SUSPENDED.value
            await db.commit()

        # Consent in Redis remains valid and untouched
        await _assert_consent_remains_valid(ctx.redis, ctx.request_id)

        # T6-T7: Retry SAME request with SAME session token and SAME consent token
        denied = await ctx.client.get(
            f"/api/v2/patient/{ctx.claim_data['patient_id']}/summary",
            headers=ctx.auth_headers,
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["detail"]["error_code"] == "CLINICAL_ELIGIBILITY_DENIED"
        await _assert_clinical_eligibility_denial_audit(
            ctx.engine, "PROFESSIONAL_SUSPENDED"
        )


async def test_true_e2e_post_consent_facility_verification_invalidation() -> None:
    """Case B: Authoritative facility verification suspension immediately denies clinical read."""
    async with _established_clinical_access() as ctx:
        # T5: Mutate facility verification to SUSPENDED in PostgreSQL
        async with ctx.factory() as db:
            fac = (
                await db.execute(
                    select(FacilityVerification).where(
                        FacilityVerification.facility_id
                        == uuid.UUID(str(ctx.graph["hospital_id"]))
                    )
                )
            ).scalar_one()
            fac.status = FacilityVerificationStatus.SUSPENDED.value
            await db.commit()

        await _assert_consent_remains_valid(ctx.redis, ctx.request_id)

        # T6-T7: SAME request retried -> 403 CLINICAL_ELIGIBILITY_DENIED
        denied = await ctx.client.get(
            f"/api/v2/patient/{ctx.claim_data['patient_id']}/summary",
            headers=ctx.auth_headers,
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["detail"]["error_code"] == "CLINICAL_ELIGIBILITY_DENIED"
        await _assert_clinical_eligibility_denial_audit(
            ctx.engine, "FACILITY_SUSPENDED"
        )


async def test_true_e2e_post_consent_affiliation_trust_invalidation() -> None:
    """Case C: Affiliation trust suspension and deactivation immediately deny clinical read."""
    async with _established_clinical_access() as ctx:
        # C1: Invalidate affiliation trust_status to SUSPENDED (evaluated by ClinicalEligibilityService)
        async with ctx.factory() as db:
            affil = (
                await db.execute(
                    select(ProviderHospitalAffiliation).where(
                        ProviderHospitalAffiliation.provider_id
                        == uuid.UUID(str(ctx.graph["provider_id"])),
                        ProviderHospitalAffiliation.hospital_id
                        == uuid.UUID(str(ctx.graph["hospital_id"])),
                    )
                )
            ).scalar_one()
            affil.trust_status = AffiliationTrustStatus.SUSPENDED.value
            await db.commit()

        await _assert_consent_remains_valid(ctx.redis, ctx.request_id)

        denied = await ctx.client.get(
            f"/api/v2/patient/{ctx.claim_data['patient_id']}/summary",
            headers=ctx.auth_headers,
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["detail"]["error_code"] == "CLINICAL_ELIGIBILITY_DENIED"
        await _assert_clinical_eligibility_denial_audit(
            ctx.engine, "AFFILIATION_SUSPENDED"
        )


async def test_true_e2e_post_consent_clinical_capability_invalidation() -> None:
    """Case D: Stripping record.read capability immediately denies clinical read."""
    async with _established_clinical_access() as ctx:
        # T5: Change affiliation roles to clinical_reviewer (no record.read granted)
        async with ctx.factory() as db:
            affil = (
                await db.execute(
                    select(ProviderHospitalAffiliation).where(
                        ProviderHospitalAffiliation.provider_id
                        == uuid.UUID(str(ctx.graph["provider_id"])),
                        ProviderHospitalAffiliation.hospital_id
                        == uuid.UUID(str(ctx.graph["hospital_id"])),
                    )
                )
            ).scalar_one()
            affil.roles = ["clinical_reviewer"]
            await db.commit()

        await _assert_consent_remains_valid(ctx.redis, ctx.request_id)

        # T6-T7: SAME request retried -> 403 CLINICAL_ELIGIBILITY_DENIED
        denied = await ctx.client.get(
            f"/api/v2/patient/{ctx.claim_data['patient_id']}/summary",
            headers=ctx.auth_headers,
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["detail"]["error_code"] == "CLINICAL_ELIGIBILITY_DENIED"
        await _assert_clinical_eligibility_denial_audit(
            ctx.engine, "CLINICAL_CAPABILITY_NOT_GRANTED"
        )


async def test_true_e2e_post_consent_contact_assurance_invalidation() -> None:
    """Case E: Invalidation of authoritative phone assurance immediately denies clinical read."""
    async with _established_clinical_access() as ctx:
        # T5: Clear authoritative phone verification timestamp
        async with ctx.factory() as db:
            prov = (
                await db.execute(
                    select(ProviderIdentity).where(
                        ProviderIdentity.id == uuid.UUID(str(ctx.graph["provider_id"]))
                    )
                )
            ).scalar_one()
            prov.phone_verified_at = None
            await db.commit()

        await _assert_consent_remains_valid(ctx.redis, ctx.request_id)

        # T6-T7: SAME request retried -> 403 CLINICAL_ELIGIBILITY_DENIED
        denied = await ctx.client.get(
            f"/api/v2/patient/{ctx.claim_data['patient_id']}/summary",
            headers=ctx.auth_headers,
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["detail"]["error_code"] == "CLINICAL_ELIGIBILITY_DENIED"
        await _assert_clinical_eligibility_denial_audit(
            ctx.engine, "CONTACT_VERIFICATION_REQUIRED"
        )


async def test_true_e2e_post_consent_credential_deactivation() -> None:
    """Case F (Optional): Deactivating provider credential immediately invalidates session."""
    async with _established_clinical_access() as ctx:
        # T5: Deactivate provider credential row
        async with ctx.factory() as db:
            cred = (
                await db.execute(
                    select(ProviderCredential).where(
                        ProviderCredential.provider_id
                        == uuid.UUID(str(ctx.graph["provider_id"]))
                    )
                )
            ).scalar_one()
            cred.is_active = False
            await db.commit()

        await _assert_consent_remains_valid(ctx.redis, ctx.request_id)

        # T6-T7: SAME request retried -> 401 Invalid provider credentials
        denied = await ctx.client.get(
            f"/api/v2/patient/{ctx.claim_data['patient_id']}/summary",
            headers=ctx.auth_headers,
        )
        assert denied.status_code == 401, denied.text
        assert denied.json()["detail"] == "Invalid provider credentials"


async def test_true_e2e_post_consent_account_deactivation() -> None:
    """Case G (Optional): Deactivating provider account identity immediately invalidates session."""
    async with _established_clinical_access() as ctx:
        # T5: Deactivate provider identity row
        async with ctx.factory() as db:
            prov = (
                await db.execute(
                    select(ProviderIdentity).where(
                        ProviderIdentity.id == uuid.UUID(str(ctx.graph["provider_id"]))
                    )
                )
            ).scalar_one()
            prov.is_active = False
            await db.commit()

        await _assert_consent_remains_valid(ctx.redis, ctx.request_id)

        # T6-T7: SAME request retried -> 401 Invalid provider credentials
        denied = await ctx.client.get(
            f"/api/v2/patient/{ctx.claim_data['patient_id']}/summary",
            headers=ctx.auth_headers,
        )
        assert denied.status_code == 401, denied.text
        assert denied.json()["detail"] == "Invalid provider credentials"


async def test_existing_grant_erasure_race_and_success_audit(monkeypatch) -> None:
    """Real signed grant, Redis, PostgreSQL, ledger and already-issued sessions."""
    from fastapi import HTTPException

    from app.api.v2 import patient_record_routes as records
    from app.observability import audit_ledger
    from app.security.erasure_registry import create_tombstone

    async with _established_clinical_access() as ctx:
        patient = str(ctx.graph["patient_id"])
        provider = str(ctx.graph["provider_id"])
        path = f"/api/v2/patient/{patient}/summary"
        patient_token, _, _ = await issue_patient_access_session(
            patient, str(ctx.graph["patient_subject"])
        )
        own_headers = {"Authorization": f"Bearer {patient_token}"}
        own = await ctx.client.get("/api/v2/patient/me/timeline", headers=own_headers)
        assert own.status_code == 200 and own.json()["events"]

        async def assert_history():
            async with ctx.factory() as db:
                rows = (await db.execute(text(
                    "SELECT action, status, chain_scope, details::text "
                    "FROM public.audit_ledger WHERE resource = :patient AND actor_id = :provider"
                ), {"patient": patient, "provider": provider})).all()
                visible = await audit_ledger.read_patient_access_history_events(
                    db, patient, limit=10
                )
            success = [r for r in rows if r.action == "PATIENT_RECORD_READ_SUCCESS"]
            assert len(success) == 1
            assert success[0].status == "SUCCESS"
            assert success[0].chain_scope == f"hospital:{ctx.graph['hospital_id']}:consent"
            assert json.loads(success[0][3])["metadata"]["outcome"] == "RESPONSE_PREPARED"
            assert all(ctx.claim_data["consent_token"] not in r[3] for r in rows)
            assert len(visible) == 1 and visible[0]["actor_uid"] == provider
            return [row.status for row in rows if row.action == "PATIENT_RECORD_VIEW_FAILED"]

        await assert_history()

        async def failed_query(db, patient_id):
            raise HTTPException(503, detail={"error_code": "SYNTHETIC_QUERY_FAILURE"})

        with monkeypatch.context() as patch:
            patch.setattr(records, "_medication_history_preview", failed_query)
            failed = await ctx.client.get(path, headers=ctx.auth_headers)
            assert failed.status_code == 503
            assert "clinical_summary" not in failed.json()
        await assert_history()

        append = audit_ledger.append_audit_log

        async def fail_final_only(**kwargs):
            if kwargs["event_type"] == "PATIENT_RECORD_READ_SUCCESS":
                return False
            return await append(**kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(audit_ledger, "append_audit_log", fail_final_only)
            failed = await ctx.client.get(path, headers=ctx.auth_headers)
            assert failed.status_code == 503
            assert "clinical_summary" not in failed.json()
        await assert_history()

        preview = records._medication_history_preview

        async def block_during_query(db, patient_id):
            data = await preview(db, patient_id)
            async with ctx.factory.begin() as other:
                await create_tombstone(
                    other, patient_ref=patient, tenant_id=None, wrapping_key_type="shared"
                )
            return data

        with monkeypatch.context() as patch:
            patch.setattr(records, "_medication_history_preview", block_during_query)
            raced = await ctx.client.get(path, headers=ctx.auth_headers)
            assert raced.status_code == 410
            assert "clinical_summary" not in raced.json()

        await _assert_consent_remains_valid(ctx.redis, ctx.request_id)
        for route, headers in (
            (path, ctx.auth_headers),
            (f"/api/v2/patient/{patient}/timeline", ctx.auth_headers),
            ("/api/v2/patient/me/timeline", own_headers),
            ("/api/v2/patient/me/records", own_headers),
            ("/api/v2/patient/me/summary", own_headers),
            ("/api/v2/patient/me/reports", own_headers),
            ("/api/v2/patient/me/prescriptions", own_headers),
        ):
            denied = await ctx.client.get(route, headers=headers)
            assert denied.status_code == 410
            assert "PATIENT_DATA_ERASED" in denied.text
            assert patient not in denied.text
        assert (await assert_history()).count("PATIENT_DATA_ERASED") >= 3
        async with ctx.factory() as db:
            # Access blocked while the retained, synthetic observation still exists.
            assert await db.scalar(select(Vitals.id).where(
                Vitals.patient_id == uuid.UUID(patient)
            )) is not None
