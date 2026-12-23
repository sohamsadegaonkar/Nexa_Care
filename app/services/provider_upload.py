"""Transaction-scoped duplicate detection for the provider upload route."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pipeline import DocumentStorage, ExtractionJob


class UploadConflict(RuntimeError):
    """No details about another provider's document may escape this boundary."""


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ProviderUpload:
    tenant: uuid.UUID
    patient: uuid.UUID
    actor: str
    consent: str
    digest: str
    mime: str
    source: str
    related: uuid.UUID | None
    relation: str | None
    key: str | None

    @property
    def scope(self) -> dict[str, str]:
        # Never persist or forward a caller's raw key as an OCR request ID.
        return {
            "tenant": str(self.tenant),
            "actor": self.actor,
            "key": _digest(self.actor, self.key),
            "fingerprint": _digest(
                self.patient,
                self.consent,
                self.digest,
                self.mime,
                self.source,
                self.related,
                self.relation,
            ),
        }

    async def lock_content(self, db: AsyncSession) -> None:
        # Also serializes cleanup after a lost COMMIT acknowledgement.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:lock)"),
            {
                "lock": int(
                    _digest(
                        "provider-document", self.tenant, self.patient, self.digest
                    )[:15],
                    16,
                )
            },
        )

    async def resolve(self, db: AsyncSession) -> tuple[ExtractionJob | None, bool]:
        """Lock key before content. Hold both through the acceptance transaction."""
        prior = None
        if self.key is not None:
            scope = self.scope
            await db.execute(
                text("SELECT pg_advisory_xact_lock(:lock)"),
                {"lock": -1 - int(_digest(self.tenant, scope["key"])[:15], 16)},
            )
            prior = (
                await db.execute(
                    text("""
                SELECT request_hash, resource_id FROM public.mutation_idempotency
                WHERE tenant_id=:tenant AND operation='provider.upload.v1'
                  AND idempotency_key=:key AND actor_id=:actor
            """),
                    scope,
                )
            ).one_or_none()
            if prior and prior.request_hash != scope["fingerprint"]:
                raise UploadConflict
        await self.lock_content(db)
        document = await db.scalar(
            select(DocumentStorage).where(
                DocumentStorage.tenant_id == self.tenant,
                DocumentStorage.patient_id == self.patient,
                DocumentStorage.content_hash == self.digest,
            )
        )
        if document is None:
            if prior:
                raise UploadConflict
            return None, False
        if self.related and not prior:
            raise UploadConflict
        query = select(ExtractionJob).where(
            ExtractionJob.document_id == document.id,
            ExtractionJob.tenant_id == self.tenant,
            ExtractionJob.patient_id == self.patient,
            ExtractionJob.authorization_provider_id == self.actor,
            ExtractionJob.consent_request_id == self.consent,
        )
        if prior:
            query = query.where(ExtractionJob.id == uuid.UUID(prior.resource_id))
        job = await db.scalar(query.order_by(ExtractionJob.created_at.desc()).limit(1))
        if job is None:
            raise UploadConflict
        return job, prior is not None

    async def remember(self, db: AsyncSession, job_id: uuid.UUID) -> None:
        if self.key is not None:
            await db.execute(
                text("""
                INSERT INTO public.mutation_idempotency
                    (tenant_id, actor_id, operation, resource_id, idempotency_key,
                     request_hash, response_status)
                VALUES (:tenant, :actor, 'provider.upload.v1', :job, :key, :fingerprint, 202)
            """),
                {**self.scope, "job": str(job_id)},
            )
