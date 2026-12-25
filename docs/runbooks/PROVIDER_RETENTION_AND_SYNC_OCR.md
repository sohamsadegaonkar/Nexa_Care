# Provider storage recovery and synchronous OCR holds

Use this procedure for encrypted provider uploads and their temporary OCR sources. Keep multipage OCR disabled by default. No step authorizes live deletion or clinical publication.

## Review a storage hold

1. In an isolated environment, run `reconcile_archives(db, storage, dry_run=True)` or `stager.cleanup_terminal_attempts(db, dry_run=True)` inside a read-only operational review. These functions use row locks, so use a transaction that supports locking. End the transaction promptly. Review aggregate outcomes only. Do not launch the ingestion worker for an inspection because its scheduled sweep enables cleanup.
2. Verify the authenticated hospital scope and the exact write receipt. The archive sweep waits one hour. The terminal staging sweep waits 15 minutes. The default page is 25. Applying a sweep rotates blocked receipts. A dry run leaves the cursor unchanged. A reserved archive needs a separate generation confirmation pass. An unacknowledged Azure write stays held.
3. Retain the object if an accepted record, active job, conflicting write, changed content, erasure block, unresolved ownership or unavailable metadata prevents verification. An expired database retention timestamp removes only that time restriction. An explicit hold still wins. Never clear a hold to finish a batch.
4. Require the independently committed operational request and the locked completion event before a physical delete. A lost reply may leave only the request committed. Resume the same receipt through normal recovery. A changed current generation, hidden version or access error needs investigation. Never retry by key, bypass governance retention or remove a delete marker.
5. Confirm one request for the physical operation and one completion for the committed receipt. A previously absent object needs no new physical request. Provider recovery logs and tickets must omit patient details, source addresses, filenames, credentials, tokens and OCR contents.

| Store | Evidence required for cleanup |
| --- | --- |
| S3 archive and staging | Exact version, ETag, KMS encryption, checksum and explicit legal hold OFF. The version-specific retention response must prove no policy or an expired policy. An absent lock header or inaccessible retention record keeps the object held. Confirm the version returned by DELETE. |
| Azure synthetic archive | Private container with explicit negative hold and container-policy flags. Match current and pinned blob properties, released version retention, ETag and ciphertext digest. Use conditional version-only download and DELETE. Require the exact version to return BlobNotFound after deletion. |
| Local encrypted archive | Verify one link and the ciphertext hash. Close the read handle, check the canonical path, regular file, generation, size and modification time again, then unlink. Protect the directory against external writers. |

Cloud provider `delete_document` calls with a reference alone fail closed. Patient storage follows its separate lifecycle. A cleanup receipt does not prove permanent purging from backups or soft-delete storage.

## Resolve an ambiguous synchronous start

Only the original uploading clinician with current review authority, the clinical reviewer role and a valid matching consent grant can make a decision. An unknown outcome stays quarantined. An expired lease, timeout or missing response cannot establish rejection.

1. Correlate the provider's independent confirmation with the job and attempt in an approved restricted evidence system. Obtain a random UUIDv4 reference to that evidence. Never paste a result, document, patient identifier or provider response into the decision. If the provider cannot confirm the outcome, escalate and keep the hold.
2. Use the existing authorized job status response. Capture `sync_reconciliation_case_id`, `sync_reconciliation_attempt` and `sync_reconciliation_version`. Without all three, stop. Older jobs without a bound dispatch receipt need separate investigation. Never synthesize a receipt or reset the job.
3. Submit the following fields to `POST /api/v2/pipeline/failure-quarantines/{case_id}/disposition` through the authenticated client. Use the returned case ID and current `X-Consent-Token`. Keep credentials out of URLs and logs.

| Field | Required value |
| --- | --- |
| `kind` | `SYNC_OCR` |
| `expected_attempt` and `expected_version` | The two positive integers from job status |
| `disposition` | `CONFIRMED_PROCESSED` or `CONFIRMED_NOT_PROCESSED` |
| `evidence_id` | Opaque UUIDv4 from the evidence system |
| `idempotency_key` | New random UUIDv4 for this decision, retained across retries |

4. On a lost reply, replay the identical decision and case ID after confirming current access. A conflict requires rereading status. On authorization denial, erasure or missing ownership, stop. On audit unavailability, investigate the operational chain before retrying. Never switch keys to force a second outcome.
5. Verify one terminal decision and one operational disposition audit. The decision records a human attestation. The service cannot independently verify an external ticket. Both outcomes keep the job quarantined, non-retryable and closed to clinical publication. They do not retrieve OCR output, unlock the source or change consent. Any future reprocessing needs a separately reviewed workflow.

## Dispatch ledger and retention review

The `provider.sync.dispatch.v1` operation uses the existing mutation ledger.
Every external synchronous start creates a binding, including calls that later
succeed. A 202 receipt alone is insufficient to identify a review case. The
job must also be held for reconciliation. An ordinary success can leave a 202
receipt. Never use a count of 202 rows as the reconciliation queue size.

The row links a hospital, provider, job, attempt and random case ID to a
digest of the original source, authorization and dispatch fields. The initial
payload carries a version. An attestation replaces it with a version, disposition
and digests of the idempotency and evidence references. Treat this data as
linkable operational evidence. Restrict access and include it in erasure and
backup reviews. Hashing these references does not make the row anonymous.

Dispatch creation assigns no automatic expiry. The service does not purge rows.
A populated expiry at or before the database clock blocks listing a case for
review, attestation and replay. The quarantine stays in force. Do not delete
or recreate a binding to clear a hold. Audit, retry, provider evidence and
storage lifetimes are separate.

Before rollout obtain an approved schedule covering successful, ambiguous
and resolved attempts, holds, erasure and restored copies. Define a safe
disposition for evidence that outlives its source. Verify that backup recovery
cannot reactivate a dispatch or replay a decision against a stale grant.
The operational owner must determine the permitted duration. No retention
duration or automated deletion is approved by this drill.

## Reproduce offline

Use only the repository's disposable database test configuration. The regular backend partitions include the S3 request serialization test. With the optional pinned Azure Blob SDK installed, run `python -m pytest -q tests/provider_azure_sdk_contract.py` separately. Both SDK checks use synthetic transports. Run `python -m pytest -q tests/test_provider_local_archive_roundtrip.py tests/test_provider_retention.py` on native Windows. Separately exercise rollback in `tests/integration/test_provider_ingestion_reliability.py` with disposable PostgreSQL. Cloud account policies and real provider outcomes need separate qualification.
