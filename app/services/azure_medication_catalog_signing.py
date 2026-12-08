"""Synthetic Azure catalog adapter; no runtime, credential, or startup activation."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from app.services.medication_catalog_signing import (
    CATALOG_SIGNATURE_ALGORITHM,
    MedicationCatalogSigningError,
    _require_sha256_digest,
)
from scripts.azure_staging_catalog_signing_config import (
    read_azure_staging_catalog_signing_config,
)

_PROVIDER = "azure_key_vault_catalog"
_AZURE_SIGNATURE_ALGORITHM = "ES256"
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _provider_ready_public_key(key, expected_id: str) -> ec.EllipticCurvePublicKey:
    """Read only the public point of the exact enabled, dedicated key version."""
    now = datetime.now(timezone.utc)
    props = key.properties
    jwk = key.key
    if (
        key.id != expected_id
        or props.enabled is not True
        or key.key_type not in {"EC", "EC-HSM"}
        or jwk.crv != "P-256"
        or set(key.key_operations or ()) != {"sign", "verify"}
        or jwk.d is not None
        or (props.not_before is not None and props.not_before > now)
        or (props.expires_on is not None and props.expires_on <= now)
        or not isinstance(jwk.x, bytes)
        or not isinstance(jwk.y, bytes)
        or len(jwk.x) != 32
        or len(jwk.y) != 32
    ):
        raise MedicationCatalogSigningError("CATALOG_SIGNING_KEY_NOT_READY")
    return ec.EllipticCurvePublicNumbers(
        int.from_bytes(jwk.x, "big"),
        int.from_bytes(jwk.y, "big"),
        ec.SECP256R1(),
    ).public_key()


def _jose_to_der(signature: bytes) -> bytes:
    """Translate Azure ES256 R||S to the existing catalog DER wire format."""
    if not isinstance(signature, bytes) or len(signature) != 64:
        raise MedicationCatalogSigningError("CATALOG_SIGNATURE_INVALID")
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:], "big")
    if not (0 < r < _P256_ORDER and 0 < s < _P256_ORDER):
        raise MedicationCatalogSigningError("CATALOG_SIGNATURE_INVALID")
    return utils.encode_dss_signature(r, s)


def _verify(public_key: ec.EllipticCurvePublicKey, digest: bytes, signature: bytes) -> bool:
    if not isinstance(signature, bytes) or not 8 <= len(signature) <= 72:
        return False
    try:
        public_key.verify(signature, digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


class AzureStagingMedicationCatalogSigningProvider:
    """Dedicated versioned signer; omit the signing client for verification only.

    Callers supply independently scoped Key Vault clients. The key reader needs
    only public-key metadata access. A release publisher may separately supply a
    signing client; no local private key or other provider can substitute.
    """

    def __init__(
        self,
        settings: Mapping[str, str],
        *,
        key_client,
        signing_client=None,
    ) -> None:
        if settings.get("MEDICATION_CATALOG_SIGNING_PROVIDER") != _PROVIDER:
            raise MedicationCatalogSigningError("AZURE_CATALOG_PROVIDER_REQUIRED")
        config = read_azure_staging_catalog_signing_config(settings)
        self._key_id = config.key_identifier
        self._name, self._version = self._key_id.rsplit("/", 2)[-2:]
        self._key_client = key_client
        self._signing_client = signing_client

    @property
    def key_identifier(self) -> str:
        return self._key_id

    @property
    def signature_algorithm(self) -> str:
        return CATALOG_SIGNATURE_ALGORITHM

    async def _get_public_key(self) -> ec.EllipticCurvePublicKey:
        try:
            key = await asyncio.to_thread(
                self._key_client.get_key,
                self._name,
                version=self._version,
                logging_enable=False,
            )
        except Exception:
            raise MedicationCatalogSigningError("CATALOG_SIGNING_PROVIDER_UNAVAILABLE") from None
        try:
            return _provider_ready_public_key(key, self._key_id)
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise MedicationCatalogSigningError("CATALOG_SIGNING_KEY_NOT_READY") from None

    async def assert_ready(self) -> None:
        """Check metadata only; no signing, active artifact or startup evidence."""
        await self._get_public_key()

    async def sign_release_digest(self, digest: bytes) -> bytes:
        _require_sha256_digest(digest)
        if self._signing_client is None:
            raise MedicationCatalogSigningError("AZURE_CATALOG_SIGNING_NOT_ALLOWED")
        public_key = await self._get_public_key()
        try:
            response = await asyncio.to_thread(
                self._signing_client.sign,
                _AZURE_SIGNATURE_ALGORITHM,
                digest,
                logging_enable=False,
            )
        except Exception:
            raise MedicationCatalogSigningError("CATALOG_SIGNING_PROVIDER_UNAVAILABLE") from None
        if (
            getattr(response, "key_id", None) != self._key_id
            or getattr(response, "algorithm", None) != _AZURE_SIGNATURE_ALGORITHM
        ):
            raise MedicationCatalogSigningError("CATALOG_SIGNATURE_INVALID")
        signature = _jose_to_der(getattr(response, "signature", None))
        if not _verify(public_key, digest, signature):
            raise MedicationCatalogSigningError("CATALOG_SIGNATURE_INVALID")
        return signature

    async def verify_release_signature(self, digest: bytes, signature: bytes) -> bool:
        _require_sha256_digest(digest)
        if not isinstance(signature, bytes) or not 8 <= len(signature) <= 72:
            return False
        return _verify(await self._get_public_key(), digest, signature)
