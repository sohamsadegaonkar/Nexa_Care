"""Idempotent PUT receipts. No payload bytes, storage URLs or access credentials."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass

from sqlalchemy import Integer, String, column, table, select, text, update, func
from sqlalchemy.dialects.postgresql import JSONB, insert, UUID
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.security.audit_context import AuditContext, AuditDomain, derive_audit_partition
from app.services.audit_outbox import enqueue_audit_event

ARCHIVE = "provider.archive.put.v1"
STAGE = "provider.stage.put.v1"
_RECOVERY_ACTIONS = {
    ARCHIVE: frozenset({"archive_cleanup", "retained"}),
    STAGE: frozenset({"stage_cleanup"}),
}
# Existing mutation ledger. Each reserved PUT has its own server-generated ID.
receipts = table(
    "mutation_idempotency",
    column("id", UUID(as_uuid=True)),
    column("tenant_id", String),
    column("actor_id", String),
    column("operation", String),
    column("resource_id", String),
    column("idempotency_key", String),
    column("request_hash", String),
    column("response_status", Integer),
    column("response_payload", JSONB),
    column("created_at"),
    column("retention_expires_at"),
    schema="public",
)


def namespace(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class ObjectReceipt:
    operation: str
    tenant: uuid.UUID
    resource: uuid.UUID

    @property
    def scope(self):
        return (
            receipts.c.tenant_id == str(self.tenant),
            receipts.c.operation == self.operation,
            receipts.c.idempotency_key == str(self.resource),
            receipts.c.resource_id == str(self.resource),
        )

    async def read(self, db: AsyncSession):
        return (
            await db.execute(select(receipts).where(*self.scope).with_for_update())
        ).one_or_none()

    async def create(self, db: AsyncSession, digest: str, payload: dict):
        stmt = insert(receipts).values(
            tenant_id=str(self.tenant),
            actor_id="SYSTEM_PIPELINE",
            operation=self.operation,
            resource_id=str(self.resource),
            idempotency_key=str(self.resource),
            request_hash=digest,
            response_status=202,
            response_payload=payload,
        )
        await db.execute(
            stmt.on_conflict_do_nothing(
                index_elements=["tenant_id", "operation", "idempotency_key"]
            )
        )
        current = await self.read(db)
        if (
            current is None
            or current.request_hash != digest
            or current.response_payload != payload
        ):
            raise ValueError("Provider object receipt conflict")

    async def mark(self, db: AsyncSession, state: str, **changes):
        values = {"state": state, **changes}
        # A delayed PUT acknowledgement cannot reopen an accepted or cleaned object.
        allowed = {
            "stored": ("reserved",),
            "accepted": ("stored",),
            "retained": ("reserved", "stored"),
            "cleaned": ("stored",),
        }[state]
        result = await db.execute(
            update(receipts)
            .where(
                *self.scope, receipts.c.response_payload["state"].astext.in_(allowed)
            )
            .values(
                response_status=200
                if state in {"accepted", "cleaned", "retained"}
                else 202,
                response_payload=receipts.c.response_payload.concat(values),
            )
        )
        if result.rowcount != 1:
            raise ValueError("Provider object receipt missing")

    async def audit(self, db: AsyncSession, action: str) -> None:
        """Publish completion only with the caller's successful transaction."""
        await self._checked_audit(db, action, requested=False)

    async def request_cleanup(self, db: AsyncSession, action: str) -> None:
        """A remote DELETE or unlink cannot roll back with the receipt."""
        if not isinstance(db.bind, AsyncEngine) or action == "retained":
            raise ValueError("Independent recovery audit unavailable")
        # Bound pool and row-lock waits. Never commit the caller's transaction
        # or release its ownership locks to make the request durable.
        async with asyncio.timeout(5):
            async with AsyncSession(db.bind) as journal, journal.begin():
                await self._checked_audit(journal, action, requested=True)
            # Re-read after independent commit and lock through the side effect.
            # A disappeared or dead-lettered request must not be recreated here.
            await self._checked_audit(db, action, requested=True, verify_only=True)

    async def _checked_audit(
        self,
        db: AsyncSession,
        action: str,
        *,
        requested: bool,
        verify_only: bool = False,
    ) -> None:
        if (
            not isinstance(self.tenant, uuid.UUID)
            or not isinstance(self.resource, uuid.UUID)
            or action not in _RECOVERY_ACTIONS.get(self.operation, ())
        ):
            raise ValueError("Invalid provider recovery action")
        # ProviderUpload binds tenant to the authenticated hospital. Workers
        # use the same persisted binding, independent of ambient request state.
        tenant = str(self.tenant)
        context = AuditContext(
            tenant_id=tenant, hospital_id=tenant, domain=AuditDomain.PIPELINE
        )
        # The ledger interprets a bare UUID target as a patient reference.
        target = "provider-object:" + namespace(
            f"{tenant}:{self.operation}:{self.resource}"
        )
        event = (
            "PROVIDER_OBJECT_RECOVERY_REQUESTED"
            if requested
            else "PROVIDER_OBJECT_RECOVERY"
        )
        status = "STARTED" if requested else "SUCCESS"
        key = f"{target}:{action}" + (":requested" if requested else "")
        metadata = {"operation": self.operation, "action": action}
        if not verify_only:
            await enqueue_audit_event(
                db,
                audit_context=context,
                actor_id="SYSTEM_PIPELINE",
                event_type=event,
                idempotency_key=key,
                target_id=target,
                patient_id=None,
                status=status,
                metadata=metadata,
            )
        # enqueue uses ON CONFLICT DO NOTHING. A conflicting or dead-lettered
        # entry cannot attest to this cleanup. Confirm it before any delete.
        row = (
            await db.execute(
                text("""SELECT actor_id, event_type, chain_partition, patient_id, payload, status
                    FROM public.audit_outbox
                    WHERE tenant_id=:tenant AND idempotency_key=:key FOR UPDATE"""),
                {"tenant": tenant, "key": key},
            )
        ).one_or_none()
        if (
            row is None
            or row.status not in {"pending", "processing", "processed"}
            or row.actor_id != "SYSTEM_PIPELINE"
            or row.event_type != event
            or row.chain_partition != derive_audit_partition(context)
            or row.patient_id is not None
            or row.payload
            != {
                "target_id": target,
                "status": status,
                "metadata": metadata,
                "tenant_id": tenant,
                "hospital_id": tenant,
                "audit_domain": context.domain.value,
            }
        ):
            raise ValueError("Provider recovery audit unavailable")

    async def hold(self, db: AsyncSession):
        """Quarantine may end local processing while remote consumption is unknown."""
        await db.execute(
            update(receipts)
            .where(*self.scope)
            .values(response_payload=receipts.c.response_payload.concat({"hold": True}))
        )

    async def defer(self, db: AsyncSession):
        # Keyset equivalent: rotate failed receipts behind every untouched one.
        await defer_receipt(db, *self.scope)


async def defer_receipt(db: AsyncSession, *scope) -> None:
    await db.execute(
        update(receipts)
        .where(*scope)
        .values(
            response_payload=receipts.c.response_payload.concat(
                func.jsonb_build_object(
                    "last_check", func.extract("epoch", func.clock_timestamp())
                )
            )
        )
    )
