"""Offline interop; generated keys, no Azure services or patient data."""

import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from app.services.azure_medication_catalog_signing import (
    AzureStagingMedicationCatalogSigningProvider,
)
from app.services.medication_catalog_signing import (
    MedicationCatalogSigningError,
    signature_from_text,
    signature_to_text,
)

KEY = "https://nexa-demo-cat-fixture.vault.azure.net/keys/nexa-demo-catalog-signing/" + "a" * 32
SETTINGS = {
    "ENVIRONMENT": "staging",
    "NEXA_AZURE_STAGING_PROFILE": "azure-only",
    "MEDICATION_CATALOG_SIGNING_PROVIDER": "azure_key_vault_catalog",
    "AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": "YES",
    "AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID": KEY,
}
DIGEST = hashlib.sha256(b"synthetic catalog").digest()
PREHASHED = ec.ECDSA(utils.Prehashed(hashes.SHA256()))


class AzureStagingCatalogSignatureInteropTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.public = self.private.public_key()
        point = self.public.public_numbers()
        self.key = SimpleNamespace(
            id=KEY,
            key_type="EC",
            key_operations=["sign", "verify"],
            key=SimpleNamespace(
                crv="P-256", d=None,
                x=point.x.to_bytes(32, "big"), y=point.y.to_bytes(32, "big"),
            ),
            properties=SimpleNamespace(enabled=True, not_before=None, expires_on=None),
        )
        self.reader = Mock()
        self.reader.get_key.return_value = self.key
        self.remote = Mock()
        self.remote.sign.side_effect = self._sign

    def _sign(self, algorithm, digest, *, logging_enable):
        assert algorithm == "ES256" and logging_enable is False
        r, s = utils.decode_dss_signature(self.private.sign(digest, PREHASHED))
        return SimpleNamespace(
            key_id=KEY, algorithm="ES256", signature=r.to_bytes(32, "big") + s.to_bytes(32, "big")
        )

    def _provider(self, signing=False, settings=SETTINGS):
        return AzureStagingMedicationCatalogSigningProvider(
            settings, key_client=self.reader, signing_client=self.remote if signing else None
        )

    async def test_jose_signing_interops_with_existing_der_text_and_no_double_hash(self):
        signer = self._provider(signing=True)
        raw = await signer.sign_release_digest(DIGEST)
        self.assertEqual(signer.signature_algorithm, "ECDSA_SHA_256")
        self.assertEqual(signer.key_identifier, KEY)
        self.remote.sign.assert_called_once_with("ES256", DIGEST, logging_enable=False)
        self.reader.get_key.assert_called_once_with(
            "nexa-demo-catalog-signing", version="a" * 32, logging_enable=False
        )
        der = signature_from_text(signature_to_text(raw))
        self.public.verify(der, DIGEST, PREHASHED)
        self.assertTrue(await self._provider().verify_release_signature(DIGEST, der))
        self.assertFalse(await self._provider().verify_release_signature(
            hashlib.sha256(DIGEST).digest(), der
        ))

    async def test_verifier_never_signs_and_rejects_other_key_and_invalid_der(self):
        verifier = self._provider()
        await verifier.assert_ready()
        with self.assertRaisesRegex(MedicationCatalogSigningError, "^AZURE_CATALOG_SIGNING_NOT_ALLOWED$"):
            await verifier.sign_release_digest(DIGEST)
        wrong_key_sig = ec.generate_private_key(ec.SECP256R1()).sign(DIGEST, PREHASHED)
        self.assertFalse(await verifier.verify_release_signature(DIGEST, wrong_key_sig))
        self.assertFalse(await verifier.verify_release_signature(DIGEST, b"0" * 10))
        self.remote.sign.assert_not_called()

    async def test_wrong_response_key_non_jose_and_wrong_signature_fail_closed(self):
        for response in (
            SimpleNamespace(key_id=KEY[:-1] + "b", algorithm="ES256", signature=b"1" * 64),
            SimpleNamespace(key_id=KEY, algorithm="ES384", signature=b"1" * 64),
            SimpleNamespace(key_id=KEY, algorithm="ES256", signature=b"0" * 63),
            SimpleNamespace(key_id=KEY, algorithm="ES256", signature=b"\0" * 64),
            SimpleNamespace(key_id=KEY, algorithm="ES256", signature=b"1" * 64),
        ):
            with self.subTest(response_length=len(response.signature)):
                self.remote.sign.side_effect = None
                self.remote.sign.return_value = response
                with self.assertRaisesRegex(MedicationCatalogSigningError, "^CATALOG_SIGNATURE_INVALID$"):
                    await self._provider(signing=True).sign_release_digest(DIGEST)

    async def test_disabled_expired_future_non_dedicated_and_wrong_version_keys_deny(self):
        now = datetime.now(timezone.utc)
        options = [
            (self.key, "id", KEY[:-1] + "b"),
            (self.key.properties, "enabled", False),
            (self.key.properties, "not_before", now + timedelta(minutes=1)),
            (self.key.properties, "expires_on", now - timedelta(minutes=1)),
            (self.key, "key_operations", ["sign", "verify", "wrapKey"]),
            (self.key.key, "crv", "P-384"),
            (self.key.key, "x", b"\0" * 32),
            (self.key.key, "d", b"value must never be accepted"),
        ]
        for obj, attr, bad in options:
            saved = getattr(obj, attr)
            with self.subTest(attr=attr):
                try:
                    setattr(obj, attr, bad)
                    with self.assertRaisesRegex(MedicationCatalogSigningError, "^CATALOG_SIGNING_KEY_NOT_READY$"):
                        await self._provider(signing=True).sign_release_digest(DIGEST)
                finally:
                    setattr(obj, attr, saved)
        self.remote.sign.assert_not_called()

    async def test_wrong_scope_missing_provider_or_unpinned_key_fails_before_io(self):
        for settings in (
            SETTINGS | {"ENVIRONMENT": "production"},
            SETTINGS | {"MEDICATION_CATALOG_SIGNING_PROVIDER": "aws"},
            SETTINGS | {"NEXA_AZURE_STAGING_PROFILE": "hybrid"},
            SETTINGS | {"AZURE_MEDICATION_CATALOG_SIGNING_SYNTHETIC_ONLY": "NO"},
            SETTINGS | {"AZURE_MEDICATION_CATALOG_SIGNING_KEY_ID": KEY.rsplit("/", 1)[0]},
        ):
            with self.subTest(settings=list(settings)):
                with self.assertRaises(MedicationCatalogSigningError):
                    self._provider(settings=settings)
        self.reader.get_key.assert_not_called()
        self.remote.sign.assert_not_called()

    async def test_provider_error_is_value_free_and_invalid_digest_does_not_call_azure(self):
        with self.assertRaisesRegex(MedicationCatalogSigningError, "^INVALID_RELEASE_DIGEST$"):
            await self._provider(signing=True).sign_release_digest(b"bad")
        self.reader.get_key.assert_not_called()
        self.reader.get_key.side_effect = RuntimeError("synthetic-private-value")
        with self.assertRaisesRegex(MedicationCatalogSigningError, "^CATALOG_SIGNING_PROVIDER_UNAVAILABLE$") as exc:
            await self._provider().assert_ready()
        self.assertTrue(exc.exception.__suppress_context__)
        self.remote.sign.assert_not_called()

    async def test_existing_release_assessor_binds_exact_manifest_key_and_signature(self):
        from app.models.medication_catalog import MedicationCatalogReleaseStatus
        from app.services.medication_catalog_manifest import build_release_manifest_bytes, sha256_hex
        from app.services.medication_catalog_release_readiness import (
            assess_release_readiness,
            parse_source_metadata,
        )
        from tests.test_medication_catalog_release_readiness import (
            NOW, _bind_reviews, _entry, _evidence, _release, _source_payload,
        )

        release = _release(status=MedicationCatalogReleaseStatus.QUALIFIED.value)
        entry = _entry(release)
        evidence = _evidence(release, entry)
        digest, reviewer, _ = _bind_reviews(release, entry, evidence)
        entry.v1_universal_allowed = True
        entry.entry_integrity_digest = digest
        release.qualified_by, release.qualified_at = reviewer, NOW
        by_entry = {entry.id: evidence}
        manifest = build_release_manifest_bytes(release, [entry], by_entry)
        release.canonical_manifest = manifest.decode("utf-8")
        release.integrity_digest = sha256_hex(manifest)
        publisher = self._provider(signing=True)
        verifier = self._provider()
        release.artifact_key_id = publisher.key_identifier
        release.signature_algorithm = publisher.signature_algorithm
        signature = await publisher.sign_release_digest(bytes.fromhex(release.integrity_digest))
        release.artifact_signature = signature_to_text(signature)

        async def assess():
            return await assess_release_readiness(
                release=release, entries=[entry], evidence_by_entry=by_entry,
                latest_emergency_by_code={}, active_release_count=0,
                provenance=parse_source_metadata(_source_payload()),
                package_digest_verified=True, signing_provider=verifier,
            )

        good = await assess()
        self.assertTrue(good.signer_ready and good.signature_verified and good.activation_ready)
        release.artifact_key_id = KEY[:-1] + "b"
        wrong_key = await assess()
        self.assertTrue(wrong_key.signer_ready)
        self.assertFalse(wrong_key.signature_verified or wrong_key.activation_ready)
        release.artifact_key_id = KEY
        release.artifact_signature = signature_to_text(self.private.sign(DIGEST, PREHASHED))
        wrong_digest = await assess()
        self.assertFalse(wrong_digest.signature_verified or wrong_digest.activation_ready)
        release.artifact_signature = None
        missing = await assess()
        self.assertTrue(missing.signer_ready)
        self.assertFalse(missing.signature_verified or missing.activation_ready)
        self.remote.sign.assert_called_once()
