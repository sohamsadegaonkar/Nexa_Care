"""Transactional persistence boundary for durable audit events."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.security.audit_context import AuditContext, derive_audit_partition

_OUTBOX_INSERT = """
    INSERT INTO public.audit_outbox
        (id, event_id, idempotency_key, chain_partition, event_type, actor_id,
         tenant_id, patient_id, payload, status, attempt_count, available_at, created_at)
    VALUES
        (gen_random_uuid(), gen_random_uuid(), :idempotency_key, :chain_partition,
         :event_type, :actor_id, :tenant_id, :patient_id, CAST(:payload AS JSONB),
         'pending', 0, now(), now())
"""
_OUTBOX_INSERT_TENANT_SQL = text(
    _OUTBOX_INSERT
    + """
    ON CONFLICT (tenant_id, idempotency_key) WHERE tenant_id IS NOT NULL
    DO NOTHING
    """
)
_OUTBOX_INSERT_GLOBAL_SQL = text(
    _OUTBOX_INSERT
    + """
    ON CONFLICT (idempotency_key) WHERE tenant_id IS NULL
    DO NOTHING
    """
)


def _event_payload(
    audit_context: AuditContext,
    target_id: str,
    status: str,
    metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "target_id": str(target_id),
        "status": status,
        "metadata": metadata or {},
        "tenant_id": audit_context.tenant_id,
        "hospital_id": audit_context.hospital_id,
        "audit_domain": audit_context.domain.value,
    }


async def tenant_audit_matches(
    db: AsyncSession,
    *,
    audit_context: AuditContext,
    idempotency_key: str,
    actor_id: str,
    event_type: str,
    target_id: str,
    patient_id: str | None,
    status: str = "SUCCESS",
    metadata: dict[str, Any] | None = None,
) -> bool:
    """Lock and verify a tenant event. An ignored insert conflict proves nothing."""
    if not audit_context.tenant_id:
        return False
    row = (
        await db.execute(
            text("""
                SELECT actor_id, event_type, chain_partition, patient_id, payload, status
                FROM public.audit_outbox
                WHERE tenant_id=:tenant AND idempotency_key=:key FOR UPDATE
            """),
            {"tenant": audit_context.tenant_id, "key": idempotency_key},
        )
    ).one_or_none()
    expected = _event_payload(audit_context, target_id, status, metadata)
    return (
        row is not None
        and row.status in {"pending", "processing", "processed"}
        and row.actor_id == str(actor_id)
        and row.event_type == event_type
        and row.chain_partition == derive_audit_partition(audit_context)
        and (str(row.patient_id) if row.patient_id is not None else None) == patient_id
        and json.dumps(row.payload, sort_keys=True)
        == json.dumps(expected, sort_keys=True)
    )


async def enqueue_audit_event(
    db: AsyncSession,
    *,
    audit_context: AuditContext,
    idempotency_key: str,
    actor_id: str,
    event_type: str,
    target_id: str,
    patient_id: str | None,
    status: str = "SUCCESS",
    metadata: dict[str, Any] | None = None,
) -> None:
    """Stage an audit event on ``db`` without committing its transaction."""
    payload = _event_payload(audit_context, target_id, status, metadata)
    await db.execute(
        (
            _OUTBOX_INSERT_TENANT_SQL
            if audit_context.tenant_id is not None
            else _OUTBOX_INSERT_GLOBAL_SQL
        ),
        {
            "idempotency_key": idempotency_key,
            "chain_partition": derive_audit_partition(audit_context),
            "event_type": event_type,
            "actor_id": str(actor_id),
            "tenant_id": audit_context.tenant_id,
            "patient_id": str(patient_id) if patient_id is not None else None,
            "payload": json.dumps(payload, sort_keys=True, separators=(",", ":")),
        },
    )
