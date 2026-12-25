"""Real pg_dump/restore with synthetic local envelope keys and a separate current registry.

Only the test process can see the disconnected copies. A valid but older audit chain
must not be taken as proof that a restore is current.
"""

import asyncio
import json
import secrets
import tempfile
import uuid
from pathlib import Path
from time import perf_counter

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.dek_store import PatientDEKStore
from app.models.erasure_tombstone import ErasureStatus, PatientErasureTombstone
from app.observability import audit_ledger
from app.security.audit_context import (
    AuditDomain,
    bind_trusted_audit_tenant,
    current_audit_context,
    derive_audit_partition,
    reset_trusted_audit_scope,
)
from app.security.erasure_registry import (
    _PatientErasedSignal,
    create_tombstone,
    mark_access_blocked,
)
from app.services.crypto_kms import (
    EncryptedField,
    LocalEnvelopeProvider,
    PatientDataErased,
)
from scripts.verify_audit_partitions import verify_partition
from tests.helpers.qualification_infra import migrate_database_to_head
from tests.helpers.restore_drill import empty_database, snapshot
from tests.integration.test_record_partition_load_postgres import _page, _seed

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def override_deps(monkeypatch):
    # Replace the suite-wide mock fixture. Use real registry checks and audit writes.
    monkeypatch.setenv("ENCRYPTION_BACKEND", "local")
    monkeypatch.setenv("KEK_ROOT_SECRET", secrets.token_urlsafe(48))
    token = bind_trusted_audit_tenant(str(uuid.uuid4()))
    try:
        yield
    finally:
        reset_trusted_audit_scope(token)


async def _head(db, partition):
    assert (
        await verify_partition(db, partition, dry_run=True, require_exists=True) is None
    )
    return (
        await db.execute(
            text("""
        SELECT head_event_id, head_hash, sequence_number FROM audit_chain_heads
        WHERE chain_partition=:partition AND is_healthy
    """),
            {"partition": partition},
        )
    ).one()


async def _denials(db):
    rows = list(await db.scalars(select(PatientErasureTombstone)))
    if not rows or any(
        row.status not in {s.value for s in ErasureStatus}
        or str(uuid.UUID(row.patient_ref)) != row.patient_ref
        or row.wrapping_key_type != "patient"
        for row in rows
    ):
        raise ValueError("No complete synthetic erasure evidence")
    return {row.patient_ref: row for row in rows}


class RestoreHold(RuntimeError):
    """An internally valid snapshot may still lack later erasure or audit evidence."""


async def _verify_checkpoint(db, expected, partition, trusted_head, revision):
    # The independent references are captured from the frozen synthetic source.
    # Any exception keeps the copy isolated. This is not a production cutover tool.
    if (
        await db.execute(text("SELECT version_num FROM alembic_version"))
    ).scalar_one() != revision:
        raise RestoreHold("Schema mismatch")
    if set(await _denials(db)) != expected:
        raise RestoreHold("Erasure mismatch")
    if (
        await db.scalar(
            select(PatientDEKStore.id)
            .where(PatientDEKStore.patient_id.in_([uuid.UUID(ref) for ref in expected]))
            .limit(1)
        )
        is not None
    ):
        raise RestoreHold("Restored key remains")
    if await _head(db, partition) != trusted_head:
        raise RestoreHold("Audit checkpoint mismatch")


async def _replay(current, restored, expected):
    # Test-only replay. The source stays quiescent and the expected set is
    # independent of the backup. Never copy a stronger KMS destruction claim.
    authoritative = await _denials(current)
    if set(authoritative) != expected:
        raise ValueError("Incomplete current erasure evidence")
    existing = await _denials(restored)
    if not existing.keys() <= authoritative.keys():
        raise ValueError("Divergent registry")
    for patient, row in authoritative.items():
        if patient not in existing:
            denial = await create_tombstone(
                restored,
                patient_ref=patient,
                tenant_id=row.tenant_id,
                wrapping_key_type=row.wrapping_key_type,
            )
            await mark_access_blocked(restored, denial)
        await restored.execute(
            delete(PatientDEKStore).where(
                PatientDEKStore.patient_id == uuid.UUID(patient)
            )
        )
    return len(authoritative.keys() - existing.keys())


async def _field(db, patient):
    serialized = await db.scalar(
        text("SELECT value FROM drill_ciphertext WHERE id=:id"), {"id": patient}
    )
    return EncryptedField.deserialize(serialized, "synthetic")


async def _check_access(db, provider, erased, control, histories):
    assert set(await _denials(db)) == {str(p) for p in erased}
    assert list(await db.scalars(select(PatientDEKStore.patient_id))) == [control]
    for patient in erased:
        field = await _field(db, patient)
        with pytest.raises(PatientDataErased):
            await provider.decrypt_field(str(patient), "synthetic", field, db)
        with pytest.raises(PatientDataErased):
            await provider.ensure_active_dek(str(patient), db)
        with pytest.raises(_PatientErasedSignal):
            await _page(db, patient, None, histories[patient])
    await _page(db, control, None, histories[control])
    assert (
        await provider.decrypt_field(
            str(control), "synthetic", await _field(db, control), db
        )
        == "control"
    )


