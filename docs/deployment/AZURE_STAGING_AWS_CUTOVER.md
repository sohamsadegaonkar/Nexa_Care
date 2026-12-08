# Nexa Azure staging cutover

The Azure application template is now Azure-only. It has no selectable hybrid
lane, cross-cloud credential process, S3 bucket, AWS wrapping/OCR/signing
settings, or shared Supabase service key. It binds Blob, Key Vault wrapping,
Document Intelligence, and a separately identified Key Vault catalog verifier.
The Auth project reference and a publishable key are required inputs for the
existing-account synthetic OTP path. The API validates their full syntax and
rejects the legacy Supabase settings. Put no real inputs in a checked-in
parameter file. The template does not grant catalog signing or new database
authority to the API. It keeps internal API ingress, TLS, trusted peers,
versioned secret references, ClamAV, and the distinct manual migration job.

The startup launcher denies missing/legacy profiles and remains closed pending
hosted qualification. There is no environment-flag bypass. Static compile and
unit tests do not attest a running app, approved hosted data, cloud permissions,
working OTP, provider round trips, or a deployed revision. Use only the
approved synthetic staging configuration. Do not point this lane at real
patient records. Azure Layout currently supports one valid PDF page or image,
up to 2 MiB. This is not parity with the legacy async multipage Textract
workflow. A patient external-record result must still match the configured
adapter and its evidence; identities are excluded from the reviewable fields
and nothing auto-commits. Hosted startup and provider qualification remain
separate work.

## Application startup composition candidate

The real FastAPI lifespan can exercise the normal Azure Blob, Key Vault, and
Document Intelligence factories only after the explicitly bound startup
candidate checks the exact synthetic staging configuration and dependencies.
It leaves the legacy startup path untouched. A fresh process is required to
prevent reuse of datastore clients bound under another configuration. The
request boundary denies traffic before qualification, after shutdown, or if
the bound settings change. An environment flag alone cannot qualify a run.

The offline ASGI test sends a synthetic document through Blob storage and
OCR using the normal factories with fake cloud I/O. It verifies the selected
Key Vault envelope adapter, but performs no real key operation in that run.
No production auth, worker traffic, managed identity, database, Redis, or
hosted document workflow is qualified by this test. The deployed command
still refuses to start; connecting this candidate to a deployment needs a
separately reviewed activation path and hosted evidence.

## Explicit launch candidate and staging URL checklist

The default Bicep command still validates and refuses to serve. The candidate
entrypoint for a separately approved, synthetic-only Container Apps revision
is `python /app/scripts/start_azure_staging_api.py --qualify-and-serve`.
Do not apply this override to production, an unreviewed image or a shared data
environment. The command binds only the real FastAPI app, on internal API
port 8000, with a single worker, mandatory lifespan, and validated proxy peers.
Qualification reruns on each fresh process, with one 240-second budget; an
environment flag or earlier result cannot start serving. This source patch
does not grant authorization for the command's hosted use.

Before calling the result a working URL:

1. Build and pin the web, API and scanner platform digests; enable the Azure
   SDK build option for the API; retain current scan evidence and resolve
   blocking findings for those exact artifacts.
2. On the named subscription and private synthetic resource group, confirm
   approved cost, non-production DB/schema and Auth enrollment, the planned
   private provider bindings, version-pinned secrets/keys, and a signed
   synthetic catalog with its independently pinned release and manifest.
3. Approve and deploy only that candidate. Match revision and image digests.
   Record real lifespan success and healthy HTTPS web-to-API routing.
4. From the HTTPS web URL, use authorized synthetic patient and clinician
   accounts to complete sign-in, request, approve, open and revoke; verify the
   expected post-revoke access behavior. Record what remains out of scope
   (including multipage OCR) rather than representing the demo as production.

## Remaining dependencies that are not dead code

| Existing AWS dependency | Evidence needed before retirement |
| --- | --- |
| S3 and stored `s3://` document references | Establish isolated Azure storage, approved identities, private transport and retention/version/deletion behavior. A byte-for-byte ciphertext copy is not enough: Blob uses provider-bound authenticated encryption. For authorized synthetic rows, prove tenant/patient binding, source digest and length, destination readback after authenticated re-encryption, idempotency and rollback before changing the DB pointer. |
| AWS KMS and `aws-kms` wrapping metadata | Shared Azure staging wrapping does not read AWS-wrapped DEKs and is not equivalent to patient-specific key destruction. Prove audited authorized source unwrap and destination rewrap, byte equality without exporting or logging plaintext keys, transactional metadata/reference changes, tombstone handling, version retention and rollback. Preserve prior keys until recovery, erasure and retention owners approve retirement. |
| Textract and async job reconciliation | Do not reinterpret in-flight provider job IDs as Azure jobs. Drain or record prior jobs and preserve immutable original evidence. Prove Azure field provenance and safe unsupported cases against an authorized synthetic corpus, and replace or retain the applicable multipage capability before retiring the legacy worker. |
| AWS catalog signing and pinned signatures | Verify old signed artifacts under their original public key as required. Create and qualify a new authorized, pinned synthetic catalog under the Azure signer and keep the application verifier read-only. Do not copy a signature to a different key identifier or promote solely from key metadata. |
| AWS production preflight, SDK, ECS/IAM and workflows | These remain referenced by the legacy release/rollback lane and are not dead. Replace their consumers, complete qualified Azure image and runtime checks, confirm no traffic or recovery dependency on AWS and get separate authorization for infrastructure decommissioning. Historic evidence is retained. |

No data or infrastructure were migrated or deleted in this change. No schema
changes, broader patient authority, legal conclusions, approval for live QA,
nor permission to deploy or spend are implied by these changes.
