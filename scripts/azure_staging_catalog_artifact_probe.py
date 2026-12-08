"""Bind the canonical active-catalog verifier to an exact synthetic Azure stage."""

from collections.abc import Mapping
import hmac
from pathlib import Path
import re
from types import MappingProxyType
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import DatabaseConfig
from app.core.database import build_database_connect_args
from app.core.production_runtime import RuntimePreflightError
from app.models.medication_catalog import MedicationCatalogRelease, MedicationCatalogReleaseStatus
from app.services.medication_catalog_runtime import MedicationCatalogRuntimeService
from app.services.medication_catalog_signing import MedicationCatalogSigningError
from scripts.azure_staging_catalog_signer_selection import select_azure_staging_catalog_signer_candidate
from scripts.azure_staging_catalog_signing_config import read_azure_staging_catalog_signing_config
from scripts.azure_staging_runtime_composition_candidate import (
    AzureProbeOperation,
    AzureProbeTarget,
    AzureProviderEvidence,
    AzureProviderProbe,
    CatalogArtifactPin,
)
from scripts.azure_staging_targets import check_database
from scripts.check_azure_staging_catalog_metadata import _reader_identity, open_azure_staging_catalog_verifier

_SYNTHETIC_VERSION = re.compile(r"nexa-staging-synthetic-[a-z0-9][a-z0-9.-]{0,40}")
_READ_ONLY = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
_TARGET = (
    "SELECT current_database(), current_user, current_setting('transaction_read_only'), "
    "current_setting('transaction_isolation')"
)
_DATABASE_ROLE = ("nexacare_staging", "nexa_api_runtime", "on", "repeatable read")


async def _verify_pinned_catalog(
    settings: Mapping[str, str], database: DatabaseConfig, expected: AzureProbeTarget,
) -> None:
    pin = expected.catalog_artifact
    if pin is None:
        raise RuntimePreflightError("AZURE_CATALOG_ARTIFACT_PIN_REQUIRED")
    engine = create_async_engine(
        database.url, echo=False, pool_pre_ping=True, poolclass=NullPool,
        connect_args=build_database_connect_args(database),
    )
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            async with session.begin():
                await session.execute(text(_READ_ONLY))
                actual = (await session.execute(text(_TARGET))).one()
                if tuple(actual) != _DATABASE_ROLE:
                    raise RuntimePreflightError("AZURE_CATALOG_DATABASE_SCOPE_UNVERIFIED")
                releases = (
                    await session.execute(
                        select(MedicationCatalogRelease)
                        .where(MedicationCatalogRelease.status == MedicationCatalogReleaseStatus.ACTIVE.value)
                        .order_by(MedicationCatalogRelease.id)
                        .limit(2)
                    )
                ).scalars().all()

                if len(releases) != 1:
                    raise RuntimePreflightError("AZURE_CATALOG_ACTIVE_RELEASE_UNVERIFIED")
                release = releases[0]
                if (
                    release.id != pin.release_id
                    or not _SYNTHETIC_VERSION.fullmatch(release.version)
                    or not isinstance(release.integrity_digest, str)
                    or not hmac.compare_digest(release.integrity_digest, pin.manifest_sha256)
                    or release.artifact_key_id != expected.endpoint
                ):
                    raise RuntimePreflightError("AZURE_CATALOG_ARTIFACT_PIN_MISMATCH")

                # The canonical verifier reprojects entries/evidence from this
                # same read-only snapshot. Key metadata alone cannot pass.
                with open_azure_staging_catalog_verifier(settings) as verifier:
                    await MedicationCatalogRuntimeService(
                        session, signing_provider=verifier,
                    ).verify_active_release_artifact(release)
    finally:
        await engine.dispose()


def bind_azure_staging_catalog_artifact_probe(
    settings: Mapping[str, str], *, catalog: CatalogArtifactPin,
) -> AzureProviderProbe:
    """Build a callback without DB/Azure I/O; the caller must authorize a hosted run."""
    values = MappingProxyType(dict(settings))
    if (
        values.get("MEDICATION_CATALOG_TEST_SIGNER", "").strip()
        or values.get("MEDICATION_CATALOG_SIGNING_KEY_ID", "").strip()
    ):
        raise RuntimePreflightError("AZURE_CATALOG_ARTIFACT_PROBE_CONFIGURATION_INVALID")
    if (
        type(catalog) is not CatalogArtifactPin
        or not isinstance(catalog.release_id, UUID)
        or catalog.release_id.int == 0
        or not isinstance(catalog.manifest_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", catalog.manifest_sha256) is None
    ):
        raise RuntimePreflightError("AZURE_CATALOG_ARTIFACT_PIN_REQUIRED")
    try:
        if select_azure_staging_catalog_signer_candidate(values) is None:
            raise ValueError
        check_database(values, migration=False)
        ca = values.get("DATABASE_SSL_CA_PATH", "").strip()
        if not ca:
            raise ValueError
        signing_cfg = read_azure_staging_catalog_signing_config(values)
        verifier_identity = _reader_identity(values)
    except (ValueError, MedicationCatalogSigningError):
        raise RuntimePreflightError("AZURE_CATALOG_ARTIFACT_PROBE_TARGET_INVALID") from None

    database = DatabaseConfig(url=values["DATABASE_URL"], echo_sql=False, ssl_ca_path=Path(ca))
    expected = AzureProbeTarget(
        endpoint=signing_cfg.key_identifier, identity_client_id=verifier_identity, catalog_artifact=catalog,
    )

    async def probe(target: AzureProbeTarget) -> AzureProviderEvidence:
        if target != expected:
            raise RuntimePreflightError("AZURE_CATALOG_ARTIFACT_PROBE_TARGET_MISMATCH")
        try:
            await _verify_pinned_catalog(values, database, expected)
        except RuntimePreflightError:
            raise
        except Exception:
            # No database URL, private SDK/provider failures, or manifest content
            # is projected into startup/report receipts.
            raise RuntimePreflightError("AZURE_CATALOG_ARTIFACT_VERIFICATION_FAILED") from None
        return AzureProviderEvidence(AzureProbeOperation.CATALOG_ARTIFACT_SIGNATURE, expected)

    return probe