async def test_pre_and_post_erasure_snapshots(monkeypatch, capsys):
    prior, later, control = (uuid.uuid4() for _ in range(3))
    expected = {str(prior), str(later)}
    histories = {}
    partition = derive_audit_partition(current_audit_context(AuditDomain.ERASURE))
    metrics = {}
    writer = LocalEnvelopeProvider()
    # Keep another process's warm cache across the erasure.
    reader = LocalEnvelopeProvider()
    with tempfile.TemporaryDirectory() as folder:
        archive = Path(folder) / "synthetic.dump"
        async with empty_database() as source:
            monkeypatch.setattr(audit_ledger, "get_async_engine", lambda: source)
            await asyncio.to_thread(
                migrate_database_to_head,
                source.url.render_as_string(hide_password=False),
                "head",
            )
            async with AsyncSession(source) as db, db.begin():
                await db.execute(
                    text(
                        "CREATE TABLE drill_ciphertext (id uuid PRIMARY KEY, value text NOT NULL)"
                    )
                )
                for patient in (prior, later, control):
                    await db.execute(
                        text("INSERT INTO public.patients (patient_uuid) VALUES (:id)"),
                        {"id": patient},
                    )
                    histories[patient] = await _seed(db, patient, 23)
                    await writer.ensure_active_dek(str(patient), db)
                    value = "control" if patient == control else "synthetic"
                    field = await writer.encrypt_field(
                        str(patient), "synthetic", value, db
                    )
                    await db.execute(
                        text("INSERT INTO drill_ciphertext VALUES (:id, :value)"),
                        {"id": patient, "value": field.serialize()},
                    )
                    assert (
                        await reader.decrypt_field(str(patient), "synthetic", field, db)
                        == value
                    )
            async with AsyncSession(source) as db:
                assert await writer.destroy_dek(str(prior), db)
                before = await _head(db, partition)
                revision = (
                    await db.execute(text("SELECT version_num FROM alembic_version"))
                ).scalar_one()
                assert revision
            metrics["old_dump_ms"] = await snapshot(source, archive)
            async with AsyncSession(source) as db:
                assert await writer.destroy_dek(str(later), db)
                after = await _head(db, partition)
                assert after.sequence_number == before.sequence_number + 1
                await _check_access(db, reader, [prior, later], control, histories)

            async with empty_database() as old:
                metrics["old_restore_ms"] = await snapshot(old, archive, restore=True)
                # Prove why this copy stays isolated without releasing plaintext.
                async with AsyncSession(old) as db:
                    assert set(await _denials(db)) == {str(prior)}
                    assert later in set(
                        await db.scalars(select(PatientDEKStore.patient_id))
                    )
                    assert await _head(db, partition) == before
                    with pytest.raises(RestoreHold, match="Erasure mismatch"):
                        await _verify_checkpoint(
                            db, expected, partition, after, revision
                        )
                async with AsyncSession(source) as current:
                    # A registry outage must abort the replay without changing the target.
                    async with AsyncSession(old) as db, db.begin():
                        with pytest.raises(DBAPIError):
                            async with current.begin():
                                await current.execute(
                                    text(
                                        "ALTER TABLE patient_erasure_tombstones RENAME TO drill_unavailable"
                                    )
                                )
                                await _replay(current, db, expected)
                        assert set(await _denials(db)) == {str(prior)}
                    start = perf_counter()
                    async with AsyncSession(old) as db, db.begin():
                        with pytest.raises(ValueError, match="Incomplete"):
                            await _replay(current, db, {str(prior)})
                        assert await _replay(current, db, expected) == 1
                    async with AsyncSession(old) as db, db.begin():
                        assert await _replay(current, db, expected) == 0
                metrics["replay_twice_ms"] = round(1000 * (perf_counter() - start), 1)
                async with AsyncSession(old) as db:
                    assert (await _denials(db))[str(later)].status == "access_blocked"
                    await _check_access(db, reader, [prior, later], control, histories)
                    # Internally consistent but stale. Never fabricate missing events.
                    with pytest.raises(RestoreHold, match="Audit checkpoint mismatch"):
                        await _verify_checkpoint(
                            db, expected, partition, after, revision
                        )

            metrics["current_dump_ms"] = await snapshot(source, archive)
            async with empty_database() as fresh:
                metrics["current_restore_ms"] = await snapshot(
                    fresh, archive, restore=True
                )
                async with AsyncSession(fresh) as db:
                    await _verify_checkpoint(db, expected, partition, after, revision)
                    await _check_access(
                        db, LocalEnvelopeProvider(), [prior, later], control, histories
                    )
    with capsys.disabled():
        print("RESTORE_DRILL", json.dumps(metrics))
