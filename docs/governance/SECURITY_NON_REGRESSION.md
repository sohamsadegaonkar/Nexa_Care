# Nexa Care Security Non-Regression Standard

[Repository agent contract](../../AGENTS.md) · [India regulatory baseline](INDIA_REGULATORY_BASELINE.md) · [Engineering constitution](NEXA_CARE_ENGINEERING_CONSTITUTION.md)

Status: Enforced repository standard  
Owner: Nexa Care engineering leadership  
Security reviewer: Human owner required  
Privacy/legal reviewer: Human owner required  
Clinical reviewer: Human owner required  
Last reviewed: 2026-09-09
Next review: 2026-10-25 or sooner after a material security change  
Repository baseline: `be5a08c0fdb60b2aa511a5e634d526f79f0eb1d5` on `main`; Alembic head `20260917_treatment_session_operations`

## 1. Status and ownership

This standard records defects already found in Nexa Care, their corrected invariants, prohibited regression patterns, enforcement points, and evidence. The technical owner and named reviewers must be assigned before a controlled pilot.

Status vocabulary:

- **Enforced:** implementation and repository tests currently encode the invariant.
- **Partially enforced:** some enforcement or evidence exists; identified work remains.
- **Validation pending:** implementation exists but required real infrastructure or device evidence is absent.
- **Retired:** old behavior is intentionally rejected and must not return.
- **Prohibited:** the pattern must never be introduced.

Review every 90 days, after a security incident, before pilot/production, and whenever an invariant or enforcement point changes.

## 2. Security design principles

Nexa Care defaults to deny, grants least privilege for a declared purpose, derives trust server-side, and binds every sensitive action to explicit tenant or hospital context. Secrets and patient data do not belong in URLs. Cryptographic evidence is verified before authorization. Sensitive actions require immutable, partitioned audit evidence and fail closed when a critical control is unavailable.

The system minimises data and observability, uses durable idempotency, distinguishes secure deletion from mere logical blocking, never fabricates clinical data, preserves source provenance, and distinguishes mock coverage from PostgreSQL, Redis, KMS, object-storage, and physical-device evidence.

## 3. Security findings register

| ID | Area | Original defect and threat | Corrected invariant / prohibited regression | Authoritative implementation | Required tests | Status | Last verified |
|---|---|---|---|---|---|---|---|
| SEC-001 | Consent capability transport | Bearer capabilities could reach URLs/navigation, leaking via history, logs, referrers, or analytics. | Navigation carries only non-secret `workflow_id`; capabilities remain memory-only and travel through the canonical header. Query-token use returns `410 CONSENT_TOKEN_IN_URL_RETIRED`. Never persist capabilities or put them in route/query/fragment/state. | `app/core/consent_gate.py`; `nexa-client/packages/app/services/capabilityStore.ts`; `apiClient.ts` | `test_consent_gated_crypto.py`; `test_frontend_integration_guardrails.py`; `capabilityUrlContract.test.ts`; patient/scanner/routine/emergency/pipeline screens; missing, expiry, logout, isolation, static search | Enforced | 2026-07-27 |
| SEC-002 | Server-side scope | Client-controlled tenant, hospital, patient, purpose, scope, category, or partition enables cross-tenant access. | Authenticated server state is authoritative; client assertions are inputs to validate, never trust anchors. | `app/core/dependencies.py`; `consent_gate.py`; `document_processing_gate.py`; v2 routes | `test_dependencies.py`; `test_pipeline_consent_server_side.py`; unauthorized/cross-doctor security tests | Enforced | 2026-07-27 |
| SEC-003 | Signed consent | Divergent or incomplete signature verification permits tampering or wrong-device approval. | `SignedApprovalVerifier` is authoritative; verify an enrolled, non-revoked P-256 key and bind request, patient, hospital, decision, scope, purpose, duration, expiry, session, and nonce. No duplicate verifier. | `app/services/signed_approval_verifier.py`; `patient_device_keys.py` | `test_signed_approval.py`; `test_signed_approval_contract.py`; forged-signature and device tests | Enforced | 2026-07-27 |
| SEC-004 | Challenge replay | Reusable or non-atomic challenges permit repeat authorization. | Challenge consumption is atomic and single-use in Redis; expiry and revocation fail closed. | `app/services/consent_engine.py`; `app/core/redis.py` | consent concurrency/replay tests plus `tests/integration/test_runtime_redis.py` and `tests/integration/test_patient_provider_true_e2e.py` | Enforced in CI (Partition C) and locally on disposable Redis; physical-device evidence remains separate | 2026-09-06 |
| SEC-005 | Routine/break-glass | Mixing emergency and routine paths can silently broaden access. | Separate paths; approved reason code and justification; clinical category is not emergency reason; emergency summary is minimum scope, visibly flagged, expiring/revocable, and audited. | `break_glass_policy.py`; `emergency_routes.py`; `emergency_summary_service.py`; `clinical_categories.py` | `test_emergency_summary.py`; `test_break_glass_revoke.py`; `test_record_viewer_and_emergency.py` | Enforced | 2026-07-27 |
| SEC-006 | Audit context | Implicit/global context or client-selected partitions can cross tenant chains. | Public audit APIs require keyword-only `audit_context`; no implicit fallback or public raw `chain_partition`; trusted dependencies bind tenant/hospital; platform context is explicit. | `app/security/audit_context.py`; `app/observability/audit_ledger.py`; `app/core/dependencies.py` | `test_audit_context_architecture.py`; `test_dependencies.py`; `test_seed_demo_doctor.py` | Enforced | 2026-07-27 |
| SEC-007 | Audit integrity/scale | Global scans, weak heads, or unverified links break integrity and scalability. | O(1) partition-head locking; monotonic partition sequence; hash continuity; partition idempotency; unhealthy partitions deny append; verifier detects disconnected components/head mismatch; UUID FK head; bounded partition columns. | `audit_ledger.py`; audit models; `20260720_final_runtime_fix.py`; `20260721_policy_audit_types.py` | audit ledger/guardrail/verifier/migration tests; `scripts.verify_audit_partitions --dry-run` | Enforced; live partition verification pending per environment | 2026-07-27 |
| SEC-008 | Transactional outbox | Mutation and audit could diverge; crashed `processing` rows could wedge forever. | Policy mutation and outbox insert share a transaction; lifespan starts/awaits worker; `SKIP LOCKED` claims use leases; expired work is reclaimable; append is idempotent; dead/stalled work degrades readiness. | `policy_service.py`; `audit_outbox_processor.py`; `app/main.py`; `20260719_security_runtime.py` | `test_policy_service_atomic.py`; `test_audit_outbox_processor.py`; runtime PostgreSQL tests; `tests/integration/test_provider_trust_adversarial_postgres.py` | Enforced on disposable PostgreSQL in CI (Partitions B and C); deployment-environment verification remains pending | 2026-09-06 |
| SEC-009 | Mutation idempotency | A “last key” cache loses historical safety and allows duplicate retries. | Durable unique `(tenant, operation, key)` records and canonical request hashes; same payload returns original result, changed payload conflicts, concurrency cannot duplicate. | mutation idempotency schema/service paths in `20260720_final_runtime_fix.py` | integration concurrency and migration tests | Partially enforced | 2026-07-27 |
| SEC-010 | Policy CAS | Last-write-wins loses concurrent policy updates. | Require `expected_version`; exactly one writer wins; increment once; matching outbox event; timezone-aware timestamps. | `policy_service.py`; policy models; `20260721_policy_audit_types.py` | `test_policy_service_atomic.py`; PostgreSQL marker tests; `tests/integration/test_provider_trust_adversarial_postgres.py` | Enforced on disposable PostgreSQL in CI (Partition B); deployment-environment locking verification remains pending | 2026-09-06 |
| SEC-011 | Cryptographic erasure | Cache/fallback decryption could bypass deletion; assurance could overclaim destruction. | Erasure registry is authoritative; registry failure denies; any non-null DEK destroyed marker denies lifecycle use; cached plaintext is advisory only and may be reused only after resolving the durable DEK row and matching a non-secret durable-row fingerprint; assurance distinguishes blocked/scheduled/destroyed; recoverability reflects cryptographic reality; reconcile inconsistent state. | `app/security/erasure_registry.py`; `erasure_tombstone.py`; `crypto_kms.py`; patient erasure routes | erasure, tombstone, envelope-encryption, lifecycle rollback/cache and runtime integration tests | Locally enforced, including disposable PostgreSQL rollback/cache and erasure lifecycle proofs; live KMS destruction evidence pending | 2026-08-19 |
| SEC-012 | Key isolation | Shared wrapping-key fallback can weaken patient isolation. | Persist patient-bound key metadata and wrapping-key identifier; verify encryption context; no silent shared-key fallback; label mock/local KMS evidence honestly. | `crypto_engine.py`; `crypto_kms.py`; `dek_store.py` | `test_crypto_kms.py`; `test_vault_encryption.py`; `test_envelope_encryption.py` | Validation pending for real KMS | 2026-07-27 |
| SEC-013 | Logging/errors | Raw exceptions, tokens, signed URLs, names, reports, or clinical values can leak. | Log safe identifiers, trace IDs, and stable codes only; redact credentials/capabilities/payloads; client errors expose no internals. | safe logging in pipeline/API/client; `test_pipeline_orchestrator_safe_logging.py` | logging tests and static searches for tokens, signed URLs, `logger.exception`, `exc_info=True` | Partially enforced | 2026-07-27 |
| SEC-014 | Document authenticity | Unavailable/malformed extraction could fabricate clinical values, discard repeated or conflicting evidence, lose source provenance, or let an invalid accuracy run appear successful. | No fabricated fallback or production-like mock; malformed or incomplete output fails closed; identity conflict blocks commit; document confidence never substitutes for field confidence; missing page, bounding box, source text, provider/model, and verifier evidence remain explicitly unavailable. Textract Queries, Forms, and Tables use controlled direct-extraction registries. Preserve every distinct authentic result/row with its source type, block identity, exact text, geometry and genuine source-block confidence; collapse only identical evidence; never infer or auto-resolve clinical values, units, ranges, flags, diagnoses, medications, or conflicts. Deterministic normalization remains separate from immutable raw evidence. Accuracy qualification reports undefined metrics as null and invalid, aggregates only sanitized stable provider error codes, requires successful extraction, and applies explicit minimum/maximum gate direction; provider failure is not clinical quarantine. Candidate PHI is patient-DEK encrypted and bound to tenant, patient, provider, source document, and job before authorized display. | `extractor.py`; `textract_parser.py`; `extraction_normalization.py`; `run_textract_accuracy_benchmark.py`; `field_evidence.py`; `extraction_evidence_adapter.py`; `pipeline_orchestrator.py`; `pipeline_routes.py`; `document_processing_gate.py`; `20260727_document_processing_bindings.py`; `20260801_textract_candidates.py` | adversarial field-evidence tests; structured Textract query/form/table/normalization/error/log tests; benchmark integrity/failure/gate-direction tests; candidate cross-patient/provider isolation; document extractor/pipeline/server-side consent tests | Structured adapter and benchmark fail-closed integrity enforced locally; live synthetic accuracy rerun pending diagnosis | 2026-08-05 |
| SEC-015 | Human review/risk | Confidence-only automation can promote unsafe fields to clinical truth. | High-risk or uncertain fields require adjudication; explicit risk rules; no AI diagnosis, rule-out, invented history, or silent replacement of source. | `app/ai/auto_approval.py`; `scoring_engine.py`; review routes | AI scoring, auto-approval, tampered payload, medical validation tests | Enforced | 2026-07-27 |
| SEC-016 | Device lifecycle | Wrong-patient, excess, or revoked device keys could approve. | Key belongs to authenticated patient; device maximum enforced; revoked keys cannot approve; rotation/revocation audited; push registration is not cryptographic enrollment. | `biometric_registry.py`; device routes/models | device key, biometric registry, consent QA tests | Enforced | 2026-07-27 |
| SEC-017 | Auth/session binding | Client identity/hospital or ambiguous credentials can elevate access; MFA can be replayed. | Provider and hospital resolve server-side; one canonical credential source; privileged MFA binds action/session; lifetime and revocation enforced. | auth dependencies/routes; `provider_auth_service.py`; MFA routes | auth, provider schema/password, MFA replay/integration tests | Enforced | 2026-07-27 |
| SEC-018 | Migration safety | Multiple heads, unsafe stamping, type drift, automatic API-startup migration, and manual schema fixes create unreproducible production state. | One head; forward-only fixes; explicit schemas; ORM/migration agreement; fresh and previous-head gates; never stamp past failure or manually create required tables. API containers never run migrations during startup; approved deployments use a dedicated release task that verifies the exact single repository and database head. | `alembic/versions`; `Dockerfile`; `scripts/container_start.sh`; `scripts/run_pilot_migrations.py`; current head `20260919_medication_catalog` | migration graph, migration-specific tests, deployment-startup regression tests, `scripts/ci/prepare_ci_shared_db.py`; disposable PostgreSQL upgrade gates | Enforced locally and in CI (Partition B) on disposable PostgreSQL; deployment-environment migration qualification remains required. | 2026-09-06 |
| SEC-019 | Health/readiness | Conflated liveness/readiness can restart healthy processes or admit unsafe traffic. | Liveness and readiness differ; dependency loss does not falsify liveness; readiness includes DB, Redis, outbox worker, dead/stalled work, and audit health without sensitive details. | `app/main.py`; health routes/services | trusted-host, health, audit-outbox/runtime tests | Partially enforced | 2026-07-27 |
| SEC-020 | Physical device | Unit/API mocks were mistaken for end-to-end consent evidence. | FCM delivery, biometric approval, device P-256 signing, expiry, emergency, and revocation need real-device evidence before pilot. | Expo app, push service, physical preflight scripts | physical-device checklist/report and live evidence | Validation pending for each release candidate | 2026-07-27 |
| SEC-021 | Patient transparency | Self-access and multi-stage audit events produced blank/duplicate patient cards. | Projection permits only final successful provider access, excludes self access/actor patient, deduplicates operations, resolves immutable IDs with explicit fallbacks, paginates filtered events. | `patient_record_routes.py`; `AccessHistoryScreen.tsx` | `test_access_history.py`; patient screen tests; physical refresh evidence | Enforced | 2026-07-27 |
| SEC-022 | Consent revocation | UI called a nonexistent route and silently swallowed failure. | Patient-owned idempotent server revocation removes Redis capability, revokes grant/request, audits, and causes subsequent provider validation to deny. | `consent_routes.py`; `approved_access_capability.py`; API client/result screen | `test_patient_consent_revoke.py`; integration revoke tests; frontend tests | Enforced | 2026-07-27 |
| SEC-023 | Document source access | A processing job/source could be fetched without durable provider/consent binding. | Document-processing authorization derives patient/provider/hospital and live consent server-side; deny/allow and source-view events are audited. | `document_processing_gate.py`; `pipeline_routes.py`; `20260727_document_processing_bindings.py` | pipeline authorization, route, audit coverage, migration tests | Enforced locally | 2026-07-27 |
| SEC-024 | Clinical commit audit atomicity | Clinical persistence could succeed before required audit durability, so an API error could leave unaudited clinical data committed. | Clinical mutations, timeline and job state changes, and durable audit-outbox insertion share one transaction; any outbox failure rolls the entire commit back. Final ledger delivery remains asynchronous. | `pipeline_routes.py`; `record_ingestion.py`; `audit_outbox.py`; `audit_outbox_processor.py` | Scenario 17 in `tests/ai_extraction/adversarial/test_lifecycle.py`; pipeline, ingestion, and outbox tests | Enforced locally; real PostgreSQL rollback evidence environment-dependent | 2026-07-29 |
| SEC-025 | Extraction lane decision | Unvalidated, mismatched, incomplete, or lifecycle-blocked evidence could be routed by scattered confidence/status logic or a mutable policy snapshot. | Revalidate canonical evidence at the decision boundary; pin one immutable supported policy; quarantine integrity, identity, consent, erasure, and unresolved-supersession blockers before considering source-only limitations; runtime auto-commit stays force-disabled. Decisions contain stable codes and safe digests, never raw clinical/source values. | `extraction_decision.py`; `extraction_decision_engine.py` | `test_extraction_decision_engine.py`; adversarial catalog and auto-commit invariant tests | Enforced locally; lane persistence intentionally absent | 2026-07-29 |
| SEC-026 | Extraction routing durability | Incomplete source evidence or quarantine state could be lost, duplicated, mixed across attempts, or persisted without matching audit evidence. | Persist immutable safe decision projections separately from mutable routing state; reject runtime auto-commit; bind job/patient/tenant/organization/document/attempt, with extraction-decision `organization_id = tenant_id` enforced by PostgreSQL; serialize idempotency with database locks and constraints; commit decision, route, job state, and audit outbox together. Raw values, source text, filenames, provider errors, and document bytes never enter routing metadata. | `pipeline.py`; `extraction_routing.py`; `pipeline_orchestrator.py`; `20260729_extract_lane_route.py`; `20260815_clinical_commit_guard.py` | routing, orchestrator, migration, commit-guard, audit-outbox, consent, erasure tests | Enforced locally; real PostgreSQL concurrency and migration evidence environment-dependent | 2026-08-16 |
| SEC-027 | Human source adjudication boundary | A routing decision or reviewer action without source access could become clinical truth, cross tenancy, bypass revoked consent or erasure, fabricate confidence, or leak clinical values through audit metadata. | Only explicit clinician/clinical-reviewer roles may mutate SOURCE_ONLY/SOURCE_RETAINED adjudication; generic administration is visibility-only, including for multi-role evaluation. QUARANTINE and AUTO_COMMIT are excluded. The stored review session is authoritative; frontend sessions/keys are cryptographically generated and memory-only; identical case-creation retries reuse one in-memory operation. A lost pending session may be atomically rotated only by its original reviewer and tenant after role, consent, operation, and erasure revalidation; old sessions immediately fail and rotation is audited without either value. Erasure blocks and registry failure return distinct stable value-free denials and fail closed. Reason codes are closed and outcome-scoped; submissions are immutable, typed, hashed, and superseded by new rows. Scalar blood pressure is not a supported new payload because the destination model cannot safely represent its paired semantics. Source access, submission and commit reconstruct all resource bindings and recheck live consent and erasure. Provider-web source rendering uses revoked local object URLs and no external viewer. Clinical commit is locked, exact-source-fact idempotent, advisory-lock serialized, audit-outbox atomic, and uses `human_adjudicated` provenance with no fabricated confidence. Conflicting same-source content fails closed; reused facts do not create another timeline event. Zero-candidate jobs retain paired null decision/routing bindings. | `adjudication.py`; `pipeline_routes.py`; `AdjudicationReviewScreen.tsx`; `adjudicationWorkflowStore.ts`; `20260730_source_adjudicate.py`; `20260731_adjudication_harden.py`; `20260815_clinical_commit_guard.py` | contract, recovery, session rotation, role, authorization, source-access, object-URL lifecycle, exact-fact idempotency, cross-case concurrency, atomicity, audit-safety, migration, consent and erasure tests | Enforced locally; disposable PostgreSQL locking and migration gates environment-dependent | 2026-08-15 |
| SEC-028 | Textract semantic evidence integrity | Query, Form and Table provenance counted as independent predictions can inflate matches or review candidates; reusable expectations, invented pages, or last-value identity handling can hide failures. | Preserve authentic evidence, but group only provenance/location-linked records into semantic occurrences. Exact matching consumes each side once; equal values at separate locations remain distinct. Pages require direct Textract Page or authentic PAGE ancestry. Identity conflicts fail closed. Aggregate output remains value-free and runtime AUTO_COMMIT remains disabled. | `semantic_evidence.py`; `textract_parser.py`; `run_textract_accuracy_benchmark.py`; `pipeline_orchestrator.py` | semantic grouping, one-to-one matching, page lineage, identity conflict, safe aggregate and production staging tests | Enforced locally; live qualification rerun pending separate authorization | 2026-08-05 |
| SEC-029 | Validated page context and diagnostic privacy | A PAGE ancestor without numeric `Block.Page` can erase valid single-page provenance, while detailed failure diagnostics can leak synthetic or future clinical content. | Only the provider's validated `DocumentMetadata.Pages == 1` may enable page-zero fallback, and only for a target authentically linked to the graph's unique PAGE block. Direct numeric pages win; absent, multiple, ambiguous, unrelated or malformed lineage remains unknown. Benchmark case diagnostics are synthetic-only, ordinal-based and limited to canonical fields, source-type signatures and numeric reason counts; no values, text, filenames, coordinates, block IDs, hashes or provider identifiers are emitted or persisted. | `extractor.py`; `textract_parser.py`; `run_textract_accuracy_benchmark.py` | provider-context, direct/fallback/ambiguous/cyclic lineage, diagnostic classification and safe-output tests | Enforced locally; live qualification rerun pending separate authorization | 2026-08-05 |
| SEC-030 | Synthetic Textract replay boundary | Replaying or capturing provider responses without strict corpus scoping could persist provider metadata, identifiers, request details or ordinary patient content; Form delimiter repair could also rewrite authentic values. | Capture requires the repository synthetic-only manifest and corpus, occurs only after successful parsing, retains parser-required fields only, canonicalizes all block/relationship IDs, atomically requires the complete ordinal fixture set, and emits aggregate counts only. Replay validates the exact sanitized set, uses the production parser, makes zero AWS calls, and is unavailable to production configuration. Form composition preserves stripped key text, exact raw values and punctuation without fabrication. | `textract_sanitized_replay.py`; `run_textract_accuracy_benchmark.py`; `textract_parser.py` | sanitization, ID rewriting, malformed/partial/extra fixture, replay no-AWS, source composition and diagnostic privacy tests | Enforced locally; 15 synthetic replay fixtures committed; live and offline results equivalent; no further live Textract run authorized | 2026-08-05 |
| SEC-031 | Raw-fidelity and semantic benchmark separation | Semantic agreement or benchmark-only candidate filtering could be mistaken for OCR fidelity or silently alter clinical routing; fuzzy identity matching could accept the wrong patient. | Preserve exact one-to-one raw matching and gates as the fidelity contract. Semantic matching is a separate deterministic diagnostic that excludes identity fields and requires equal non-empty normalized values and units. Eligibility projections classify only malformed Query-only candidates, retain authentic evidence, never read expected values, and cannot alter production staging, routing or persistence. Identity matching remains exact and fail-closed. | `run_textract_accuracy_benchmark.py`; `candidate_eligibility.py`; `semantic_evidence.py` | semantic one-to-one, unit/empty-value, identity exclusion, eligibility source-support, expectation-independence and safe projection tests | Enforced locally; offline replay only; production staging unchanged | 2026-08-06 |
| SEC-032 | Non-destructive candidate eligibility persistence and presentation | Filtering malformed Query-only candidates could discard authentic evidence, expose suppressed values without clinician authorization, alter lane or consent decisions, or create an automated clinical path. | Persist every non-identity candidate and its encrypted supporting evidence with separate eligibility metadata; existing rows backfill eligible under policy `v1`. Clinician reads return only `routing_eligible` values and aggregate closed reason counts while preserving protected source review and tenant/patient/provider/consent/erasure bindings. Eligibility is separate from `SOURCE_ONLY` and `QUARANTINE`, does not read benchmark expectations, and never enables AUTO_COMMIT or clinical commit. Unexpected classification failure fails closed under its own closed reason without exception details; invalid provider format and internal classification failure are never conflated. | `candidate_eligibility.py`; `pipeline_orchestrator.py`; `pipeline_routes.py`; `20260806_candidate_eligibility.py`; `20260806_eligibility_reason.py` | persistence, constraint, filtering, authorization, encryption, lane preservation, fail-closed, truthful reason persistence, migration upgrade/downgrade and safe audit-count tests | Enforced locally; truthful eligibility-reason migration, constraint, row-preservation, encrypted-evidence-preservation, downgrade compatibility, re-upgrade, and PostgreSQL marker gates passed on 2026-08-06. Deployment-environment migration qualification remains required. | 2026-08-06 |
| SEC-033 | Patient identity authority and document corroboration | Treating OCR identity as account authority could select, create, or rebind patient ownership; fuzzy matching or source precedence could hide a material conflict; benchmark truth could leak into a production policy. | Authenticated and authorized workflow context is authoritative for patient ownership. OCR identity is corroborating document evidence only and never creates, selects, or changes ownership. Closed, value-free field statuses produce confirmed, discrepancy, insufficient, or conflicting states. Discrepant clinical candidates are retained only encrypted under the unchanged workflow binding; the identity issue forces `QUARANTINE`, ordinary `SOURCE_ONLY` adjudication rejects the route, ordinary job status suppresses candidate values without decrypting them, and clinical commit rejects the quarantined job. No fuzzy comparison or Query/Form source precedence is introduced. Consent, erasure, tenant, provider, and document bindings remain mandatory, and runtime AUTO_COMMIT remains disabled. | `app/ai/identity_decision.py`; `app/services/pipeline_orchestrator.py`; `app/services/extraction_evidence_adapter.py`; `app/api/v2/pipeline_routes.py`; `scripts/run_textract_accuracy_benchmark.py` | `test_identity_decision.py`; `test_identity_discrepancy_quarantine.py`; `test_pipeline_job_status_response.py`; benchmark integrity and sanitized replay tests | Runtime disposition and encrypted quarantine preservation enforced locally. Identity-specific quarantine review, manual discrepancy resolution or reclassification, verified ABHA/MRN integration, and production hospital qualification remain deferred. | 2026-08-10 |
| SEC-034 | Identity quarantine review boundary | A reviewer could treat visual judgment or OCR identity as ownership authority, broaden an existing document grant, expose identity/clinical/source data, self-review, cross tenants, or release quarantined evidence. | Phase-1 identity review is metadata-only and uses a dedicated literal `identity_reviewer` role and closed policy outside `DocumentProcessingOperation`. The reviewer must be independent from the uploader and original authorization provider and must present their own current patient/hospital document capability for every operation. Tenant, role, consent, erasure, session, graph, version and idempotency checks fail closed. Requests reject ownership, identity, clinical and free-text material. Review never decrypts candidates, reads source documents, changes patient or tenant ownership, changes `QUARANTINE` to `SOURCE_ONLY`, enables AUTO_COMMIT, or commits clinical data. Dispositions are closed, non-release, immutable and transactionally audited with value-free metadata. | `app/security/identity_review_policy.py`; `app/core/identity_review_gate.py`; `app/models/identity_review.py`; `app/services/identity_review.py`; `app/api/v2/identity_review_routes.py`; `20260810_identity_review.py`; `docs/governance/IDENTITY_EVIDENCE_DISCLOSURE_POLICY.md` | identity-review contract, authorization, service, route, migration, ownership-integrity, audit-atomicity, ordinary-adjudication and commit non-regression tests | Enforced locally for the metadata-only Phase-1 boundary. On disposable PostgreSQL 16.14 (`postgres:16-alpine`), the blank-database upgrade to `20260810_identity_review`, downgrade to `20260806_eligibility_reason`, and re-upgrade to `20260810_identity_review` passed; physical CHECK/unique/foreign-key constraints and `ON DELETE RESTRICT` were validated, including reviewer-role CHECK, one-case-per-job, one-terminal-disposition-per-case, route uniqueness, and nine foreign keys. Real concurrent claim and terminal disposition, real audit rollback, and `identity_authoritative_binding_integrity = 1.0` passed on 2026-08-11. Deployment/production DB qualification, AWS/live infrastructure qualification, verified ABHA/MRN, source disclosure, OCR identity display, quarantine release, patient correction, incident workflow, frontend, and legal/privacy approval remain pending. | 2026-08-11 |
| SEC-035 | Identity evidence disclosure oracle / chosen-input probing | Aggregate/value-free identity comparison output can reveal hidden comparison behavior when a submitter controls or varies which identity assertions appear across related uploads. This threatens patient identity confidentiality, patient-account boundaries, identity-review confidentiality, and cross-patient isolation. | No reviewer-visible identity comparison output may provide a practical field-specific or chosen-input comparison oracle. Under the current architecture, do not expose `evaluated_field_count`, `exact_count`, `missing_count`, `nonmatching_count`, `conflicting_count`, aggregate match state, or a binary pass/fail result. A redesigned primitive may be reconsidered only after chosen-input/difference resistance and governance approval are demonstrated. | `docs/governance/IDENTITY_EVIDENCE_DISCLOSURE_POLICY.md`; `app/ai/identity_decision.py`; `app/services/pipeline_orchestrator.py` (architecture context only) | governance marker and policy-regression tests; chosen-input and binary-probing threat analysis | Open / design blocked. Current enforcement is the policy prohibition plus absence of E1 runtime endpoint, persistence, and operation. `identity-review/1.0` remains E0-only; no safe future disclosure primitive is authorized. | 2026-08-11 |
| SEC-036 | Clinical conflict and source-provenance integrity | Provider-controlled fact identifiers, concurrent graph mutation, stale consent/erasure state, mutable provenance or mismatched member identifiers could fabricate conflict authority, create source cycles, cross patients/tenants, or leak raw database errors. | Only private Nexa parser context may create exact fact identity; insufficient context remains explicit ambiguity. PostgreSQL transaction locks serialize source graphs per tenant/patient, conflict graphs per tenant/patient/job/fact, exact clinical source-fact commits, and adjudication mutations per case. Source-edge mutation reloads both documents, proves provider/workflow binding, revalidates current capability and erasure, and rejects cycles/depth overflow. Composite member/candidate evidence integrity and append-only triggers protect provenance. Candidate, decision, and routing graphs now have database-enforced tenant/patient/job/document composite bindings. Prior evidence requires one exact durable candidate/decision/job graph. Successful A1/C1 changes audit value-free in the same transaction; AUTO_COMMIT remains disabled. | `clinical_evidence_integrity.py`; `pipeline_orchestrator.py`; `adjudication.py`; `pipeline.py`; `20260814_conflict_supersession.py`; `20260815_clinical_commit_guard.py` | A1R/C1 unit, production orchestrator/upload, concurrent PostgreSQL graph/conflict/adjudication, direct mismatch, immutability, migration, audit and full-loop tests | Enforced locally. Fresh C1 upgrade and previous-head downgrade/re-upgrade, concurrent adjudication, direct graph-mismatch, real PostgreSQL/Redis full-loop, and full backend qualification passed on disposable infrastructure on 2026-08-15. Deployment and production qualification remain required. | 2026-08-15 |
| SEC-037 | Asynchronous provider-job lifecycle integrity | A provider start crash, stale reconciliation callback, duplicate claim, cross-graph binding, provider-job correlation rebinding, or audit failure could overwrite a newer provider outcome, create an unbounded retry loop, lose operational provenance, or expose provider/clinical payloads. | A2 provider attempts are value-free and tenant/patient/document/job bound; provider-job correlation is bind-once (`NULL -> ID` allowed, same-ID replay allowed, conflicting rebind fails closed); one central closed transition map, PostgreSQL row locks, expected-version CAS, bounded reconciliation claims with `FOR UPDATE SKIP LOCKED`, callback execution outside database transactions, stale-claim rejection, manual-review escalation, and transactional audit-outbox events are required. `LOCAL_WAIT_EXPIRED` never increments job retry state, creates Scenario 15 quarantine, starts a new provider attempt, or writes clinical projections. Runtime async wiring and AUTO_COMMIT remain disabled until a separately authorized adapter integration. | `app/services/provider_job_lifecycle.py`; `app/services/provider_job_reconciliation_processor.py`; `20260818_async_provider_jobs.py`; `audit_outbox.py` | lifecycle, replay/collision, provider-job bind-once/rebind rejection, transition, PostgreSQL locking, stale-claim, bounded-budget, callback isolation, shutdown, audit rollback, no-clinical-output, migration and adversarial tests | Enforced locally; disposable PostgreSQL 16 qualification required for each release candidate | 2026-08-18 |
| SEC-038 | Scenario 6 asynchronous multi-page provider boundary | Partial or incomplete asynchronous provider visibility could be mistaken for a complete document, leak provider payloads, bypass page completeness, or route ciphertext/arbitrary storage locations to a provider. | The A3/A4 adapter and A5 boundary use typed controlled S3 locations, deterministic provider idempotency tokens, closed status/error mapping, bounded pagination, repeated-token rejection, complete page-set validation, consistent provider provenance, and transient-only partial accumulation. The A5 source stager decrypts only through the authorized archive abstraction, verifies the authoritative hash, independently counts PDF pages, uses deterministic non-PHI keys with conditional SSE-KMS uploads, and cleans up only terminal attempts. Runtime selection is feature-gated; no implicit demo fallback, candidate handoff before cleanup, AUTO_COMMIT, or production/AWS qualification claim is permitted. | `app/ai/async_textract.py`; `app/ai/extractor.py`; `app/services/textract_source_staging.py`; `app/services/textract_async_runtime.py`; `app/services/pipeline_orchestrator.py`; `app/main.py` | async adapter, source hash/PDF, staging SSE-KMS/idempotency/conflict/cleanup, lifecycle binding, feature-gated runtime, real-PostgreSQL A6 timeout/recovery regression, and real AWS A7 synthetic storage/Textract qualification | A6 = deterministic real-PostgreSQL mid-pagination timeout/recovery proof with zero partial candidate, decision, routing, or clinical output; A7 = real AWS synthetic 3-page storage/Textract qualification with SSE-KMS staging, first-use not-found handling, staging reuse, idempotent replay, complete pagination/provenance, bounded cleanup, and unchanged encrypted archive. Account-wide ListBuckets permission is not required by the workflow. | 2026-08-19 |
| SEC-039 | Local end-to-end document-processing qualification | A route-level gap could allow upload, extraction evidence, routing, adjudication, and clinical persistence to be validated only through isolated service tests, hiding authorization, idempotency, rollback, or audit-boundary regressions. | The canonical disposable qualification uses loopback-only PostgreSQL and Redis, temporary encrypted local document storage, and one deterministic provider injected only at the external-provider seam. Real HTTP upload/status/source retrieval, production orchestration, encrypted candidate persistence, SOURCE_ONLY routing, consent-bound human adjudication, typed clinical commit, timeline creation, audit/outbox durability, replay/collision behavior, revocation denial, and deferred-commit rollback are exercised. Extraction never creates clinical truth; AUTO_COMMIT remains disabled and unapproved. No AWS, cloud storage, real patient data, production database, shared Redis, or deployment/device/OCR-accuracy claim is implied; Scenario 6 A6/A7 remains separate evidence. | `tests/integration/test_document_processing_e2e_postgres_redis.py`; `app/api/v2/pipeline_routes.py` | canonical HTTP-to-clinical qualification, route/orchestrator/evidence/routing/decision/adjudication/consent/audit regressions, disposable PostgreSQL/Redis and local-encryption assertions | Locally qualified only with synthetic data and disposable infrastructure; production, cloud-provider, real-patient, device, and OCR-accuracy evidence remain unclaimed. | 2026-08-19 |
| SEC-040 | Patient registration identity foundation | An OTP-verification endpoint could silently become account creation, trust a submitted rather than provider-verified phone, create duplicate or partial patient graphs, resurrect revoked/deleted accounts, or expose provider failures and identity data. | Login keeps provider creation disabled and requires an existing active identity binding. Registration requires a short-lived opaque Redis capability bound server-side to the normalized phone, provider, and registration intent. PostgreSQL advisory locking plus provider-subject uniqueness serialize one durable `Patient`, `PatientAuthIdentity`, and `PatientRecord`; the canonical, value-free `PATIENT_REGISTRATION_SUCCESS` audit-outbox obligation is inserted in that same transaction. A final state is usable only by its same bounded attempt; an attempt-specific hashed idempotency key permits lost-response recovery without adopting an ordinary existing account. Revoked, deleted, malformed, or inconsistent graphs fail closed. Redis device-enrollment failure never deletes the committed graph; audit-outbox insertion failure rolls it back. | `auth_routes.py`; `patient_registration_attempt_service.py`; `patient_registration_service.py`; `patient_auth_service.py` | registration capability/state/replay/failure tests; login regression; audit registry; disposable Redis; disposable PostgreSQL fresh migration, graph/outbox rollback, replay, and concurrency tests | Locally qualified only with synthetic fixtures and disposable PostgreSQL/Redis. Live Supabase, production Redis/PostgreSQL, profile onboarding, PII vault, consent, and device UX remain unqualified. | 2026-08-19 |
| SEC-041 | Provider clinical trust | Account login, a legacy clinician role, a registration-number claim, MFA enrollment, or self-registration could be mistaken for current clinical authority; contact verification could be inferred from a sent challenge, stale contact, Redis state, or an audit that failed after authority changed; external extraction could start or returned data could be consumed after trust or consent loss; a long clinical commit could outlive route admission; a direct card read could bypass controlled emergency access; or a trust-lifecycle transition could commit after revocation, audit, or idempotency failure. | Clinical authority is the conjunction of independent active account/credential, the server-owned `EMAIL_AND_PHONE` contact policy, current professional verification, verified facility, current active affiliation, fixed server-owned capability and required session/MFA assurance. Legacy state never grants trust. Provider bootstrap accepts no authority-bearing input, creates only an active authentication account, inactive MFA, unverified contacts, `NOT_SUBMITTED` professional verification, and one roleless `PENDING_ACTIVATION` affiliation to a supplied existing facility so the existing login flow can issue a session; it creates no facility verification, active affiliation, or clinical capability. Its idempotency reservation, graph, and value-free audit-outbox event commit together. Provider contact assurance has a PostgreSQL-owned challenge lifecycle with exact-contact/verifier HMAC binding, expiry, bounded attempts, one-time consumption, replacement invalidation, durable idempotency, and value-free transactional outbox facts; contact mutation atomically clears matching verification and invalidates pending challenges. Redis is only a fail-closed throttle. MFA setup verification retains encrypted TOTP and replay control, but MFA enablement and its success outbox event commit together. Trust lifecycles lock the target, then exact actor identity, credential, and grants in deterministic order; evaluate those locked rows; derive audit scope server-side; and commit transition, version, audit, and provider-trust idempotency completion together. Interactive patient discovery, consent initiation/claim, record/FHIR reads, document operations, and break-glass use typed capabilities. Interactive clinical gates canonically reauthenticate the bound provider session at admission, at the first clinical mutation boundary after non-mutating preflight, and immediately before the durable clinical commit. Delegated document work stores only non-secret initiation provenance and rechecks current trust plus live document consent immediately before every source retrieval, immediately before synchronous submission or asynchronous initial/reconciliation submission, after external return before consumption, and before result persistence. A denial atomically quarantines the workflow with a value-free outbox event; a failed outbox transaction stops continuation. A durable quarantine is monotonic: later derived lifecycle denials cannot replace its original error, completion time, or canonical denial event. Direct emergency card reads are retired; controlled break-glass and emergency summary remain distinct. Trust-store failure, contradictory/naive trust data, expired/revoked consent, and unresolved contact policy fail closed. Consent remains a distinct, later patient authorization and cannot override invalid clinical trust. | `dependencies.py`; `clinical_policy.py`; `provider_capabilities.py`; `clinical_eligibility.py`; `provider_registration_service.py`; `provider_contact_assurance_service.py`; `provider_trust_lifecycle_application.py`; `auth_routes.py`; `document_processing_gate.py`; `record_ingestion.py`; `adjudication.py`; `textract_async_runtime.py`; `pipeline_orchestrator.py`; `20260902_contact_assurance.py`; `20260903_trust_authorization.py` | clinical eligibility, provider-bootstrap validation/idempotency/audit rollback, provider-contact binding/expiry/replacement/idempotency/audit rollback, MFA authority/audit atomicity, trust-lifecycle locks/CAS/revocation/replay/audit and idempotency rollback, route wiring, PostgreSQL uniqueness/concurrency, mutation-boundary and pre-commit denial, delegated submission/retrieval/reconciliation, monotonic denial-outbox, migration, audit registry, provider auth/MFA and consent regression tests | Enforced locally subject to focused/full suites and disposable PostgreSQL/Redis qualification. This is an engineering policy, not a statutory-contact or legal-compliance claim. Deployment-environment qualification remains required. | 2026-09-03 |
| SEC-042 | Organizational trust permission administration | Public/ordinary administration of organizational trust permissions could mint or revoke root authority, allow self-escalation, bypass scope bindings, fail to clear expired unrevoked index slots, allow concurrent duplicate slot creation, deadlock reciprocal managers, operate under stale MFA/authorization, or conflate trust permissions with clinical capabilities. | Pure domain policy strictly fails closed: ordinary administration handles ONLY subordinate permissions (`PROFESSIONAL_REVIEW`, `FACILITY_REVIEW`, `AFFILIATION_MANAGE`). Requesting `TRUST_PERMISSION_MANAGE` denies as `ROOT_PERMISSION_OFFLINE_ONLY`. Self-grant is strictly prohibited (`SELF_GRANT_PROHIBITED`). Self-revocation of subordinate permissions is allowed. Scope is server-derived (`scope_for_permission`); facility bindings are strictly validated against permission types and `HospitalRegistry` existence. Active/future-effective slot conflicts deny as `ACTIVE_GRANT_EXISTS`. Expired unrevoked slots generate an atomic supersession plan (`superseded_grant_id` with internal server-selected `EXPIRED_SUPERSEDED` revocation). Grants are append-only; existing rows are never mutated in place except for `revoked_at`. Authoritative grant state validation verifies target provider ID, permission, scope, facility ID, and timezone-aware timestamps before supersession or revocation (`GRANT_STATE_INVALID`). Target provider must have active account and active credential. Application service (`ProviderTrustPermissionApplicationService`) executes within a single atomic PostgreSQL transaction (`async with self.db.begin():`) with no route-owned commits. Deterministic sorted lock order over unique involved provider UUIDs (`ProviderIdentity` -> `ProviderCredential` -> `ProviderTrustPermissionGrant` with `populate_existing=True`) eliminates deadlocks for reciprocal managers. Step-Up MFA freshness defense-in-depth enforces `mfa_verified_at` <= 15 minutes (`MFA_STEP_UP_REQUIRED`). Mutation idempotency (`platform-provider-trust`) and value-free audit-outbox events commit atomically. Concurrently, target provider lock serializes duplicate grant attempts (exactly one succeeds; second denies with `ACTIVE_GRANT_EXISTS`). Zero clinical roles/capabilities are read or assigned. Audit uses `AuditDomain.PLATFORM` with exact event literals `PROVIDER_TRUST_PERMISSION_GRANTED` and `PROVIDER_TRUST_PERMISSION_REVOKED`. | `app/services/provider_trust_permission_policy.py`; `app/services/provider_trust_permission_application.py`; `app/observability/provider_trust_events.py`; `app/security/trust_management_permissions.py` | `tests/test_provider_trust_permission_policy.py`; `tests/test_provider_trust_permission_application.py`; `tests/integration/test_provider_trust_permission_application_postgres.py` | Enforced locally; PostgreSQL qualification verified on disposable database (12/12 integration proofs passed) | 2026-09-04 |
| SEC-047 | Verification evidence and facility trust schema foundations | External registry responses, raw HTML/payloads, tokens, or automated verification runs could be forged, mutated, or conflated with clinical authority; facility verification lacked lifecycle parity with professional trust; evidence rows could be deleted or updated to conceal verification histories or adverse signals. | Pure append-only verification evidence persistence (`ProviderTrustVerificationEvidence`) enforced by PostgreSQL trigger (`ERRCODE = '55000'`); resource target XOR check constraint (`professional_verification_id` XOR `facility_verification_id`); strict closed enums for origin, lookup purpose, outcome, and identity binding result; server observations require non-empty adapter version and safe 64-character SHA-256 evidence digest; raw HTTP responses and external tokens strictly prohibited from storage; facility verification aligned with professional trust schema (authority code, normalized registration number, validity dates, grace expiry, recheck fields, authoritative adverse signal, previous valid boolean) while facility grace remains disabled; manual reviewer attestation, server registry observation, system automation, and clinical authority strictly decoupled; foreign keys enforced with `ON DELETE RESTRICT`. | `app/models/provider.py`; `alembic/versions/20260904_verification_evidence.py` | `tests/test_provider_verification_evidence_models.py`; `tests/integration/test_provider_verification_evidence_postgres.py` | Enforced locally on disposable PostgreSQL 16; external registry adapters, live delivery, and regulatory certification deferred | 2026-09-04 |
| SEC-048 | Registry adapter contract and normalized observation boundary | External registry lookup requests, raw responses, or test adapters could leak provider credentials, manufacture trusted provider identity, retain raw HTML/tokens, conflate observation data with clinical authority, or bypass provenance checks. | Pure, fail-closed registry adapter boundary (`RegistryAdapter`); server-owned source descriptor (`RegistrySourceDescriptor`) with required non-empty `source_id` and `adapter_version`; closed resource type vocabulary (`PROFESSIONAL`, `FACILITY`); immutable request contracts (`ProfessionalLookupRequest`, `FacilityLookupRequest`) rejecting authority/session/credential/PII fields; immutable observation result (`RegistryObservation`) matching 5B evidence schema; closed outcome and identity binding vocabularies; strict separation of transient availability (`SOURCE_UNAVAILABLE`) from client auth (`SOURCE_AUTHENTICATION_FAILURE`) and integrity (`SOURCE_INTEGRITY_FAILURE`) failures; strict response-integrity digest calculation (lowercase SHA-256); raw response payload and credential retention strictly prohibited; orchestrator provenance validation (`validate_observation_provenance`) enforcing source ID, adapter version, and resource type matching; synthetic test adapter only (`SyntheticRegistryAdapter`); zero database writes, zero lifecycle mutations, zero system authority, and zero clinical capability changes. | `app/services/provider_verification_registry.py` | `tests/test_provider_verification_registry.py` | Enforced locally via pure unit and architectural AST guards; no live registry, network, or statutory compliance claimed | 2026-09-04 |
| SEC-049 | Registry observation decision policy and automation eligibility freeze | Evaluating external registry observations or source failures could automatically mutate provider verification states, grant unauthorized clinical authority, fabricate reviewer credentials or system actor identities, bypass human gates on initial verification, grant unauthorized grace periods, or extend grace indefinitely upon repeated outages. | Pure decision-policy layer (`app/services/provider_verification_decision_policy.py`) implementing permanent authority separation: `REGISTRY OBSERVATION != DECISION POLICY != AUTOMATION ELIGIBILITY != SYSTEM EXECUTION AUTHORITY != LIFECYCLE MUTATION != CLINICAL AUTHORITY`; initial verification permanently human-gated (`INITIAL_VERIFICATION_HUMAN_GATE_REQUIRED`); frozen static automation command allowlists (`COMPLETE_RECHECK`, `MARK_RECHECK_DUE` for professional; `COMPLETE_RECHECK`, `MARK_RECHECK_REQUIRED` for facility); positive recheck strictly requires established server source continuity, registration identity match, `MATCHED` identity binding, no active authoritative adverse signals, and registration validity; maximum 24h grace period granted strictly on first `SOURCE_UNAVAILABLE` for currently `VERIFIED` professional with established server source and valid unexpired registration, bounded by registration expiry; repeated outages preserve existing grace without extension; non-outage failures and adverse findings never receive grace; active-grace cancellation semantic gap explicitly preserved as `LIFECYCLE_SEMANTIC_GAP` (`RECHECK_GRACE_CANCELLATION_NOT_EXPRESSIBLE`); facility grace permanently disabled; terminal and suspended states non-resurrectable; zero database transactions, zero DB sessions, zero HTTP clients, zero system credentials, zero MFA fabrication, zero reviewer ID fabrication, and zero clinical eligibility modifications; enforced by pure unit tests and AST architectural isolation. | `app/services/provider_verification_decision_policy.py` | `tests/test_provider_verification_decision_policy.py` | Enforced locally via pure unit and architectural AST guards; zero DB/network/runtime mutations | 2026-09-05 |
| SEC-050 | Verification application hardening — system actor confinement and review queue integrity | A mutable global kill switch, an unconstrained system actor string, an unbounded set of lifecycle commands available to the system actor, unvalidated source policies, or a review work schema without explicit human-review intent could allow automation to act outside its authorized lifecycle boundary, commit arbitrary lifecycle mutations without human review, silently suppress adverse signals, or corrupt provenance anchors. | (1) Namespaced system actor frozen as module constant `SYSTEM_AUTOMATION_ACTOR_ID = "system:registry_verification_automation"`. (2) Injected kill switch (`automation_enabled`) in service init without mutable global state; disabled by default. (3) Composite PostgreSQL FK `server_provenance_evidence_id` binds verification rows to authoritative evidence; continuity is derived strictly by querying linked evidence (origin `SERVER_REGISTRY_OBSERVATION`, outcome `CONFIRMED_ACTIVE`, identity binding `MATCHED`, non-empty source/adapter, or else `TRANSACTION_INTEGRITY_FAILURE`); SET on `COMPLETE_RECHECK`, strictly PRESERVED on adverse/fail-closed transitions (`MARK_RECHECK_DUE`, `CANCEL_RECHECK_GRACE`, `MARK_RECHECK_REQUIRED`). (4) Review work queue table records status, disposition, reason_code, resolution tracking, with target binding strictly through `evidence_id` FK. (5) Static command allowlists: Professional `{MARK_RECHECK_DUE, COMPLETE_RECHECK, CANCEL_RECHECK_GRACE}`, Facility `{COMPLETE_RECHECK, MARK_RECHECK_REQUIRED}`. (6) Universal machine authority gating with disposition-aware binding method qualification: positive `COMPLETE_RECHECK` requires non-empty approved `binding_method`; adverse fail-closed transitions execute with null/missing binding method; base source policy governs all machine commands. (7) Reviewer provenance scope: human `reviewer_id` required only for positive `COMPLETE_RECHECK` (fails closed to `HUMAN_REVIEW_REQUIRED` / `MANUAL_REVIEW_PURPOSE_HUMAN_REQUIRED` if missing); adverse and fail-closed transitions execute even when `reviewer_id` is None; system actor never written to `reviewer_id`. (8) `CANCEL_RECHECK_GRACE` is system-automated only; excluded from `professional_command_permission`. (9) Transactional atomicity with canonical envelope hash binding request/observation parameters, idempotency conflict on parameter changes, and invocation lineage (`invocation_id`) in audit events; cross-process/cross-restart retry durability deferred to Phase 5F. (10) Zero new HTTP routes (frozen at 26); single migration head `20260905_verification_application`. | `app/services/provider_verification_application.py`; `app/services/provider_trust_authorization.py`; `alembic/versions/20260905_verification_application.py` | `tests/integration/test_provider_verification_application_postgres.py`; `tests/integration/test_provider_verification_evidence_postgres.py`; `tests/test_provider_trust_authorization.py`; `tests/test_provider_verification_decision_policy.py`; `tests/test_provider_trust_lifecycle_policy.py`; `tests/test_migration_graph.py` | Enforced locally on disposable PostgreSQL 16. Zero new HTTP routes. Kill switch injection verified. Composite FK migration qualified. External registry adapters, live delivery, and regulatory certification deferred. | 2026-09-05 |
| SEC-051 | Durable provider verification scheduling and registry worker boundary | Uncoordinated or unconstrained registry scheduling could flood external sources, retry indefinitely, leak SSRF requests to internal/cloud metadata networks, conflate network transport retry with observation evidence, mutate lifecycle states without durable work records, allow multiple workers to concurrently process duplicate tasks, lose crash recovery state, or bypass human review on open review queues. | (1) Permanent authority invariant: REGISTRY SCHEDULER != DURABLE VERIFICATION WORK != NETWORK ATTEMPT != REGISTRY ADAPTER != LOOKUP INVOCATION != REGISTRY OBSERVATION != DECISION POLICY != SYSTEM EXECUTION AUTHORITY != LIFECYCLE MUTATION != CLINICAL AUTHORITY. (2) Durable work queue table (`provider_verification_work`) with XOR target constraint, status enum, attempt bounds, and partial unique indexes on active work (`PENDING`, `CLAIMED`). ProviderVerificationWork has no free-form error-message field and does not require a new row-version column. (3) Invocation lineage is frozen for a work row: `provider_verification_work.id == RegistryLookupInvocation.invocation_id` and stable invocation timestamp `provider_verification_work.created_at == RegistryLookupInvocation.invoked_at` across claims, retries, lease reclaims, exhaustion, and Phase 5E application, guaranteeing `observed_at >= invoked_at`. (4) Worker leasing uses `SELECT ... FOR UPDATE SKIP LOCKED` with reclaimable `lease_expires_at`; claim does not increment `attempt_count`, which is incremented only immediately before outbound network attempt; lease ownership is established using row lock + owner + expiry (`lease_owner == self.worker_id and lease_expires_at > func.now()`) strictly revalidated before Phase 5E application; a lost or expired lease immediately aborts and discards observations with ZERO evidence and ZERO lifecycle mutation. (5) Strict failure taxonomy and separation of retry vs observation emission: ONLY explicit `RegistryTransientUnavailableError` is retryable; template methods (`lookup_professional`, `lookup_facility`) pass only `RegistryTransientUnavailableError` through and sanitize all other adapter exceptions to `RegistryAdapterContractError`; unexpected hook exceptions have no cause/context (`__cause__ is None`, `__context__ is None`); worker durable failure state stores closed error code only (`last_error_code`); raw exception messages are never persisted; all non-retryable adapter exceptions and generic errors terminate to `FAILED_TERMINAL` with ZERO evidence and ZERO Phase-5E application; generic exceptions never become `SOURCE_UNAVAILABLE`. Retries emit ZERO evidence until max attempts exhausted; attempt N emits exactly ONE normalized `SOURCE_UNAVAILABLE` observation to Phase 5E. (6) Network client safety: HTTPS-only, no URL credentials, host allowlist, strict SSRF blocking (loopback, private RFC 1918, link-local, multicast, cloud metadata), streaming response cap remains bounded via `client.stream` and `aiter_bytes()` aborting with `RESPONSE_TOO_LARGE` if bytes exceed 1 MiB (`max_response_bytes`), redirect rejection, JSON content-type enforcement, rejection of unexpected non-identity content encoding (`UNEXPECTED_CONTENT_ENCODING`), 404/429 remain source-qualified (404 is opt-in only, `DEFAULT_NOT_FOUND_STATUS_CODES = frozenset()`; 429 is opt-in only, excluded from `DEFAULT_RETRYABLE_STATUS_CODES = frozenset({408, 500, 502, 503, 504})`), `follow_redirects=False`, `trust_env=False`, and no raw body or Authorization logging. (7) Scheduled-due lifecycle transition, work insertion, and scheduler audit/outbox events commit or roll back atomically. Phase 5E observation application and work terminalization likewise share one outer transaction; failure before commit rolls back evidence, lifecycle, audit/outbox, idempotency, and work-terminal mutations together. (8) Open review queue integrity: any `OPEN` review work blocks automatic scheduling. (9) Source cadence: `SourceAutomationPolicy` `recheck_interval_seconds` enforced as positive int; Phase 5E computes `next_review_at` on positive complete recheck. (10) Zero new HTTP routes (frozen at 26); single Alembic head `20260906_verification_scheduler`; real PostgreSQL worker->5E qualification remains mandatory. | `app/models/provider.py`; `app/services/provider_verification_network.py`; `app/services/provider_verification_scheduler.py`; `app/services/provider_verification_worker.py`; `alembic/versions/20260906_verification_scheduler.py` | `tests/test_provider_verification_network.py`; `tests/test_provider_verification_scheduler.py`; `tests/test_provider_verification_worker.py`; `tests/integration/test_provider_verification_scheduler_postgres.py`; `tests/integration/test_provider_verification_worker_postgres.py` | Enforced locally on disposable PostgreSQL 16; zero new HTTP routes; live external network integrations deferred | 2026-09-06 |
| SEC-052 | Provider trust infrastructure and clinical authority qualification | Provider-trust correctness could appear verified while PostgreSQL/Redis integration suites silently skipped, database locking/atomicity behavior remained mock-only, or previously issued authentication/consent artifacts preserved stale clinical authority. | (1) Infrastructure qualification tests are partitioned explicitly (`A = not postgres and not redis`, `B = postgres and not redis`, `C = redis`; pairwise disjoint, `A ∪ B ∪ C = all collected tests`) and may not silently skip (enforced via `scripts/ci/assert_pytest_junit.py` requiring `tests > 0`, `failures = 0`, `errors = 0`, `skipped = 0`). (2) Real PostgreSQL validates provider-trust lifecycle, verification application, scheduler/worker leasing, idempotency, audit atomicity, and adversarial races (`tests/integration/test_provider_trust_adversarial_postgres.py`: same-version lifecycle races serialize/fail stale, terminal states do not resurrect, open review blocks auto-scheduling, concurrent schedulers do not duplicate work, policy disable prevents outbound automation authority, DB failure rolls back enclosing mutation and audit atomically). (3) Real Redis + PostgreSQL validates provider session, MFA, consent, and clinical-authority interaction. (4) Already-issued provider authentication and already-valid patient consent do not freeze clinical authority: current professional verification, facility verification, affiliation trust, server-owned clinical capability, contact assurance, and credential/account state are strictly re-evaluated at the protected clinical boundary (`tests/integration/test_patient_provider_true_e2e.py`). (5) Patient consent cannot manufacture missing provider authority. (6) Disposable qualification infrastructure is loopback-only; destructive DB operations are restricted strictly to `nexa_qual_*` databases (`tests/helpers/qualification_infra.py`). (7) CI Postgres (`postgres:16-alpine`) and Redis (`redis:7-alpine`) are qualification baselines, not assertions of production deployment parity. (8) Phase 5G uses synthetic registry behavior only; no live ABDM HPR/HFR machine contract is asserted, no production HPR/HFR policy is registered, no `RegistrySourceRuntimeConfig` exists for live sources, automation remains default-deny, and official NHA HPR/HFR server-to-server contract qualification remains externally blocked pending authoritative NHA contract input. | `.github/workflows/ci.yml`; `scripts/ci/assert_pytest_junit.py`; `scripts/ci/prepare_ci_shared_db.py`; `tests/helpers/qualification_infra.py`; `app/services/clinical_eligibility.py`; `app/core/dependencies.py`; `app/services/provider_auth_service.py` | `tests/integration/test_provider_trust_adversarial_postgres.py`; `tests/integration/test_patient_provider_true_e2e.py`; `tests/test_clinical_eligibility.py`; `tests/test_provider_trust_routes.py`; CI Run #231 (Partition A: 3566, Partition B: 251, Partition C: 94; zero skips) and Frontend CI Run #180 | Enforced in repository CI qualification baselines; official external HPR/HFR source qualification remains externally blocked pending authoritative NHA contract input | 2026-09-06 |

### SEC-053: Registration recovery terminal audit and session replay

Slice 9A terminal audit keys must fit the existing `VARCHAR(128)` outbox
contract. The namespaced full SHA-256 operation digest binds case UUID,
reviewer, expected version, original idempotency key, outcome and sorted reasons;
the 102-character representation drops only the redundant explicit UUID, never
digest bits. Disposition, bounded repair and audit share one transaction.

Exact terminal replay must verify assigned reviewer and claimed session before
returning a disposition. A second session of the same reviewer is not an exact
authorized replay. Unknown mutation fields are rejected, including client-supplied
patient, reviewer and session authority. No review operation grants patient login,
trusted-device, provider-access or consent authority. Erasure, revocation and graph
ambiguity remain nonrepairable; changed fingerprints deny terminal resolution.

Enforcement: `patient_registration_recovery_review_service.py` and
`registration_recovery_review_routes.py`. Evidence:
`test_patient_registration_recovery_review_postgres.py` covers bounded audit
insertion, claim and terminal races, session recovery/isolation, operation conflict,
graph drift, escalation and real PostgreSQL audit rejection/rollback;
`test_patient_registration_recovery_review_routes_contract.py` rejects extra
authority fields. Exact-head CI remains the merge gate. No regulatory rule or
disclosure policy is expanded; deployment and physical-device evidence remain
separate. Reviewed 2026-09-11.

### Provider clinical-trust boundary (Slices 1, 2, 3A through 3F)

```text
Account authentication
!= Professional verification
!= Facility verification
!= Affiliation lifecycle
!= Clinical capability
!= Patient authorization
```

An account, valid credential, MFA enrollment, legacy `"clinician"` role,
registration-number claim, affiliation row, frontend role assertion, or patient
consent capability does not independently establish clinical authority.

Slice 3A provider bootstrap is an authentication-only transaction. It accepts
strict, bounded identity/contact/credential input and optionally an unverified
professional registration pair, but rejects authority-bearing fields. It
normalizes identities server-side, HMAC-protects the password component of its
durable idempotency fingerprint, and creates exactly one `ProviderIdentity`,
`ProviderCredential` with MFA disabled, and `ProfessionalVerification` in
`NOT_SUBMITTED`. It does not verify contact details or create a facility record.
Because the existing authentication service requires a resolved affiliation to
issue a provider session, bootstrap binds one supplied, already-registered
facility as a roleless `PENDING_ACTIVATION` affiliation; it is not an active
clinical affiliation and grants no clinical capability. The graph, completed
idempotency result, and value-free `PROVIDER_ACCOUNT_BOOTSTRAPPED` outbox event
are one transaction; audit failure rolls all of them back. This is an
engineering control, not a legal or professional-verification claim.

Slice 3B makes provider contact verification authoritative without treating a
sent message or Redis state as proof. A strict authenticated self-service
transaction clears the matching verification timestamp and invalidates pending
challenges whenever the email or phone changes. A new challenge is owned by
provider/channel/purpose, binds the exact normalized contact and high-entropy
verifier with independent domain-separated HMACs, expires, has bounded
attempts, is consumed once, and replaces prior unconsumed challenges. The
challenge row, idempotency result, contact timestamp, and value-free audit
outbox fact commit together. No plaintext contact, verifier, or code is stored
in a challenge, audit event, idempotency payload, or normal response. Redis is
only a fail-closed throttle/delivery-coordination aid. TOTP remains encrypted
and replay-protected; successful MFA enablement and its durable success audit
outbox event are now one transaction, so an audit failure rolls back MFA.

Slice 3C freezes the three independent trust lifecycles as a pure, closed
server-owned policy. It accepts only typed trusted facts, a current lifecycle
state, command, current time, and positive version, then returns an immutable
state/event/field plan. It does not authorize a caller, write a row, emit an
event, grant roles or capabilities, use Redis, or create an HTTP endpoint.
Professional recheck grace may be planned only with the same previously-valid,
attempted, source-unavailable, no-adverse-signal evidence required by
eligibility. Rejected, revoked, expired, stale, and closed/left terminal
states have no policy edge. Professional verification, facility verification,
and affiliation now retain a positive version generation for a later
transactional CAS/outbox application; the generation alone does not claim
concurrency protection. Phase 3C changes no patient, consent, clinical-record,
or emergency-access data.

Slice 3D adds a separate PostgreSQL-authoritative organizational
trust-management grant domain. Its fixed `GLOBAL`/`FACILITY` permission scope
is not derived from clinical capabilities, affiliation roles, provider role,
clinical eligibility, patient consent, JWT claims, or Redis. Strong provider
session, both verified contacts, MFA enrollment, current MFA session evidence,
and an explicit current grant are required. Self professional review and own
affiliation management are denied. Existing users receive no migration
backfill, including legacy admins. The authorization service performs no
lifecycle mutation, CAS/idempotency, audit-outbox application, grant-management
API, clinical role/capability assignment, or route registration.

Slice 3E applies the closed lifecycle plans in one PostgreSQL transaction: it
locks the lifecycle target, exact actor identity, credential, and applicable
grants in that order; authorizes those locked rows; and commits the state,
version, server-derived audit context, audit outbox event, and provider-trust
idempotency completion together. Any authorization, planning, audit, or
idempotency-completion failure rolls back the reservation and transition.

Slice 3F is a narrow HTTP adapter only. It accepts an existing opaque provider
Bearer session or `nexa_provider_session` cookie, rejects Basic authentication,
enforces expiry, User-Agent hard binding, IP-rotation warning behavior, and MFA
session assurance, but intentionally does not construct `ProviderContext` or
resolve an active affiliation. Clinical roles and capabilities are neither read
nor assigned. Every mutation is an explicit command-specific POST with a
required idempotency key and an `extra="forbid"` request schema; actor,
reviewer, command, state, grant, audit scope, roles, capability, and authority
scope are server-derived. Business-ID lookups exit a read-only transaction
before Slice 3E opens its own transaction. The reviewer HTTP
`MARK_RECHECK_DUE` body accepts only the expected version and, inside the
locked transaction, derives authoritative state/time/validity facts while
forcing no source-failure reason and no grace. Stable lifecycle failures expose
only a canonical error code. These routes do not create grants, change roles,
assign clinical capability, modify patient/consent/emergency workflows, or
provide a Phase 3G scheduler/worker.

Slice 2 wires `ClinicalEligibilityService` through a central interactive
dependency for NFC/discovery, consent request/status/claim, record/FHIR reads,
document processing, and controlled break-glass. Interactive evaluation accepts
only a bound provider session from a Bearer token or HttpOnly cookie; Basic
authentication is not clinical-session assurance. The approved server-owned
contact policy is `EMAIL_AND_PHONE` (`clinical-contact-email-and-phone/v1`),
requiring both independently verified contact fields. This is a product and
security policy, not a statutory-contact or legal-compliance claim.

`emergency.attempt` uses the existing break-glass recent-MFA policy. The
retired `POST /api/v2/emergency/read-card` returns only `410` with
`EMERGENCY_DIRECT_CARD_READ_RETIRED`; it resolves no card, fetches no patient,
and returns no snapshot. Controlled break-glass issuance and emergency-summary
access remain the emergency path; revocation remains available to an
authenticated provider after a trust suspension.

Delegated document work stores only non-secret initiation provenance. Its
central recheck permits only explicitly active workflow states and reloads
current provider/facility/affiliation trust plus the live document-processing
consent immediately before every source read, before synchronous submission,
and before asynchronous initial or reconciliation submission. A status-only
reconciliation never reads or stages source material. It rechecks again after
external return, and again after staging cleanup before a result may be marked
complete or handed downstream. Missing, malformed, stale, revoked, unavailable,
or state-ineligible assurance atomically quarantines the job with a value-free
outbox event and terminalizes the provider attempt where one exists. Once that
transaction is durable, its original error, completion time, and canonical
denial event are monotonic; a later lifecycle denial neither replaces them nor
reopens the workflow. Cleanup failures are logged without replacing the
original known denial.

Both direct and human-adjudication clinical commits complete non-mutating
preflight and lock acquisition first, then reauthenticate the provider and
revalidate live patient-specific document access, its job binding, and the
erasure registry using that fresh context immediately before the first clinical
mutation. They repeat the provider, patient-authority, and erasure decision
immediately before the outer durable commit so a denial rolls back clinical
rows, timelines, commit markers, and required outbox facts together. Logout
does not erase a valid delegated initiation, while current account disable,
credential disable, professional suspension, facility suspension, affiliation
revocation, capability removal, consent loss, or erasure state denies the next
protected check.

The contact-assurance rule is frozen as `EMAIL_AND_PHONE`
(`clinical-contact-email-and-phone/v1`): both independently verified contact
fields are required. Professional-grace duration, retention, and external
NMC/SMC/ABDM integration remain policy decisions. An absent contact policy is
a fail-closed denial; grace has no effect unless a separately approved
expiration is recorded. This documentation makes no DPDP, NMC, ABDM, HPR/HFR,
Aadhaar, or production-integration compliance claim.

### Slice-3 End-to-End Adversarial Qualification (Phase 3G) and SEC-041 Contact Mutation Isolation

Phase 3G end-to-end qualification was executed against disposable loopback PostgreSQL and Redis in `tests/integration/test_provider_registration_trust_e2e_postgres_redis.py`.
The canonical 12-test qualification suite verified all Slice 3 invariants: fresh migration to sole head `20260903_trust_authorization` with zero auto-grants and zero legacy backfills, provider registration bootstrap with zero authority and strict idempotency replay/hash collision protection, professional transition adversarial proofs with fail-closed gates, facility and affiliation scoping with strict actor-facility isolation, mark recheck due with zero grace persistence, contradictory HTTP reviewer race with PostgreSQL row-level locks and CAS version conflict handling (409), CSRF double-submit cookies with CORS and session isolation, legacy role confusion matrix with all 6 legacy roles strictly denied (403 AUTHORIZATION_DENIED), outbox secret scanning with zero credentials/secrets/PII, exact 24 command-specific POST route table verification, and contact mutation transaction isolation (SEC-041).

#### SEC-041: Contact Mutation Transaction Isolation (Phase 3G Remediation)

Authenticated provider contact-assurance HTTP mutation endpoints (`POST /me/contact/email/challenge`, `POST /me/contact/phone/challenge`, `POST /me/contact/email/verify`, `POST /me/contact/phone/verify`, `PUT /me/contact/email`, `PUT /me/contact/phone`) must execute their mutation logic within a distinct, clean database session (`get_provider_contact_mutation_session`), separated from the provider authentication session.
Provider authentication read queries that auto-begin an implicit transaction in SQLAlchemy must never taint or share the session passed to `provider_contact_assurance_service`.
The contact-assurance service retains sole, top-level ownership of its outer transaction boundary via `async with db.begin():`.
Session separation guarantees that:
1. `mutation_db.in_transaction()` is `False` at service entry.
2. The contact-assurance service manages its own locking, idempotency reservation, mutation, and audit-outbox staging within a single atomic transaction.
3. Audit failure atomicity is fully preserved: an audit outbox failure triggers complete rollback of verification timestamps, challenge consumption, and idempotency status.
4. No nested transactions (`begin_nested()`) are used in `provider_contact_assurance_service`, preserving deterministic failure modes and top-level transaction boundaries.

This qualification represents synthetic local qualification only against loopback disposable PostgreSQL and Redis. No live email/SMS delivery qualification, no live registry integration qualification, and no production deployment qualification is claimed. This control does not constitute ABDM, HPR, DPDP, or statutory compliance.

#### SEC-042: Organizational Trust Permission Administration Boundary (Slice 4 Phase 4B)

```text
Authentication
!= Organizational trust permission
!= Professional verification
!= Facility verification
!= Affiliation lifecycle
!= Clinical capability
!= Patient consent
```

Slice 4 governs organizational trust-management permission administration. The pure domain policy (`app/services/provider_trust_permission_policy.py`) enforces strict boundaries between ordinary subordinate administration, root governance, and clinical capabilities:

1. **Public/Ordinary Delegation Matrix**: A `TRUST_PERMISSION_MANAGE` holder may administer only subordinate permissions (`PROFESSIONAL_REVIEW`, `FACILITY_REVIEW`, `AFFILIATION_MANAGE`). Any ordinary command targeting `TRUST_PERMISSION_MANAGE` fails closed with `ROOT_PERMISSION_OFFLINE_ONLY`. Ordinary HTTP administration must never mint or revoke root authority.
2. **Root-of-Trust Operational Boundary**: There is currently no governed root bootstrap in public HTTP or runtime startup (HIGH DESIGN RISK: an unsafe future bootstrap mechanism could create uncontrolled Tier-0 authority; the current absence is an intentional operational boundary and product gap). Root provisioning is reserved for offline governance tooling.
3. **Self-Escalation Controls**: Self-granting is strictly prohibited (`SELF_GRANT_PROHIBITED`) across all permissions. Self-revocation of subordinate permissions is permitted because it strictly reduces authority and remains fully auditable.
4. **Target Eligibility**: Requires target provider existence, active account (`is_active` and `status == 'active'`), and active `ProviderCredential`. It deliberately does not require prior professional verification, facility verification, active affiliation, clinical capability, contact assurance, or MFA at grant issuance.
5. **Scope Derivation & Validation**: Scope is strictly server-derived via `scope_for_permission()`. Global permissions (`PROFESSIONAL_REVIEW`) prohibit a `facility_id`; facility permissions (`FACILITY_REVIEW`, `AFFILIATION_MANAGE`) require a `facility_id`.
6. **Slot Conflicts & Expired-Slot Supersession**: Because PostgreSQL partial unique indexes enforce single-active-grant uniqueness where `revoked_at IS NULL`, an expired grant (`valid_until <= now`) continues to hold the uniqueness slot until explicitly revoked. The pure policy produces an atomic supersession plan for expired unrevoked slots (`superseded_grant_id` with internal `EXPIRED_SUPERSEDED` revocation) while denying active/future-effective collisions (`ACTIVE_GRANT_EXISTS`).
7. **Append-Only Immutability**: Existing grant rows are never modified in place (no changes to provider, permission, scope, facility, or validity). Authority changes require inserting a new grant row or setting `revoked_at`.
8. **Audit Vocabulary & Domain Invariant**: Extended `ProviderTrustAuditEvent` with `PROVIDER_TRUST_PERMISSION_GRANTED` and `PROVIDER_TRUST_PERMISSION_REVOKED`. The audit domain remains `AuditDomain.PLATFORM` (no `SECURITY` domain added). No time-driven `EXPIRED` event is introduced.
9. **Schema Sufficiency**: The existing `ProviderTrustPermissionGrant` schema is sufficient for Phase 4B and the currently frozen ordinary subordinate grant/revoke design. No schema change is required at this phase.

This documentation is an internal engineering specification and makes no DPDP, NMC, ABDM, HPR/HFR, or statutory compliance claims.

#### SEC-043: Affiliation-Independent Provider Step-Up Authentication Boundary (Slice 4 Phase 4D)

```text
Step-up authentication
!= Organizational authorization
!= Active hospital affiliation
!= Clinical capability
!= Professional verification
```

Slice 4 Phase 4D refactors `POST /api/v2/auth/mfa/verify-action` to establish an affiliation-independent provider MFA step-up boundary suitable for organizational trust-management permission administration:

1. **Affiliation Independence**: Step-up authentication depends on `get_provider_step_up_principal` (`ProviderStepUpPrincipal`), intentionally decoupling MFA verification from `get_current_provider` (`ProviderContext`). Providers without active hospital affiliations, facility verifications, or clinical roles can successfully step up their session assurance.
2. **Session Principal & Transport Binding**: Resolves the caller from an existing live opaque Redis session (`provider_session:<token>`), supporting Bearer token and HttpOnly cookie (`nexa_provider_session`). Conflicting tokens across both transports are rejected with `401 AMBIGUOUS_SESSION_TRANSPORT`. User-Agent hard binding is strictly enforced; IP rotation is admitted with warning logs.
3. **Stale/Missing MFA Elevation**: Existing sessions with stale (`mfa_verified_at > 15m`) or missing MFA timestamps are admitted to step up (the explicit elevation path). Naive or future-dated timestamps fail closed (`401 INVALID_SESSION_STATE`).
4. **Account & Credential Verification**: Revalidates PostgreSQL `ProviderIdentity` and `ProviderCredential` without clinical joins, enforcing `is_active`, `status == "active"`, `credential.is_active`, and `credential.mfa_enabled`.
5. **Replay-Resistant TOTP Consumption**: TOTP verification uses `verify_totp_code_once`, atomically consuming the counter window in Redis. Replayed or expired codes fail closed (`401 INVALID_MFA_CODE`). Redis failure fails closed.
6. **In-Place Refresh & TTL Preservation**: Updates `mfa_verified_at` on the same session token in place. The session expiration TTL is strictly preserved and never extended.
7. **Audit-Before-Refresh Ordering**: The audit event `PROVIDER_STEP_UP_MFA_VERIFIED` (`AuditDomain.AUTH`) must append successfully via `append_audit_log_or_503` before `mark_provider_session_mfa_verified` modifies Redis. An audit failure fails closed with 503 and leaves the prior session MFA timestamp unchanged.
8. **Non-Escalation & Authority Separation**: Step-up refreshes session authentication assurance only; it does not grant permissions or authorize organizational mutations. Phase 4C remains the sole authority gate, independently validating row locks, provider active status, and explicit unrevoked `TRUST_PERMISSION_MANAGE` grants alongside the 15-minute freshness check.

This documentation is an internal engineering specification and makes no DPDP, NMC, ABDM, HPR/HFR, or statutory compliance claims.

#### SEC-044: Organizational Trust Permission Administration HTTP Boundary (Slice 4 Phase 4E)

```text
HTTP Command Adaptation
!= Transaction Ownership
!= Permission Policy
!= Root Governance Tooling
!= MFA Step-Up Boundary
!= Clinical Role / Capability
```

Slice 4 Phase 4E exposes the already-authoritative Phase 4C permission application service through a minimal, strict HTTP command surface under `/api/v2/provider-trust`:

1. **Exact 26-Route Surface**: Exposes exactly two new command-specific POST endpoints (`POST /api/v2/provider-trust/permissions/grant`, `POST /api/v2/provider-trust/permissions/{grant_id}/revoke`). The total provider-trust command surface expands from 24 (Slice 3F lifecycle) to exactly 26 POST endpoints. Zero GET, PATCH, DELETE, list, or search endpoints exist under `/api/v2/provider-trust`.
2. **Principal & Clean Session Boundary**: Both endpoints depend strictly on `get_provider_trust_route_principal` (`ProviderTrustRoutePrincipal`), which authenticates against Redis and executes zero PostgreSQL queries. The request-scoped `AsyncSession` arrives at Phase 4C with `in_transaction() == False`. Phase 4C maintains sole ownership of the database transaction (`async with self.db.begin():`). The route layer performs zero database commits, begins, or savepoints.
3. **Mandatory Idempotency**: `Idempotency-Key` header is strictly required on both endpoints. Replay requests return 200 with `idempotent_replay=True`. Key collision with semantic mutation differences returns 409 `IDEMPOTENCY_KEY_REUSED`.
4. **MFA 428 Precondition Mapping**: Phase 4C rejects stale MFA assurance (>15m) with `MFA_STEP_UP_REQUIRED`. The route maps this to `HTTP 428 Precondition Required` (`MFA_STEP_UP_REQUIRED`), enabling callers to step up their session assurance via `POST /api/v2/auth/mfa/verify-action` and retry the exact same idempotency key to completion.
5. **Collapsed Target-State Disclosure**: To prevent provider existence and credential enumeration, all target eligibility denials (`TARGET_PROVIDER_NOT_FOUND`, `TARGET_PROVIDER_INACTIVE`, `TARGET_CREDENTIAL_INACTIVE`) collapse into a uniform `HTTP 404 TARGET_PROVIDER_UNAVAILABLE`.
6. **Root Permission Denial**: Requests targeting root authority (`TRUST_PERMISSION_MANAGE`) in grant or revoke routes fail closed with `HTTP 403 ROOT_PERMISSION_OFFLINE_ONLY`. There is no successful public HTTP route branch for root governance.
7. **Client Revocation Reasons**: `RevokePermissionRequest` restricts revocation reasons to `ClientRevocationReasonCode` (`ACCESS_REMOVED`, `ROLE_CHANGED`, `SECURITY_RESPONSE`, `GOVERNANCE_CHANGE`). `EXPIRED_SUPERSEDED` is server-owned for internal expired-slot supersession and is rejected at input validation (422).
8. **CSRF & Clinical Isolation**: State-changing cookie mutations require double-submit CSRF verification; Bearer tokens operate without cookie CSRF requirements. Permission grants never modify `ProviderHospitalAffiliation.roles`, `ClinicalCapability`, or patient records, and do not confer clinical eligibility under `ClinicalEligibilityService`.

This documentation is an internal engineering specification and makes no DPDP, NMC, ABDM, HPR/HFR, or statutory compliance claims.

#### SEC-045: Governed Offline Root-of-Trust Seam (Slice 4 Phase 4F)

```text
Dedicated Database Credential Custody
!= Provider Authentication
!= Fresh MFA
!= Trust Permission Authority
!= Clinical Capability
!= Patient Consent
```

Slice 4 Phase 4F implements the authoritative offline root-of-trust seam for `TRUST_PERMISSION_MANAGE`:

1. **Offline Authority Boundary**: Public HTTP, provider sessions, and ordinary authentication are strictly prohibited from granting or revoking `TRUST_PERMISSION_MANAGE`. Operational authority is grounded entirely in custody of the dedicated database credential provided via `NEXA_TRUST_ROOT_DATABASE_URL`. The service (`ProviderTrustRootGovernanceService`) and operator script (`scripts/governance_trust_root.py`) operate without FastAPI, Redis, or session dependencies.
2. **Recorded Governance Evidence**: Every mutation requires `operator_actor_id`, `approver_actor_id`, and `governance_reference` (normalized, non-empty, <= 128 characters, `operator_actor_id != approver_actor_id`). These are recorded governance evidence in audit outbox and idempotency records; they do not represent cryptographically verified dual-control authentication by the tool itself.
3. **Safety & Preflight Guards**: The CLI adapter requires:
   - `--expected-database-name`: asserts `SELECT current_database()` matches the expected target (`DATABASE_NAME_MISMATCH`).
   - Schema Revision Preflight: derives repository heads dynamically via Alembic `ScriptDirectory` and requires exactly one head matching the database `alembic_version.version_num` (`SCHEMA_REVISION_MISMATCH`).
   - `--apply`: mandatory explicit execution flag (`EXPLICIT_APPLY_REQUIRED`).
   - Double-entry confirmation: `--target-provider-id` == `--confirm-target-provider-id` and `--grant-id` == `--confirm-grant-id` (`CONFIRMATION_MISMATCH`).
4. **Global Advisory Serialization & 4C Lock Compatibility**: Root mutations acquire a server-owned PostgreSQL transaction advisory lock (`pg_advisory_xact_lock`) before evaluating the root set. Subsequent row locks on the target provider acquire `ProviderIdentity` FOR UPDATE, `ProviderCredential` FOR UPDATE, and `ProviderTrustPermissionGrant` FOR UPDATE in UUID order. This order is strictly compatible with Phase 4C, preventing deadlocks and race conditions.
5. **Expected Active Root Count CAS**: Both grant and revoke operations require `expected_active_root_count`. If the live count of effective, unrevoked root grants differs after acquiring the advisory lock, the mutation denies with `ROOT_SET_CHANGED`.
6. **Bounded Root Lifetime**: Root grants are strictly finite-lived (`valid_until` required, timezone-aware, strictly > transaction now, maximum 90 days). Indefinite roots and client-supplied `valid_from` are rejected.
7. **Target Eligibility**: Root grant targets must have active `ProviderIdentity` (`status == "active"`), active `ProviderCredential`, verified email and phone, and MFA enabled with an encrypted secret. No professional verification, facility verification, or clinical affiliation is required.
8. **Expired-Root Supersession & Revocation Integrity**: Active or future-effective root duplicates deny as `ACTIVE_ROOT_GRANT_EXISTS`. Expired unrevoked root slots undergo atomic supersession (`superseded_grant_id` with internal server-owned `EXPIRED_SUPERSEDED` revocation reason). Root revocation operates against inactive, suspended, or disabled accounts as a security containment primitive using a closed offline reason vocabulary (`ACCESS_REMOVED`, `SECURITY_RESPONSE`, `GOVERNANCE_CHANGE`, `ROOT_ROTATION`, `COMPROMISE_RESPONSE`).
9. **Zero-Root Containment & Recovery**: Revoking the final effective root requires explicit acknowledgment (`--acknowledge-zero-active-roots`); otherwise, it denies with `ZERO_ROOT_ACK_REQUIRED`. Re-establishing root authority from a zero-root state requires governed offline `grant_root` with `expected_active_root_count=0`.
10. **Transactional Atomicity & Audit Outbox**: Root mutation, audit outbox (`AuditContext.platform(domain=AuditDomain.PLATFORM)`), and mutation idempotency (`platform-provider-trust`) share a single transaction (`async with self.db.begin():`). Replays return 200 with `idempotent_replay=True`.

This documentation is an internal engineering specification and makes no DPDP, NMC, ABDM, HPR/HFR, or statutory compliance claims.

#### SEC-046: Slice 4 Final Organizational Trust Administration Qualification (Phase 4G)

```text
Synthetic Local Qualification
!= Production Deployment
!= Cloud KMS / Hardware HSM Evidence
!= Statutory / Regulatory Certification
!= ABDM / NMC / DPDP Compliance
```

Phase 4G performs the final end-to-end adversarial, PostgreSQL, and Redis qualification of Slice 4 (Organizational Trust Permission Administration) across its full canonical journey and adversarial matrices:

1. **Canonical 14-Step Full Journey**: Validates the end-to-end lifecycle on real PostgreSQL and Redis:
   - Step 1: Unprovisioned provider denied permission administration (403 `AUTHORIZATION_DENIED`).
   - Step 2: Governed offline root provisioning via `scripts/governance_trust_root.py` (`GRANT_ROOT` -> `TRUST_PERMISSION_MANAGE`).
   - Step 3: Root alone without fresh MFA denied (428 `MFA_STEP_UP_REQUIRED`), with zero subordinate permission rows created.
   - Step 4: Real affiliation-independent MFA step-up via `POST /api/v2/auth/mfa/verify-action` consumes TOTP, updates `mfa_verified_at` in place on the same session, and logs `PROVIDER_STEP_UP_MFA_VERIFIED` (`AUTH` domain).
   - Step 5: Same-key retry of Step 3 succeeds (200, `PROFESSIONAL_REVIEW` granted, outbox partitioned `platform:platform`).
   - Step 6: Idempotent replay with same key returns original response (`idempotent_replay=True`).
   - Step 7: Scope violations denied (global with facility -> 400 `GLOBAL_PERMISSION_FACILITY_PROHIBITED`; facility without facility -> 400 `INVALID_REQUEST`).
   - Step 8: Facility-scoped permission granted (`AFFILIATION_MANAGE` bound to `fac_id`, outbox partitioned `hospital:{fac_id}:platform`).
   - Step 9: Re-granting active permission denied (409 `ACTIVE_GRANT_EXISTS`).
   - Step 10: Target account deactivation revokes subordinate permission via `apply_revoke` (200, `revocation_reason_code=ACCESS_REMOVED`).
   - Step 11: Idempotent replay of revocation returns `idempotent_replay=True`.
   - Step 12: Re-revocation denied (409 `GRANT_ALREADY_REVOKED`).
   - Step 13: Offline root revocation via governance CLI (`REVOKE_ROOT`, `expected_active_root_count=1`, `acknowledge_zero_active_roots=True`).
   - Step 14: Prior manager immediately denied on ordinary grant route (403 `AUTHORIZATION_DENIED`).

2. **Public Root Protection Matrix**: Direct attempts to grant or revoke `TRUST_PERMISSION_MANAGE` via public HTTP routes strictly fail closed (403 `ROOT_PERMISSION_OFFLINE_ONLY`), and attempts with non-existent grant IDs return 403 `ROOT_PERMISSION_OFFLINE_ONLY` before target lookup.
3. **Legacy Role & Clinical Confusion Matrix**: Zero legacy clinician/reviewer roles confer trust permission authority (403 `AUTHORIZATION_DENIED`). Trust permissions confer zero clinical capabilities, zero professional verifications, zero hospital affiliations, and zero interactive clinical eligibility under `ClinicalEligibilityService`.
4. **Authentication & Session Boundary Matrix**: Missing sessions, non-Bearer schemes, invalid session tokens, expired Redis sessions, and User-Agent mismatches fail closed with uniform 401 `PROVIDER_SESSION_REQUIRED`. Stale MFA returns 428 `MFA_STEP_UP_REQUIRED`. Session IP rotation is admitted with warning logs.
5. **Target Disclosure Prevention Matrix**: Uniform `404 TARGET_PROVIDER_UNAVAILABLE` returned for non-existent providers, inactive providers, and providers with inactive credentials, completely mitigating account-state enumeration oracles.
6. **Adversarial Request Shape Matrix**: Extraneous fields (422), non-UUID identifiers (422), invalid ISO datetimes (422), naive datetimes (400 `INVALID_DATETIME_TIMEZONE`), inverted intervals (400 `INVALID_VALIDITY_INTERVAL`), and client attempts to pass internal `EXPIRED_SUPERSEDED` revocation reason (422) strictly fail closed.
7. **Adversarial Offline Root CLI Matrix**: Validates DB name enforcement (`DATABASE_NAME_MISMATCH`), schema revision preflight (`SCHEMA_REVISION_MISMATCH`), double-confirmation mismatches (`CONFIRMATION_MISMATCH`), missing `--apply` (`EXPLICIT_APPLY_REQUIRED`), target contact unverified, target credential inactive, zero-root acknowledgment guard, and stale expected-count CAS (`ROOT_SET_CHANGED`).
8. **Concurrency & Atomicity Qualification**:
   - Root set serialization: concurrent root grants serialize under PostgreSQL transaction advisory locks (`pg_advisory_xact_lock`); CAS enforces expected count.
   - Ordinary duplicate grants: concurrent identical grants serialize on target locks (exactly one succeeds; second denies with 409 `ACTIVE_GRANT_EXISTS`).
   - Reciprocal managers: deterministic UUID-ordered row locking eliminates PostgreSQL deadlocks.
   - Root revocation linearization: revoking manager root immediately invalidates in-flight subordinate grants upon lock acquisition (403 `AUTHORIZATION_DENIED`).
9. **Lifecycle & Temporal Boundaries**: Expired root grants deny authority at boundary (`valid_until <= now`), future-effective root grants deny before `valid_from`, and contact assurance invalidation / account deactivation immediately revoke authority upon row evaluation.
10. **Audit Outbox & Route Freeze**: Verified strict partition derivation (`platform:platform` for global, `hospital:{fac_id}:platform` for facility scope), value-free payloads with server-owned metadata (`governance_mode: OFFLINE_ROOT`), and exact 26-route provider-trust command surface freeze.

This documentation is an internal engineering specification and records synthetic qualification evidence against disposable local PostgreSQL and Redis. It makes no DPDP, NMC, ABDM, HPR/HFR, or statutory compliance claims.

#### SEC-047: Verification Evidence and Facility Trust Schema Foundations (Phase 5B)

```text
Manual Reviewer Attestation
!= Server Registry Observation
!= System Automation Authority
!= Clinical Authority
```

Slice 5 Phase 5B implements the schema and persistence foundations for external authoritative verification evidence and facility trust lifecycle parity:

1. **Explicit Provenance Vocabulary**:
   - `MANUAL_REVIEWER_ATTESTATION`: Human-review provenance classification; `adapter_version` may be NULL.
   - `SERVER_REGISTRY_OBSERVATION`: System automated registry integration observation, requiring non-empty `adapter_version`.
   - Neither evidence record type confers clinical capability, modifies provider roles, or bypasses `ClinicalEligibilityService`.
2. **Immutable Append-Only Evidence**:
   - Evidence records (`ProviderTrustVerificationEvidence`) are strictly append-only.
   - PostgreSQL trigger `trg_provider_trust_verification_evidence_immutable` denies all `UPDATE` and `DELETE` attempts with error code `55000` (`PROVIDER_TRUST_VERIFICATION_EVIDENCE_IMMUTABLE`).
   - Foreign keys to `ProfessionalVerification` and `FacilityVerification` enforce `ondelete="RESTRICT"`, preventing accidental cascade deletion of parent verification records while evidence exists.
3. **Strict Resource Target XOR Constraint**:
   - Every evidence record must bind to exactly one resource: either `professional_verification_id` or `facility_verification_id`, never both and never neither (`ck_provider_trust_verification_evidence_resource_target`).
4. **No Raw External Response or Token Storage**:
   - Storing raw HTTP/HTML responses, raw external JSON payloads, or external authorization/access tokens is strictly prohibited.
   - Only a bounded SHA-256 evidence digest (64 hex characters) is recorded alongside structured status, reason codes, and validity windows.
5. **Facility Trust Schema Parity**:
   - `FacilityVerification` is extended with 9 fields matching professional verification: `registration_authority_code`, `registration_number_normalized`, `registration_valid_from`, `registration_valid_until`, `grace_expires_at`, `recheck_attempted_at`, `recheck_failure_reason`, `previous_verification_valid`, `authoritative_adverse_signal_at`.
   - Facility grace remains disabled (`grace_expires_at` is schema-only; no grace policy or automated extension is enabled).
6. **No Multi-License Redesign**:
   - Professional verification remains 1:1 with provider identity (`provider_id` unique constraint preserved).
7. **Synthetic Local Qualification Disclaimer**:
   - All qualifications are executed against disposable local loopback PostgreSQL.
   - No claim of live ABDM, HFR, HPR, NMC, SMC, DPDP, or statutory compliance is made.

#### SEC-048: Registry Adapter Contract and Normalized Observation Boundary (Phase 5C)

```text
Registry Adapter
!= Verification Evidence Persistence
!= Lifecycle Authority
!= Clinical Authority
```

Slice 5 Phase 5C implements the pure, fail-closed registry adapter boundary for external professional and facility verification integrations:

1. **Pure Data Observation Invariant**:
   - `RegistryObservation` is pure observed data; it never confers clinical capability, modifies provider roles, or bypasses `ClinicalEligibilityService`.
   - Permanent invariant:
     ```text
     REGISTRY LOOKUP REQUEST
     != REGISTRY OBSERVATION
     != VERIFICATION EVIDENCE RECORD
     != LIFECYCLE DECISION
     != SYSTEM AUTOMATION AUTHORITY
     != CLINICAL AUTHORITY
     ```
2. **Server-Owned Source Identity & Guarded Resolution**:
   - Every adapter declares an immutable `RegistrySourceDescriptor` with server-controlled `source_id`, `adapter_version`, and `supported_resource_types`.
   - The descriptor is resolved exactly once per public lookup invocation via `_resolve_source_descriptor()`, freezing source identity for the entire operation.
   - Descriptor resolution execution itself is sanitized: any exception or invalid descriptor type fails closed with `RegistryAdapterContractError("Registry adapter descriptor resolution failed")`.
   - Authority codes and source identifiers are bounded to 64 canonical characters matching 5B schema boundaries (`^[A-Z0-9][A-Z0-9_.-]{0,63}$`).
   - No raw API secrets, bearer tokens, or client credentials may be stored in descriptors or observation results.
3. **Template Method Safe-by-Construction Architecture**:
   - `RegistryAdapter` implements public concrete template methods (`lookup_professional`, `lookup_facility`) that guard invocation of protected hooks (`_lookup_professional`, `_lookup_facility`).
   - Pre-invocation check enforces resource support; unsupported resources fail immediately with `RegistryUnsupportedResourceError` before protected execution starts.
   - Guarded execution wraps ANY exception raised by protected hooks into generic sanitized `RegistryAdapterContractError("Registry adapter unexpected execution error")` outside the exception-handling context; zero underlying exception details, URLs, credentials, or tokens are retained or leaked in traceback chains (`__cause__` and `__context__` remain `None`).
   - Automatic post-invocation validation cross-checks source ID, adapter version, resource type, and lookup purpose binding against the request; callers cannot obtain an unvalidated observation.
4. **Closed Resource, Outcome, and Error Vocabularies**:
   - Resource targets are strictly closed to `PROFESSIONAL` and `FACILITY`.
   - Outcomes strictly reuse the closed 5B vocabulary: `CONFIRMED_ACTIVE`, `CONFIRMED_INACTIVE`, `NOT_FOUND`, `IDENTITY_MISMATCH`, `AMBIGUOUS`, `SOURCE_UNAVAILABLE`, `SOURCE_RESPONSE_INVALID`, `SOURCE_AUTHENTICATION_FAILURE`, `SOURCE_INTEGRITY_FAILURE`, `REVIEW_REQUIRED`.
   - `SOURCE_UNAVAILABLE` is reserved exclusively for genuine transient network/transport failures and must never be used for upstream authentication/authorization failures, signature errors, or malformed responses.
   - Adapter errors use a closed class-owned error-code vocabulary; constructors provide no arbitrary `error_code` override, and error messages use safe static strings without echoing untrusted input parameters.
5. **Normalized Request Contracts Without Authority Leakage**:
   - `ProfessionalLookupRequest` and `FacilityLookupRequest` accept only normalized authority code, normalized registration number, and lookup purpose.
   - Professional registration numbers are strictly canonical (`^[A-Z0-9/]{1,128}$`), rejecting whitespace, lowercase, hyphens, and non-canonical punctuation.
   - Facility registration numbers are bounded ($\le 128$), trimmed and control-character-free; source-specific canonical syntax is deferred to qualified concrete adapters.
   - Provider passwords, session tokens, MFA timestamps, trust permissions, clinical capabilities, and patient identifiers are strictly forbidden from request shapes.
6. **Observation Provenance String Hygiene & No Raw Payloads**:
   - `RegistryObservation` never retains raw HTTP bytes, raw JSON/XML, HTML, response excerpts, headers, cookies, or external tokens.
   - Optional provenance references (`source_record_reference`, `external_transaction_id`) enforce strict non-empty, trimmed, control-character-free bounds (rejecting newlines, carriage returns, and tabs).
   - `binding_method` enforces canonical uppercase token format (`^[A-Z0-9][A-Z0-9_.-]{0,63}$`).
   - Response integrity is recorded via `compute_response_digest` as a 64-character lowercase SHA-256 hexadecimal string over exact response bytes.
7. **UTC Normalization and Clock-Skew Tolerance**:
   - Timezone-aware observation datetimes (`observed_at`, `observed_valid_from`, `observed_valid_until`) are automatically normalized to UTC.
   - Future observation timestamps are bounded by a strict 300-second (5-minute) clock-skew tolerance against UTC `now()`; observations beyond this threshold fail closed.
8. **AST-Enforced Architectural Purity and Isolation**:
   - Structural AST guards verify that `provider_verification_registry.py` imports no networking (`httpx`, `requests`, `aiohttp`, `urllib`, `socket`), database/ORM (`sqlalchemy`, `sqlmodel`, `alembic`), Redis, web framework (`fastapi`), or clinical authority modules.
9. **Synthetic Qualification Only**:
   - All concrete external integrations remain unverified; only `SyntheticRegistryAdapter` is implemented for deterministic testing with clock injection and outcome overrides.
   - Zero live registry integration with NMC, SMC, ABDM HPR, ABDM HFR, NHA, or ROHINI is claimed.
   - Zero database writes, zero migrations, zero system authority, and zero HTTP routes are introduced.
   - No claim of statutory or regulatory compliance is made.

#### SEC-049: Registry Observation Decision Policy and Automation Eligibility Freeze (Slice 5 Phase 5D)

```text
Registry Observation
!= Decision Policy
!= Automation Eligibility
!= System Execution Authority
!= Lifecycle Mutation
!= Clinical Authority
```

Slice 5 Phase 5D implements the pure decision-policy layer that evaluates a validated `RegistryObservation` against trusted current verification context and determines automation eligibility without granting execution authority or modifying database state:

1. **Permanent Authority Chain**:
   - The decision policy is pure and advisory; it never mutates lifecycle rows, creates system sessions, manufactures reviewer credentials, issues tokens, or interacts with `ClinicalEligibilityService`.
   - `VerificationDecisionPlan` is purely advisory and does not convey execution authority; Phase 5E must recompute and validate against locked state and never trust a caller-provided plan.
   - Permanent chain invariant:
     ```text
     REGISTRY OBSERVATION
     != DECISION POLICY
     != AUTOMATION ELIGIBILITY
     != SYSTEM EXECUTION AUTHORITY
     != LIFECYCLE MUTATION
     != CLINICAL AUTHORITY
     ```

2. **Immutable Context Models & Clean Normalization**:
   - `ProfessionalVerificationContext` and `FacilityVerificationContext` are slotted, frozen dataclasses requiring explicit types and timezone-aware timestamps normalized to UTC.
   - Authority codes and registration numbers are validated as non-empty stripped strings with equality checks against lookup requests. Canonical professional registration format validation remains owned by Phase 5C (`VALID_REGISTRATION_NUMBER_RE` from `app.services.provider_verification_registry`).
   - Failure state tracking strictly accepts canonical `VerificationSourceFailureReason` (`SOURCE_UNAVAILABLE`, `SOURCE_RESPONSE_INVALID`, `SOURCE_NOT_FOUND`, `REVIEW_REQUIRED`), rejecting observation-only outcomes (`CONFIRMED_INACTIVE`, `IDENTITY_MISMATCH`, `SOURCE_AUTHENTICATION_FAILURE`, `SOURCE_INTEGRITY_FAILURE`).
   - Cross-resource identity protection verifies that lookup request registration parameters match the context registration identity; mismatches return `HUMAN_REVIEW_REQUIRED` with `REGISTRATION_IDENTITY_MISMATCH`.
   - Request and observation lookup purposes must match strictly; any mismatch fails closed (`VerificationPolicyInputError`).

3. **Pure Output Plan (`VerificationDecisionPlan`)**:
   - Returns a frozen, slotted dataclass containing:
     `resource_type`, `disposition`, `candidate_command`, `expected_resource_version`, `reason_code`, `requires_human_review`, `grace_expires_at`, `source_id`, `lookup_purpose`, `outcome`.
   - Contains zero authority fields: no actor IDs, session tokens, bypass flags, or transaction handles.

4. **Permanent Human Gates on Initial Verification & Manual Review Purpose**:
   - Initial verification for professionals (`PENDING_REVIEW`, `NOT_SUBMITTED`) and facilities (`PENDING_VERIFICATION`, `DRAFT`) is permanently human-gated (`HUMAN_REVIEW_REQUIRED` with `INITIAL_VERIFICATION_HUMAN_GATE_REQUIRED`).
   - Automated initial activation is strictly prohibited, regardless of registry observation outcome.
   - `REJECTED` is a terminal state; it is not classified as an initial state.
   - `MANUAL_REVIEW` lookup purpose is permanently human-gated (`HUMAN_REVIEW_REQUIRED` with `MANUAL_REVIEW_PURPOSE_HUMAN_REQUIRED`, `candidate_command=None`), regardless of resource lifecycle state (including terminal, suspended, initial, verified, or recheck states) or observation outcome. The `MANUAL_REVIEW` gate evaluates immediately after request/observation purpose and identity binding, strictly preceding state-specific automation policies.

5. **Strict Positive Recheck Requirements & Automation Candidate Commands**:
   - Positive recheck can only produce `SYSTEM_TRANSITION_CANDIDATE` with `candidate_command=COMPLETE_RECHECK` when:
     - **Professional**:
       - Resource is in active recheck state (`RECHECK_DUE`).
       - Observation `lookup_purpose == RECHECK` and `outcome == CONFIRMED_ACTIVE`.
       - Observation `identity_binding_result == MATCHED`.
       - Established server source continuity: `server_provenance_established` is True and matches `established_server_source_id == observation.source_id`.
       - Matching registration identity between request and context.
       - No authoritative adverse signals recorded (`authoritative_adverse_signal_at is None`).
       - Registration validity: `registration_valid_until is None` or `registration_valid_until > now`.
       - Current resource version >= 1.
     - **Facility**:
       - Resource is in active recheck state (`RECHECK_REQUIRED`).
       - Observation `lookup_purpose == RECHECK` and `outcome == CONFIRMED_ACTIVE`.
       - Observation `identity_binding_result == MATCHED`.
       - Established server source continuity: `server_provenance_established` is True and matches `established_server_source_id == observation.source_id`.
       - Matching registration identity between request and context.
       - Current resource version >= 1.
       - *(Note: Facility verification context does not evaluate `authoritative_adverse_signal_at` or `registration_valid_until` as facility trust does not track these in context/model).*
   - If any prerequisite fails, the disposition falls closed to `HUMAN_REVIEW_REQUIRED`.

6. **Fail-Closed Outage Handling and 24-Hour Grace Rules**:
   - Grace periods are limited strictly to `SOURCE_UNAVAILABLE` on a currently `VERIFIED` professional with established server source provenance, valid unexpired registration, AND `observation.lookup_purpose == VerificationEvidenceLookupPurpose.RECHECK`.
   - Outages during `ADVERSE_SIGNAL_CHECK` receive NO grace period; an unavailable source during adverse signal check yields `SYSTEM_FAIL_CLOSED_AND_REVIEW` with `MARK_RECHECK_DUE`.
   - Grace duration is strictly `min(now + 24 hours, registration_valid_until)`. If registration validity is already expired, grace cannot be granted.
   - Non-outage failures (`NOT_FOUND`, `IDENTITY_MISMATCH`, `CONFIRMED_INACTIVE`, `SOURCE_AUTHENTICATION_FAILURE`, `SOURCE_INTEGRITY_FAILURE`, `SOURCE_RESPONSE_INVALID`, `AMBIGUOUS`, `REVIEW_REQUIRED`) never receive grace and transition immediately to recheck with human review required.
   - Repeated outage during active grace preserves the existing `grace_expires_at` without extending the deadline.
   - Facility grace is permanently disabled (`grace_expires_at` is always None for facilities).

7. **Terminal and Suspended State Protection**:
   - Suspended states (`SUSPENDED` for professional; `SUSPENDED` for facility) never allow automated transitions (`HUMAN_REVIEW_REQUIRED` with `SUSPENDED_STATE_NO_AUTOMATION`). Automated `RESTORE` is strictly prohibited.
   - Terminal states (`REJECTED`, `REVOKED`, `EXPIRED`, `VERIFICATION_STALE` for professional; `REJECTED`, `CLOSED` for facility) never allow automated transitions (`HUMAN_REVIEW_REQUIRED` with `TERMINAL_STATE_NO_AUTOMATION`).

8. **Static Automation Command Allowlists**:
   - The set of commands permitted in automated candidate plans is frozen:
     - Professional: `{ProfessionalTransitionCommand.MARK_RECHECK_DUE, ProfessionalTransitionCommand.COMPLETE_RECHECK}`
     - Facility: `{FacilityTransitionCommand.MARK_RECHECK_REQUIRED, FacilityTransitionCommand.COMPLETE_RECHECK}`
   - All other canonical commands (professional: `SUBMIT`, `VERIFY`, `REJECT`, `SUSPEND`, `RESTORE`, `MARK_STALE`, `REVOKE`, `EXPIRE`; facility: `SUBMIT`, `VERIFY`, `REJECT`, `SUSPEND`, `RESTORE`, `CLOSE`) are strictly forbidden from system automation.

9. **Recorded Architectural Gaps for Phase 5E Resolution**:
   - **Observation-Request Structural Lineage Gap (`OBSERVATION_REQUEST_BINDING_GAP`)**: `RegistryObservation` does not contain registration authority or number. The decision policy verifies request == context identity, but cannot independently prove observation was produced by that request. Phase 5E execution boundary must not expose APIs accepting arbitrary independent request and observation pairs; Phase 5E must establish structural invocation lineage (e.g. validated lookup envelopes).
   - **Active Grace Cancellation Gap (`RECHECK_GRACE_CANCELLATION_NOT_EXPRESSIBLE`)**: When a professional is in `RECHECK_DUE` with active grace and receives an authoritative non-outage adverse signal, the Slice-3 lifecycle lacks a non-terminal "cancel grace and remain recheck_due" command. The policy explicitly returns `LIFECYCLE_SEMANTIC_GAP` to preserve safety without invalid mutations.
   - **System Actor Provenance Gap (`SYSTEM_ACTOR_PROVENANCE_GAP`)**: Existing lifecycle verification and recheck planners require reviewer provenance through `reviewer_id` (persisted as `String(128)` and populated by the application layer from authenticated human provider actor identity). Existing lifecycle semantics do not yet distinguish a verified human reviewer actor from an authorized machine/system automation actor. Phase 5D must not fabricate a dummy string (`'system'`, `'registry_worker'`) or fake provider identity to satisfy this field; Phase 5E execution authority must resolve this.

10. **AST-Enforced Purity and Isolation**:
    - Structural AST checks verify that `provider_verification_decision_policy.py` contains zero imports of database sessions, ORM models, SQL engines, HTTP/network clients, Celery/scheduler tasks, authentication routes, or clinical eligibility services.

#### SEC-050: Atomic Verification Application and System Execution Authority (Slice 5 Phase 5E)

```text
REGISTRY LOOKUP INVOCATION + OBSERVATION
!= ENVELOPE STRUCTURAL LINEAGE
!= DECISION POLICY EVALUATION
!= SOURCE AUTOMATION POLICY
!= SYSTEM EXECUTION AUTHORITY
!= LIFECYCLE MUTATION
!= TRANSACTIONAL OUTBOX / AUDIT
!= CLINICAL AUTHORITY
```

Slice 5 Phase 5E implements the atomic transactional application boundary and system execution authority for provider trust verification:

1. **Permanent Authority Separation**:
   - `ProviderVerificationApplicationService` is the sole authorized service orchestrating automated verification application.
   - Automated observations never directly grant clinical access or mutate provider authority outside the governed lifecycle state machine.
   - System actor identity is frozen as the module-level constant `SYSTEM_AUTOMATION_ACTOR_ID = "system:registry_verification_automation"`.

2. **Envelope Structural Lineage (`ValidatedRegistryLookupEnvelope`) and Idempotency**:
   - Resolves the `OBSERVATION_REQUEST_BINDING_GAP`.
   - Binds a specific `RegistryLookupInvocation` (with unique `invocation_id: UUID`) to a validated `RegistryObservation`.
   - Enforces strict structural invariant checks:
     - `invocation.resource_type == observation.resource_type`
     - `invocation.request.lookup_purpose == observation.lookup_purpose`
     - `invocation.invoked_at <= observation.observed_at`
   - Canonical envelope hash deterministically serializes operation (`_OPERATION_NAME = "provider.trust.verification.process.v1"`), invocation metadata (`invocation_id`, `invoked_at`, `resource_id`, `resource_type`, `expected_version`), request fields (`registration_authority_code`, `registration_number_normalized`, `lookup_purpose`), and observation fields (`resource_type`, `source_id`, `adapter_version`, `observed_at`, `lookup_purpose`, `outcome`, `identity_binding_result`, `binding_method`, `source_record_reference`, `observed_valid_from`, `observed_valid_until`, `response_digest`, `external_transaction_id`).
   - Idempotency replay with altered request or observation parameters strictly triggers `IDEMPOTENCY_CONFLICT`.
   - Cross-process / cross-restart invocation persistence, durable retry tracking, worker leasing, and background queueing are explicitly out of scope for Phase 5E and deferred to Phase 5F.

3. **Source Automation Policy and Injected Kill-Switch**:
   - Injected configuration `automation_enabled: bool | Callable[[], bool]` in `ProviderVerificationApplicationService.__init__` without mutable global state; disabled by default.
   - `SourceAutomationPolicy` strict qualification: when `automation_enabled=True`, requires explicit non-empty `source_id`, `resource_type`, `registration_authority_code`, and `approved_adapter_version`.
   - Universal machine authority gating: both global kill switch and qualified base source policy govern ALL candidate machine lifecycle mutations (positive, adverse, and fail-closed).
   - If automation is disabled globally, candidate transitions route to `HUMAN_REVIEW_REQUIRED` with `SYSTEM_AUTOMATION_DISABLED`.
   - If base source policy fails qualification (unmatched source_id, resource_type, authority code, or adapter version), candidate transitions route to `HUMAN_REVIEW_REQUIRED` with `SOURCE_AUTOMATION_POLICY_DENIED`.
   - **Disposition-Aware Binding-Method Qualification**: Positive automated recheck (`COMPLETE_RECHECK`) strictly requires `binding_method_authorized` (non-null, non-empty, and included in `allowed_binding_methods`); failure routes to `HUMAN_REVIEW_REQUIRED` with `SOURCE_AUTOMATION_POLICY_DENIED`. In contrast, fail-closed and adverse candidates (`MARK_RECHECK_DUE`, `CANCEL_RECHECK_GRACE`, `MARK_RECHECK_REQUIRED`) do not require a positive binding method; negative observations (`NOT_FOUND`, `CONFIRMED_INACTIVE`) with null or missing `binding_method` pass policy gating and execute fail-closed mutation.
   - In all denial cases, immutable evidence is recorded, an `OPEN` review work queue record is staged, and zero lifecycle mutations occur.

4. **Governed Same-State Grace Cancellation (`CANCEL_RECHECK_GRACE`)**:
   - Resolves the `RECHECK_GRACE_CANCELLATION_NOT_EXPRESSIBLE` gap.
   - When an adverse finding or non-outage failure occurs during an active grace period on a `RECHECK_DUE` professional, the system executes `CANCEL_RECHECK_GRACE`:
     - Target remains in `RECHECK_DUE` without premature terminal revocation.
     - Clears `grace_expires_at` to `None`.
     - Sets `recheck_failure_reason`: `NOT_FOUND` maps to `SOURCE_NOT_FOUND`, `SOURCE_RESPONSE_INVALID` maps to `SOURCE_RESPONSE_INVALID`, all other outcomes map to `REVIEW_REQUIRED`.
     - Retains `authoritative_adverse_signal_at` only for strong adverse findings (`CONFIRMED_INACTIVE`, `NOT_FOUND`, `IDENTITY_MISMATCH`).
     - Increments target resource version count via optimistic locking.
     - Automatically creates an `OPEN` record in `provider_trust_verification_review_work`.
     - Emits canonical audit event `PROVIDER_RECHECK_GRACE_CANCELLED`.
   - `CANCEL_RECHECK_GRACE` is strictly system-automated; excluded from `professional_command_permission`.

5. **Reviewer Provenance Scope and Invariant**:
   - Resolves the `SYSTEM_ACTOR_PROVENANCE_GAP`.
   - `reviewer_id` on verification records is human-only provenance. The application boundary never manufactures dummy strings or fake provider identities, and never overwrites `reviewer_id` with a system actor.
   - **Reviewer Provenance Scope**: Existing human `reviewer_id` is required ONLY for positive automated recheck (`COMPLETE_RECHECK`). If `reviewer_id` is missing (`None` or empty), positive recheck fails closed to `HUMAN_REVIEW_REQUIRED` with `MANUAL_REVIEW_PURPOSE_HUMAN_REQUIRED`.
   - Conversely, adverse and fail-closed transitions (`MARK_RECHECK_DUE`, `CANCEL_RECHECK_GRACE`, `MARK_RECHECK_REQUIRED`) do NOT require a reviewer; authorized adverse machine transitions execute even when `target.reviewer_id is None`.
   - System automation operates under `SYSTEM_AUTOMATION_ACTOR_ID = "system:registry_verification_automation"`, structurally separated from human reviewer identity.

6. **Explicit Server Provenance FK Linking and Derivation**:
   - `ProfessionalVerification` and `FacilityVerification` maintain `server_provenance_evidence_id` foreign key columns referencing `ProviderTrustVerificationEvidence.id` (`ON DELETE RESTRICT`).
   - Server provenance continuity is derived strictly by querying this linked evidence row in the locked transaction (verifying resource binding, `origin == SERVER_REGISTRY_OBSERVATION`, `outcome == CONFIRMED_ACTIVE`, `identity_binding_result == MATCHED`, and non-empty `source_id`/`adapter_version`), never from free-form projection `target.verification_source`. Corrupt or mismatched anchors raise `TRANSACTION_INTEGRITY_FAILURE`.
   - **SET / PRESERVE Matrix**: Only positive `COMPLETE_RECHECK` updates (`SET`) `server_provenance_evidence_id` to point to the newly inserted immutable positive evidence row. Adverse and fail-closed transitions (`MARK_RECHECK_DUE`, `CANCEL_RECHECK_GRACE`, `MARK_RECHECK_REQUIRED`) strictly `PRESERVE` the existing anchor unchanged.

7. **Verification Review Work Queue (`ProviderTrustVerificationReviewWork`)**:
   - Dedicated table for human review items resulting from automated verification.
   - Enforces database check constraints:
     - `status IN ('OPEN', 'RESOLVED')`
     - Non-empty, trimmed `reason_code`
     - Resolution integrity: `OPEN` items cannot have `resolved_at` or `resolved_by_actor_id`; `RESOLVED` items must have both.
   - Target binding is resolved strictly through `evidence_id` FK (deliberately omitting `target_type`/`target_id` columns from the table).
   - Any active `OPEN` review work item for a target resource blocks positive automated recheck (`OPEN_HUMAN_REVIEW_BLOCKS_AUTOMATION`).

8. **Transactional Atomicity, Server-Owned Idempotency, and Platform Auditing**:
   - Single atomic transaction encapsulates target row lock (`with_for_update`), identity and version validation, decision policy evaluation, immutable evidence insertion, review work staging, lifecycle transition execution, audit event generation, and durable idempotency recording via `public.mutation_idempotency` (`_OPERATION_NAME = "provider.trust.verification.process.v1"`).
   - Server-owned idempotency key derivation: `provider-verification:{resource_type}:{invocation_id}` when omitted by caller.
   - Audit events use `AuditDomain.PLATFORM`: professional verification partitions to `platform:platform`; facility verification partitions to `hospital:{facility_id}:platform`.
   - Audit event metadata payloads (`evidence-obs`, `lifecycle-auto`, `fail-closed`, `review-req`) explicitly record `invocation_id` for end-to-end audit traceability.

9. **Static System Command Allowlists**:
   - `_ALLOWED_SYSTEM_COMMANDS` frozen dict:
     - Professional: `{MARK_RECHECK_DUE, COMPLETE_RECHECK, CANCEL_RECHECK_GRACE}`
     - Facility: `{COMPLETE_RECHECK, MARK_RECHECK_REQUIRED}`
   - Any candidate command outside this allowlist triggers `LIFECYCLE_SEMANTIC_GAP` with `SYSTEM_ACTOR_PROVENANCE_GAP`.

10. **Zero HTTP Routes & Single Migration Head**:
    - Strict route freeze: zero new HTTP routes added. Route inventory remains locked at exactly 26 POST endpoints under `/api/v2/provider-trust`.
    - Sole migration head: `20260906_verification_scheduler` descending linearly from `20260905_verification_application`.


#### SEC-052: Provider Trust Infrastructure and Clinical Authority Qualification (Slice 5 Phase 5G)

```text
ACCOUNT AUTHENTICATION
!= PROFESSIONAL VERIFICATION
!= FACILITY VERIFICATION
!= AFFILIATION LIFECYCLE
!= CLINICAL CAPABILITY
!= PATIENT CONSENT
!= CLINICAL AUTHORITY

TEST EVIDENCE
!= PRODUCTION DEPLOYMENT EVIDENCE

SYNTHETIC REGISTRY EVIDENCE
!= OFFICIAL HPR/HFR QUALIFICATION

GREEN CI
!= EXTERNAL REGISTRY APPROVAL

COMPLETED 5G
!= COMPLETED HPR/HFR SOURCE QUALIFICATION
```

Slice 5 Phase 5G establishes the continuous infrastructure qualification and end-to-end clinical authority invalidation proof on real PostgreSQL and Redis:

1. **Partitioned CI Infrastructure and Anti-Skip Enforcement (Phase 5G-1)**:
   - Automated CI testing in `.github/workflows/ci.yml` is partitioned into three mutually disjoint and exhaustive test sets:
     - **Partition A (`quality.xml`)**: `not postgres and not redis` (quality, lint, pure unit, decision policy, architectural AST isolation).
     - **Partition B (`postgres.xml`)**: `postgres and not redis` (real PostgreSQL schema, migration, locking, transactional outbox, worker leasing, and adversarial races).
     - **Partition C (`postgres-redis.xml`)**: `redis` (real PostgreSQL + Redis session, MFA, consent claim, and clinical authority invalidation).
   - The partitions satisfy `A ∩ B = ∅`, `A ∩ C = ∅`, `B ∩ C = ∅`, and `A ∪ B ∪ C = all collected tests`.
   - Every qualification partition executes `scripts/ci/assert_pytest_junit.py` against its JUnit XML artifact, failing the job if `tests == 0` or if any `failures > 0`, `errors > 0`, or `skipped > 0` are detected. Silent test skips in CI qualification partitions are prohibited.
   - Real CI uses Docker service containers `postgres:16-alpine` and `redis:7-alpine`. These environments are designated strictly as **CI qualification baselines**, not assertions of production deployment infrastructure or production parity.
   - Disposable database isolation (`tests/helpers/qualification_infra.py`) enforces loopback-only URLs (`127.0.0.1`, `localhost`) and restricts destructive database operations strictly to database names matching `nexa_qual_*`.

2. **Real PostgreSQL Adversarial and Concurrency Assurances (Phase 5G-2)**:
   - Validated on real PostgreSQL via `tests/integration/test_provider_trust_adversarial_postgres.py`:
     - **Optimistic Concurrency**: Concurrent human and system lifecycle transitions on the same resource version serialize via PostgreSQL row locks and `expected_version` checks; exactly one transition succeeds while concurrent attempts fail with stale-version conflicts.
     - **Terminal State Non-Resurrection**: Terminal verification states (`REJECTED`, `EXPIRED`, `REVOKED`) cannot be resurrected by automated recheck commands.
     - **Review Work Queue Isolation**: Any active `OPEN` record in `provider_trust_verification_review_work` strictly blocks automatic recheck scheduling.
     - **Scheduler Work Deduplication**: Concurrent schedulers attempting to enqueue duplicate verification work serialize on unique database constraints; duplicate work is not enqueued.
     - **Worker Kill-Switch Authority**: Disabling automation policy prior to worker execution strictly prevents outbound network lookups and lifecycle mutation authority.
     - **Audit Failure Atomicity**: Physical database failure during audit ledger persistence rolls back the enclosing lifecycle transition, evidence insertion, and idempotency reservation atomically.
   - Confirms broader PostgreSQL lifecycle suite coverage: Professional SOURCE_UNAVAILABLE grace is bounded by min(now + 24 hours, authoritative valid_until); it never extends beyond authoritative source validity and repeated outages do not extend an existing grace deadline; immediate active grace cancellation on non-outage adverse signals (`CANCEL_RECHECK_GRACE`), zero grace for authentication or integrity failures, zero grace for facility verification, lost or expired worker lease abandonment with zero evidence, worker terminalization atomicity, worker claim serialization via `SELECT ... FOR UPDATE SKIP LOCKED`, and trust permission revocation atomicity.

3. **True E2E Clinical Authority Invalidation (Phase 5G-3)**:
   - Validated on real PostgreSQL + Redis via `tests/integration/test_patient_provider_true_e2e.py`:
   - Proves the foundational security invariant:
     ```text
     VALID PROVIDER AUTHENTICATION + VALID PATIENT CONSENT != CLINICAL AUTHORITY
     ```
   - Flow: A provider with an authenticated session, completed password + MFA authentication, correct hospital context, approved signed patient consent, and a claimed consent capability initially reads patient summary (`GET /api/v2/patient/{id}/summary` returns `200 OK`).
   - Retaining the **SAME provider session token**, the **SAME consent token**, and the **SAME patient/hospital context**, authoritative server-owned provider trust is mutated in PostgreSQL without new login, new MFA, or new consent approval:
     - **Professional Verification Loss**: `ProfessionalVerification.status = SUSPENDED` immediately returns `403 Forbidden` (`{"error_code": "CLINICAL_ELIGIBILITY_DENIED"}`) with audit action `CLINICAL_ELIGIBILITY_DENIED` and denial code `PROFESSIONAL_SUSPENDED`.
     - **Facility Verification Loss**: `FacilityVerification.status = SUSPENDED` immediately returns `403 Forbidden` (`{"error_code": "CLINICAL_ELIGIBILITY_DENIED"}`) with audit denial code `FACILITY_SUSPENDED`.
     - **Affiliation Trust Loss**: `ProviderHospitalAffiliation.trust_status = SUSPENDED` immediately returns `403 Forbidden` (`{"error_code": "CLINICAL_ELIGIBILITY_DENIED"}`) with audit denial code `AFFILIATION_SUSPENDED`.
     - **Clinical Capability Loss**: Restricting affiliation roles to `["clinical_reviewer"]` (removing `record.read`) immediately returns `403 Forbidden` (`{"error_code": "CLINICAL_ELIGIBILITY_DENIED"}`) with audit denial code `CLINICAL_CAPABILITY_NOT_GRANTED`.
     - **Contact Assurance Loss**: Clearing phone verification timestamp (`phone_verified_at = None`) immediately returns `403 Forbidden` (`{"error_code": "CLINICAL_ELIGIBILITY_DENIED"}`) with audit denial code `CONTACT_VERIFICATION_REQUIRED`.
     - **Credential Deactivation**: Setting `ProviderCredential.is_active = False` immediately returns `401 Unauthorized` (`{"detail": "Invalid provider credentials"}`).
     - **Account Deactivation**: Setting `ProviderIdentity.is_active = False` immediately returns `401 Unauthorized` (`{"detail": "Invalid provider credentials"}`).
   - **Enforcement Layers**:
     - Trust, capability, and contact assurance invalidations fail closed at `ClinicalEligibilityService.evaluate_interactive` invoked by route dependency `enforce_current_clinical_capability`.
     - Credential and account deactivations fail closed at provider session re-authentication inside `enforce_current_clinical_capability`.
   - **Consent Preservation**: During all provider denials, the patient consent request remains `status == "approved"`, the claim record remains present, and exactly 1 active capability record remains present in Redis. Proves that patient consent cannot manufacture missing provider authority, and previously issued sessions/capabilities never cache stale provider trust.

4. **Durable Qualification Evidence**:
   - Repository baseline: commit `a695e517fa7d60895f64b7d8744ee24d27cf07b6` on `main`.
   - Backend CI Run `#231` (Run ID `33989301047`): conclusion `success`:
     - Partition A: 3,566 executed, 0 failed, 0 errors, 0 skipped.
     - Partition B: 251 executed, 0 failed, 0 errors, 0 skipped.
     - Partition C: 94 executed, 0 failed, 0 errors, 0 skipped.
   - Frontend CI Run `#180` (Run ID `33989301037`): conclusion `success`.
   - Provider-trust POST route count remains frozen at exactly `26` routes under `/api/v2/provider-trust`.
   - Sole Alembic migration head: `20260906_verification_scheduler`.

5. **External HPR/HFR Registry Limitations and Non-Claims (Mandatory)**:
   - **Synthetic Registry Behavior Only**: Phase 5G qualification uses simulated/synthetic registry adapters and loopback test environments only.
   - **No Official NHA Contract Qualified**: No live ABDM HPR (Healthcare Professionals Registry) or HFR (Health Facility Registry) machine contract is asserted or qualified.
   - **No Production Registry Policies**: No production HPR policy is registered; no production HFR policy is registered.
   - **No Runtime Source Config**: No `RegistrySourceRuntimeConfig` exists for a qualified production ABDM HPR/HFR source; automation remains default-deny for live sources.
   - **HPR Semantic Distinction**: HPR enrollment does NOT equal statutory medical council registration, active licence standing, or statutory practice authority by default.
   - **HFR Semantic Distinction**: National HFR Facility ID does NOT equal Nexa internal `HospitalRegistry.facility_code`. HFR "Verified" standing does NOT equal current operational or statutory facility licensing standing and must not be treated as `CONFIRMED_ACTIVE` without an authoritative legal/technical contract supporting that meaning.
   - **Cadence and Credentials**: No live source URLs, polling cadences, undocumented API endpoints, or production credentials are introduced, approved, or qualified.
   - **Official NHA Dependency**: Official NHA HPR/HFR server-to-server contract qualification remains externally blocked pending authoritative NHA machine contract specifications.

6. **Slice 5 Governance Status**:
   - **Phase 5G**: COMPLETE.
   - **Slice 5 Overall**: PARTIALLY COMPLETE. Slice 5 internal provider-verification architecture, domain modeling, verification application service, scheduler/worker foundations, and PostgreSQL/Redis qualification are complete. Official external HPR/HFR registry source qualification remains blocked pending authoritative external NHA contract input (an external dependency, not an internal implementation defect).


### Patient onboarding profile and legal-acceptance boundary (1B.1)

Patient-self onboarding accepts only an authenticated patient JWT transported as `Bearer <token>`; the server derives patient identity and trusted audit tenant after database identity validation. Request bodies may contain only profile name/date of birth or legal document types, never a patient identifier, provider subject, document version/digest, acceptance timestamp, or audit scope.

Profile name and date of birth are encrypted under the patient envelope key. Profile mutation, DEK staging, and its audit-outbox event remain in one transaction; a profile read never creates a DEK. Erasure and encryption configuration/provider failures fail closed with safe, non-sensitive errors.

Legal version, digest, and timestamp are server-owned. Acceptance contains no profile PII and survives profile-key erasure only as approved non-PII evidence. Current onboarding is derived from current server configuration and durable acceptances, never stored as a mutable completion flag, and becomes incomplete when requirements change or are unavailable. Multi-document acceptance is atomic. Cross-process duplicate acceptance is serialized by database uniqueness; the service uses a savepoint, reloads after a uniqueness race, treats the exact winner as idempotent, and rejects same-version/different-digest races. Legal audit keys deterministically hash the complete non-secret tuple and remain within the database limit.

This is an engineering control only. DPDP/clinical/ABDM consent classification, notice, retention, legal-evidence duration, and counsel approval remain open; these controls do not make a legal-compliance claim.

### Current-query replay qualification invariant

A production Textract query-text change requires controlled synthetic
qualification, an explicit query-set version, and replay evidence bound to the
exact current alias/text registry. Historical provider responses must fail
closed rather than being scored as evidence for a changed query.

The 2026-08-06 controlled evidence covered 15 synthetic documents, 15
successful AnalyzeDocument responses, 0 failures, 0 sanitization failures, 2
expected diagnosis cases preserved, and 2 baseline unexpected answers reduced
to 0 by both variants. The shorter qualified variant was selected
deterministically. An authorized 15-document synthetic current-query capture
then completed with 15 successful AnalyzeDocument calls, zero provider
failures, zero retries, 15 sanitized fixtures whose registries all match, and
live/offline replay equivalence. The unchanged identity-mismatch gate still
fails, so the benchmark remains unqualified. No real patient data, clinical
validation, hospital-readiness, or production-accuracy claim is supported;
AUTO_COMMIT remains disabled and historical `pilot-v1-baseline` fixtures are
available through Git history.

### Patient identity authority and document corroboration invariant

Nexa Care uses `AUTHORITATIVE_CONTEXT_WITH_DOCUMENT_CORROBORATION`:

- OCR never changes patient ownership.
- OCR identity never creates an authoritative account binding.
- Authenticated and authorized workflow context remains authoritative for
  patient ownership.
- Document identity is corroborating evidence only.
- An unresolved document identity discrepancy blocks automatic clinical
  commit.
- No normalization, fuzzy comparison, or source precedence may suppress a
  material identity discrepancy.
- Cross-tenant identity evidence never influences patient binding.
- Consent and authorization remain independently mandatory.
- Identity decisions are auditable without recording raw identity values.
- Runtime `AUTO_COMMIT` remains disabled.

Runtime pipeline integration now assesses document identity only as
corroborating evidence while preserving the authoritative server patient,
tenant, document, provider, and consent bindings. OCR never rebinds patient
ownership. Discrepancy or conflict adds `IDENTITY_MISMATCH`; unavailable
canonical corroboration adds `IDENTITY_UNAVAILABLE`. The existing decision
engine routes affected clinical candidates to `QUARANTINE`, where their values
and source text remain encrypted. Ordinary job status suppresses those
candidate values, ordinary `SOURCE_ONLY` adjudication rejects the route or
document, and clinical commit rejects the quarantined job. A discrepant
document with zero clinical candidates also remains quarantined.

`ExtractedIdentityMismatch` is no longer the active runtime disposition for
newly processed document identity discrepancies. Historical
`identity_mismatch` status compatibility may remain at API or UI boundaries.
Identity-specific quarantine review, manual identity resolution or
reclassification, verified ABHA linkage, verified hospital MRN integration,
production hospital qualification, and live deployment qualification remain
deferred. This runtime disposition does not qualify the historical OCR
benchmark.

## 4. Prohibited patterns and safe alternatives

### Phase 1B.2 patient discovery invariants

The public Nexa patient identifier is an opaque, non-secret identifier and is
not an authorization credential. Provider discovery accepts only an exact
public identifier, requires an authenticated clinician and trusted hospital
context, and returns no patient UUID or PII. Discovery produces only a
short-lived, single-use Redis capability bound to provider, hospital, session,
and canonical patient. Routine consent requests must consume that capability;
clients cannot select a patient UUID. Phone, name, QR, MRN, external-identifier,
fuzzy, and broad-directory discovery are not authorized in Phase 1B.2.
The legacy direct routine issuers (`/api/v2/consent/grant` and
`/api/v2/consent/routine/issue`) are permanently retired and must return a
stable retirement response without issuing a capability. Discovery success is
audited before its staged handle is disclosed; audit failure revokes the staged
handle. The public-ID migration is forward-only once applied: issued aliases
and the migration revision must remain intact, with corrective changes made by
a later forward migration.

```python
# PROHIBITED: secret in URL
consent_token = request.query_params["consent_token"]
# SAFE: resolve workflow_id to a memory-only grant, then use the canonical header.
```

```python
# PROHIBITED: client-selected audit partition
chain_partition = payload.chain_partition
# SAFE: AuditContext.for_tenant(...) or for_hospital(...) from authenticated state.
```

```python
# PROHIBITED: missing trusted context
await append_audit_log(audit_context=None, ...)
# SAFE: pass an explicit trusted AuditContext; fail if it cannot be derived.
```

```python
# PROHIBITED: sensitive exception serialization
except Exception as exc:
    logger.exception(exc)
# SAFE: log a stable error code and safe trace identifier; preserve details only in an approved secure sink.
```

```python
# PROHIBITED: fabricated medicine
if document_ai_unavailable:
    return fake_clinical_values()
# SAFE: fail terminally or route the source to manual review.
```

```python
# PROHIBITED: unrecoverable worker claim
status = "processing"  # without lease/reclaim
# SAFE: atomically claim with worker_id and lease_expires_at; reclaim expired leases.
```

```python
# PROHIBITED: non-durable idempotency
last_idempotency_key = key
# SAFE: durable unique scope plus canonical request hash and stored result.
```

Also prohibited: client-selected tenant/patient scope, unbounded break-glass access, localStorage capabilities, raw patient/clinical analytics, production mocks, migration stamping around failures, and tests altered to hide a runtime defect.

## 5. Security test gates

Run from the repository root:

```powershell
.\venv\Scripts\python.exe -m ruff check app tests
.\venv\Scripts\python.exe -m ruff format --check app tests
.\venv\Scripts\python.exe -m compileall -q app scripts tests alembic
.\venv\Scripts\python.exe -m pytest -q
.\venv\Scripts\python.exe -m pytest -m postgres -q  # real disposable PostgreSQL required
.\venv\Scripts\python.exe -m pytest -m redis -q     # real disposable Redis required
.\venv\Scripts\python.exe -m alembic heads
cmd /c yarn --cwd nexa-client test:app
cmd /c yarn --cwd nexa-client verify-next-build
git diff --check
```

Fresh and previous-head migration tests require explicitly disposable PostgreSQL databases and must validate both `upgrade head` from empty and upgrade from the prior deployed head. Never run destructive migration tests against an ambiguous URL.

Static review:

```powershell
rg -n "consent_token|consentToken|access_token|signed_url" app nexa-client tests
rg -n "query_params.*token|chain_partition\s*=.*payload|audit_context=None" app tests
rg -n "logger\.exception|exc_info=True" app tests
```

Search hits require review; their existence is not automatically a defect. A green mock suite is not PostgreSQL, Redis, KMS, object-storage, or device proof.

### Provider object recovery audit visibility (25 December 2026)

`PROVIDER_OBJECT_RECOVERY` records an internal storage operation under
SEC-006, SEC-007, SEC-013 and SEC-021. Use a trusted audit scope and a
stable idempotency key per recovery transition. Keep patient content, raw
object keys, signed URLs and credentials out of the event. Registration
grants no authority to delete objects or change retention.

Even a successful recovery is excluded from patient access history before
pagination and before provider identity lookup. A separate successful
provider read must remain visible under the existing transparency rules.
Keep the event in `tests/test_audit_event_coverage.py`. Check both the API
filter in `tests/test_access_history.py` and the scoped ledger, replay and
one-entry page in `tests/integration/test_runtime_postgres.py` when changing
recovery or access history.

## 6. How to add or update a security finding

1. Assign the next `SEC-###`.
2. Record the exploit or failure mode and affected assets.
3. Define a testable corrected invariant and prohibited regression.
4. Add an adversarial regression test.
5. Identify the production enforcement point.
6. Add an architecture/static guard where practical.
7. Record real-infrastructure/device validation separately.
8. Close only when enforcement and required evidence exist; mock coverage alone cannot close an infrastructure finding.
9. Update ownership, status, last-verified date, cross-references, and the repository completion report.

## Update procedure

Review this register every 90 days and whenever a security defect, invariant, enforcement point, dependency, migration, or validation requirement changes. Reinspect implementation and adversarial tests, update status only from current evidence, record infrastructure/device evidence separately, obtain the named security owner’s review, and update related regulatory or constitutional controls in the same patch. Never retire a finding merely because its original test was removed.

[Repository agent contract](../../AGENTS.md) · [India regulatory baseline](INDIA_REGULATORY_BASELINE.md) · [Engineering constitution](NEXA_CARE_ENGINEERING_CONSTITUTION.md)


## SEC-053 — Engineering GPT gateway repository boundary

- Status: IMPLEMENTED locally; live GitHub, hosting and GPT qualification NOT_RUN.
  Proposed register addition; security-owner review pending. Not a closed finding.
- Owner: repository owner; deployment/security operator to be assigned before activation.
- Last local verification: 2026-09-10. Scope: tools/orchestrator_gateway only.
- Failure mode/assets: a model-facing repository API could expose credentials or
  health data, rewrite its own controls, mutate stale commits, repeat an uncertain
  write, or merge without valid provider enforcement.
- Corrected invariant: one server-owned repository, authenticated bounded typed
  operations, allowlisted text paths and orchestrator/ branches, immutable read
  pagination, expected head/blob/base checks, durable write intent and metadata-only
  results. Sensitive content heuristics supplement a secret-free/patient-free
  engineering repository; they are not a complete DLP claim.
- Prohibited regression: arbitrary GitHub/shell/SQL/URL proxies, patient/clinical
  credentials in this runtime, self/CI/governance writes, automatic replay of an
  uncertain mutation, unqualified merge enablement, bypassing native protection,
  or claiming mocked evidence as live provider qualification.
- Enforcement: gateway/policy.py, models.py, api.py, journal.py and service.py under
  tools/orchestrator_gateway. Production enforcement is pending deployment.
- Adversarial coverage: tests/gateway_suite.py covers missing/bad authentication,
  path/branch bypasses, nonregular files, whole-file scanning before pagination,
  stale write/merge preconditions, check provenance, stale reviews/unresolved
  threads, journal outages and uncertain replay, redirect rejection, upstream
  response bounds, and exact 13-operation schema with body retry identifiers.
- Remaining gate: live no-bypass branch-protection/ruleset semantics, GitHub App
  installation permissions, host/TLS/secrets/journal operations, dependency and
  container review, and real GPT import/authentication. Merge remains disabled.
  PR metadata head checks are preflight-only and require a post-update read.
- Clinical/regulatory scope: no clinical runtime, schema migration, patient data,
  consent, identity, erasure, extraction or emergency-access behavior changes.
  No existing rule is weakened; this adds a scoped engineering boundary record.
- Cross-references: [decisions](../../tools/orchestrator_gateway/DECISIONS.md),
  [deployment and limitations](../../tools/orchestrator_gateway/README.md),
  [validation report](../../tools/orchestrator_gateway/VALIDATION.md).

## Allergy completeness and medication history (23 December 2026)

Apply SEC-002, SEC-005, SEC-015 and SEC-021 to both summary readers. Return all authorized allergy observations, including repeated labels. A missing category, an unavailable read and an empty record have different meanings. None establishes absence of allergies.

The legacy medication table records history without current-use evidence. Preserve historical records for authorized routine readers and mark use unknown. Never infer active use from a date, source or review flag. An active-only emergency category cannot substitute history. Require explicit clinical review before enabling any future current-use source or real-patient rollout.

Validate cross-patient isolation, boundary counts above 10 and 20, empty history, older client payloads and category-restricted emergency reads on synthetic data. This correction changes no consent grants or prescribing authority.

## SEC-054 — Provider object recovery and OCR dispatch integrity

**Status and ownership.** Local implementation under review as of 2026-12-25.
Nexa Care engineering leadership owns this control. N2 implemented the provider
changes. Independent review, security-owner review and live validation remain
pending. This finding remains open.

A lost write, commit or delete acknowledgement can strand encrypted sources or
cause deletion of accepted evidence. Repeating an uncertain OCR submission can
process the same source twice. A recovery record associated with a patient can
expose operational activity as clinical access.

- Reserve a server-generated write identity and ciphertext digest before archive
  upload. Persist the exact generation before cleanup. Require an exact match
  to the locked receipt’s canonical identifiers and pending state. Exclude
  concurrent acceptance, check document and job references, retention, holds and
  erasure, and verify storage identity and content. Keep uncertain objects. Never
  delete by key alone or infer ownership from a prefix. Immediate rollback cleanup
  requires a confirmed write and the same checks. Background recovery waits one
  hour for archive receipts and 15 minutes for eligible terminal staging attempts.
  Support dry runs and rotate blocked entries in bounded cleanup batches.
- Record `PROVIDER_OBJECT_RECOVERY` only in the operational pipeline audit chain.
  Use the persisted, server-authenticated hospital as tenant and hospital, a
  system actor, an opaque non-patient target and a fixed operation/action pair.
  Exclude patient identifiers, clinical data, filenames, storage locations,
  secrets and OCR content. Never project recovery into patient access history.
  Before physical deletion, independently commit a
  `PROVIDER_OBJECT_RECOVERY_REQUESTED` outbox entry with status `STARTED`.
  Apply the same trusted scope, opaque target, minimum metadata and internal-only
  visibility to this request. It records intent and makes no claim of deletion.
  Verify and lock the committed request and the transactional completion entry
  before deleting. Missing, conflicting or dead-lettered evidence blocks cleanup.
  Only commit `PROVIDER_OBJECT_RECOVERY` success with the receipt transition.
  A retry must converge on one event of each kind per receipt and action,
  including after a lost delete, database or ledger acknowledgement.
- Persist dispatch identity before remote OCR. Quarantine ambiguous synchronous
  outcomes for reconciliation. Never restart them on lease expiry. For optional
  asynchronous processing, reuse the bound token and source within the permitted
  window. A missing or invalid start acknowledgement cannot establish rejection.
  Keep the staged version until reconciliation resolves the remote outcome or
  places it on hold for manual review. Fence polling, retrieval and handoff to the
  owning parent. Recheck source integrity, current authority, consent, erasure
  and lease ownership at protected operations. Keep asynchronous multipage OCR
  off by default and clinical auto-commit disabled.

**Round 1 acceptance criteria, 25 December 2026.** These are review gates.
The new storage and reconciliation changes require independent verification.

- Bind a delete to the exact owned generation. A changed generation, unresolved
  hold, unknown retention state or failed precondition leaves the object alone.
  Expiry alone grants no deletion authority. A missing acknowledgement requires
  a fresh check of that generation before reporting completion. Test the native
  Windows path as well as versioned S3 and conditional Azure operations.
- Persist the dispatch binding before external synchronous OCR. Bind the
  tenant, case or job, source, provider and attempt without storing source
  bytes, OCR text, credentials or raw provider evidence in the dispatch ledger.
  Leave legacy cases with incomplete bindings in quarantine. A timeout,
  elapsed lease or expired idempotency record never proves non-submission.
- Recheck clinical review authority, request scope, live consent, erasure and
  record ownership before returning a decision, including on idempotent replay.
  Bind the decision to the reviewing actor, exact attempt and current version.
  Require independently confirmed provider evidence. Persist one decision and
  its scoped audit atomically. Both confirmed outcomes remain quarantined.
  Reconciliation cannot authorize a new submission or clinical publication.
- Separate the review deadline, retry window and storage retention schedule.
  Review dispatch records alongside erasure, legal holds and backup recovery.
  A missing or expired binding must leave processing blocked. Do not introduce
  an automatic purge or indefinite retention policy through this change.
  Before rollout document the minimum retained fields, approved retention
  schedule, erasure treatment and evidence of safe expiry and restore.

**Blocked dispatch recovery (PR #120).** A rolled-back claim cannot count as
progress. The worker advances past its creation time and job ID in the existing
queue order, allowing other eligible rows to proceed. After a 60-second
cooldown, return to the oldest due row on progress or at the end of the scan.
The cursor is per worker and may reset on restart. It confers no authority.
Never renew the lease, modify the original dispatch binding, retry OCR or
bypass the audit requirement to resolve a conflict. Verify a persistent
dead letter, a second due job and subsequent audit repair in
`tests/integration/test_provider_ocr_reconciliation.py`.

**Replay and retention evidence.** Both `failure_quarantine.py` and
`provider_ocr_reconciliation.py` must check current scope, consent, erasure and
original reviewer before returning a previous decision. Verify the matching
outbox event, including the chain partition and full payload, on decision and
replay. An ignored insert conflict cannot establish a durable audit.
For an unconfirmed start retain the dispatch fence if the failure audit cannot
be verified. A dispatch past its explicit expiry must not produce a review
handle or authorize a decision or replay. Neither absence nor expiry permits
another submission. See the [dispatch retention review](../runbooks/PROVIDER_RETENTION_AND_SYNC_OCR.md)
and `tests/integration/test_failure_quarantine_replay.py`,
`tests/integration/test_provider_ocr_reconciliation.py` and
`tests/test_quarantine_audit_integrity.py`.

**Independent review against #116 and #119, 25 December 2026.**
The comparison from `7c541d4` to `bc3ca48` includes `7d82bcf`. A synthetic
revoked grant reproduced the old early return on the latter commit. The
corrected route denied the same replay before returning the stored decision.
Use the following regression gates for the combined candidate.

| Controls | Boundary and evidence |
| --- | --- |
| SEC-002, SEC-017, SEC-023, SEC-041, REG-C01 | The authenticated hospital scopes the locked job and case. Refresh the reviewer session and affiliation after waits. Validate the original actor, current operation, patient, consent and erasure before returning metadata or an idempotency conflict. Exercise the real lock waits in `test_failure_quarantine_replay.py`. No contact mutation is in scope. |
| SEC-006, SEC-007, SEC-008, SEC-009, REG-C02 | Verify outbox contents, tenant partition and delivery state under lock. Check one disposition on replay. Verify both recovery event types stay outside patient history before pagination, and check predecessor links and tenant isolation in `test_runtime_postgres.py`. A staged row alone cannot prove delivery. |
| SEC-011, SEC-013, SEC-054, REG-C05 | Reject uncertain generations and holds. Bind Windows receipts to the open handle and check file identity again after closing it. Keep the archive directory private to the service. Use `test_provider_local_archive_roundtrip.py`, `test_provider_retention.py` and `test_provider_recovery.py`. Retain only scoped operational evidence. Restrict access to linkable dispatch metadata. |
| SEC-026, SEC-027, REG-C03 | A provider attestation cannot supply clinical content. Test a single remote invocation, lost acknowledgements, audit rollback and held terminal outcomes in `test_provider_ocr_reconciliation.py`. Exercise human publication and restarted worker readback in `test_document_processing_e2e_postgres_redis.py`. |

The Windows probe removed 97 of 100 unchanged ciphertexts on the published
revision and 100 of 100 after the local correction. Both kept all 100
replacements. This check uses synthetic files and does not certify atomic
unlink against an external writer. Offline SDK transports do not establish
live retention, version visibility or KMS destruction. Keep independent
provider confirmation, retention schedules, restored-copy handling, capacity
and live controls open for qualification. No regulatory status changes here.

**Enforcement and evidence.** See `app/services/provider_object_receipts.py`,
`provider_archive_recovery.py`, `textract_source_staging.py`, `provider_ingestion_worker.py`,
`pipeline_orchestrator.py` and `textract_async_runtime.py`. Adversarial tests in
`tests/integration/test_provider_recovery.py` and `test_provider_ingestion_reliability.py`
cover crashes, version changes, revoked access, competing workers, failed audits,
cleanup and replay. `tests/test_audit_event_coverage.py` registers the event.
PostgreSQL projection tests and `tests/test_access_history.py` protect the
clinical history boundary. Synthetic evidence does not qualify live storage,
OCR, erasure or retention controls.

This change adds no clinical permission, disclosure, retention policy or schema
migration. Related controls include SEC-002, SEC-006, SEC-008, SEC-009, SEC-011,
SEC-013, SEC-021, SEC-023, SEC-025–027, SEC-037–039, SEC-041 and
[REG-C01, REG-C02, REG-C03 and REG-C05](INDIA_REGULATORY_BASELINE.md).

## Clinician record-viewer truth-in-evidence follow-up (14 November 2026)

**Status:** Branch-level corrective implementation awaiting frontend CI, security/clinical review, and user-authorized merge. This implementation note is **not** a policy expansion or a claim of qualified physical/device or live clinical performance.

**Affected established safeguards:** SEC-002 (server-side clinical access scope), SEC-005 (separate emergency authorization), SEC-015 (no inferred clinical verification), SEC-020 (unqualified physical workflows), SEC-021 (truthful patient-facing presentation), and the Engineering Constitution's patient-control, provenance, and no-fabricated-clinical-data commitments.

**Problem and intended correction:** The clinician record viewer used legacy frontend scope names to decide whether to display authorized V3 allergies or fetch the timeline; an empty allergy list was represented as "No known allergies"; the documents panel displayed a hardcoded clinician-verified example; and patient record detail equated source-document presence with clinical verification. These are **UI trust/visibility defects**, not evidence that the server permitted access without consent.

**Non-regression conditions:** Preserve server-authoritative authorization and memory-only capability custody; V3 `clinical`/`full` read grants must display available permitted allergy/timeline data without broadening permissions; terminal 401/403 timeline failure must fail closed; transient timeline failures must not be shown as empty history; no clinical verification label without explicit evidence; source attachments must not be promoted to clinician-verified facts. Emergency grant categories, signed read access, and Treatment Session write limits remain unchanged.

**Change scope:** `nexa-client/packages/app/features/doctor/PatientRecordViewerScreen.tsx`, `nexa-client/packages/app/features/patient/PatientRecordDetailModal.tsx`, and their focused component tests. A patient-document inventory, clinician source drill-down, and clinical-grade summary remain **future work** and are not implied by hiding demo placeholders.

**Required validation:** Targeted Vitest tests for `clinical`/`full` scope, allergy unknown semantics, missing/failed timeline, revoked capability, and unverified source; complete frontend test/build in CI; explicit human clinical/safety review of displays and phrasing before real-patient pilot. Do not treat mere repository commit as test PASS.

**Change impact:** No backend/API/DB schema or migration; no consent scope, retention, data-storage, erasure, identity, AI extraction, audit, or emergency authority expansion. Existing security and regulatory rules are unchanged.

### Provider reference inventory, not source read (14 November 2026)

**Scope:** Draft P1A stacked on unmerged P0 clinician viewer branch. This is an
additional, bounded display of canonical document **metadata** already visible
in the routine clinical timeline. It is not a new `READ_DOCUMENTS` grant, a
source-file disclosure, a verified clinical fact, or emergency authorization.

**Affected invariants:** SEC-001/002 (memory-only bearer, server-owned patient,
provider and facility; scope), SEC-005 (emergency separate), SEC-011 (erasure),
SEC-013 (no PHI in logs/URLs), SEC-014/015 (retain source and no fabricated
verification), SEC-021 (truthful display), SEC-023 (original source has its own
authorization). Regulatory mapping: explicit purpose and minimum necessary
health-data disclosure, separate clinical/processing consent, identity trust,
patient erasure, and documented review; no assertion of legal compliance.

**Enforcement:** New `GET /api/v2/provider/records/documents` requires current
`RECORD_READ` clinical eligibility and `require_consent("clinical_summary")`
with `X-Patient-Id` supplied only as a nonauthoritative lookup header;
canonical patient and erasure status must be live. Only bounded,
patient-filtered DocumentReference metadata and confirmed patient-import
provenance are returned. All file content, original filename, raw storage key,
identity-review E1–E6 material, candidate values and any invented verification
state remain undisclosed. Document-opening remains disabled: V3 grants
`READ_CLINICAL_HISTORY`, not `READ_DOCUMENTS`. Existing consent-gated
patient record read auditing remains mandatory and fail-closed.

**Validation required:** route/dependency/erasure and pagination tests;
frontend tests for actual document rows, meaningful unknown provenance,
load-more and terminal revocation; no URL patient ID/bearer; full frontend CI,
backend CI, and human privacy/security/clinical review before pilot. Fake
records, silent treatment authority, ignored revocation and source-read
shortcuts are forbidden.

**Change impact:** New read-only provider metadata API and frontend inventory,
not an approval to expose source bytes; no new DB migration, prescription or
diagnosis write, key handling, retention change, emergency permission, or
security/regulatory policy weakening. A future original-file view requires
a separately versioned and signed authority decision with review and tests.

## Azure document-storage adapter foundation — 20 November 2026 (draft)

This is an explicit synthetic-only development candidate, not a cloud
cutover or clinical release. Applicable invariants are SEC-002 (server-owned
scope), SEC-011 (erasure), SEC-012 (key isolation), SEC-013 (privacy-safe
logging), SEC-014 (authentic source evidence), SEC-018 (no migration at
startup), SEC-019 (readiness), and SEC-023 (source authorization).
Regulatory baseline REG-001/003 and engineering commitments to patient
control, provenance, isolation, and truthful validation remain unchanged.
No new disclosure, consent, access, identity, clinical write, extraction,
audit or emergency authority is introduced.

The new Azure adapter uses a dedicated private container, managed identity
only, account/container/tenant/patient/object-bound AES-GCM AAD, opaque remote
blob names, non-overwriting ciphertext uploads and sanitized failures.
Local/development/test plus explicit synthetic opt-in is required; all
production-like and alpha environments are refused. No legacy source refs
are reinterpreted; no resource creation or automatic migration. Logical
deletion is not proof of irreversible cloud erasure. Existing AWS
key/backup recovery remains a distinct approval boundary. Offline tests
are not Azure runtime qualification; actual SDK/security review and isolated
cloud validation remain required. See
[Azure migration foundation](../runbooks/AZURE_MIGRATION_FOUNDATION.md).

### Azure Key Vault synthetic wrapping candidate (20 November 2026)

SEC-011/012/013/018/019: version-pinned dedicated shared RSA key via managed
identity, wrapped payload binds patient UUID, DEK version and key identifier;
durable row metadata validated before unwrapping; erasure registry rechecked
and no plaintext-DEK cache. Reject mixed histories, no legacy fallback, no
key lifecycle provisioning. Shared-key erasure is only access-blocked; no
production-like enablement. Existing local and AWS modes are unchanged.
Offline SDK doubles are not live key or destruction proof. REG-001/003 remain
subject to human privacy/security/legal review. No access/consent/identity/
clinical-write scope expansion. Same existing schema; no database migration.

### Azure Layout synthetic form extraction candidate (20 November 2026)

SEC-013/014/015/023: managed identity, dedicated endpoint, one bounded
synthetic page, no source URLs or raw provider errors; exact source spans,
closed labels, no identity inference, missing field confidence stays unknown,
and incomplete evidence preserves existing review/quarantine gates. No
clinically verified or auto-committed claims. No production activation or
reprocessing of identity quarantine. Provider benchmark and privacy/clinical
review outstanding; current consent and identity policy unchanged.

## Clinical read completion and erasure checks (25 December 2026)

SEC-002, SEC-005, SEC-006, SEC-011, SEC-013 and SEC-021 apply to retained
typed records as well as encrypted values. After existing authorization,
check the canonical patient reference in the erasure registry before
reading and again at response preparation. Registry errors block release.
A request to append a clinical record must also pass the entry check.
The document inventory must authorize the same patient header it queries.

A provider consent check records an attempt. Only a prepared read can
produce PATIENT_RECORD_READ_SUCCESS. Self reads remain excluded from
provider history. Policy checks and clinical writes have their own events.
Emergency and FHIR results require validated response models and durable
audit before return. Success describes preparation, never network delivery.
Erasure requests must not copy free-text reasons into the ledger. Missing
tombstone evidence cannot produce a successful completion audit.

Validate with synthetic signed consent, retained observations, a second
transaction blocking a read in progress, registry and audit failures and
real disposable PostgreSQL and Redis. No changes to retention, destruction
authority, emergency categories, consent grants, evidence disclosure or
deployment. A final check cannot revoke bytes already released. Deployment,
backup restore and cloud key destruction require independent qualification.

Confirm the access block before deleting patient-self source objects. A missing
or pending block requires operator action. Report cleanup and lifecycle state
separately. Destruction of a live key alone cannot establish historical backup
irrecoverability. The erasure API must leave that flag false without independent
evidence covering backups and restoration.

A clinician document inventory response of HTTP 410 is terminal, like 401 or
403. Clear prior rows, pagination state, the in-memory grant, summary and
timeline immediately, even when an older page fails. A transient 503 remains
retryable. Verify both paths with synthetic pagination in
`PatientRecordViewerScreen.test.tsx`.

## Local pooling and isolated restore qualification (25 December 2026)

For SEC-006, SEC-007 and SEC-054, reuse a local PostgreSQL session only after
transaction rollback and a successful session reset. Discard failed connections.
Exhaustion must never authorize deletion without an independent durable audit
request. Keep hosted pooling disabled pending separate capacity and isolation review.

Keep restored data disconnected from readers and workers until a trusted current
erasure registry and independently verified audit checkpoints are reconciled.
A consistent but older chain is insufficient. Missing evidence, restored patient
keys for blocked patients, and unverified history keep the restore on hold.
See the [synthetic drill](../runbooks/ROUND1_POOL_RESTORE.md) for scope and limits.

## Provider MFA shadow evaluation (#103, 25 December 2026)

SEC-017, SEC-041 and REG-C01/C02 require server-bound identity, replay
protection, audit integrity and separation from clinical authorization.
A failure observation may neither grant assurance nor deny care. Linkable
window keys stay out of logs. No account-wide enforcement is enabled.

After provider login MFA verification, require a durable
`PROVIDER_MFA_LOGIN_VERIFIED` event before staging an inactive, bounded
session. Require `PROVIDER_MFA_LOGIN_ACTIVATION_AUTHORIZED` before the atomic
activation of that exact session. Activation authorization is not evidence
that Redis activated the session or that the client received its credential.
Only return a bearer or cookie after acknowledged activation. A failed
completion audit leaves any residual provisional record unusable even if
best-effort cleanup fails. A lost activation acknowledgement can leave an
undisclosed but already-audited token until cleanup or expiry. This is still
not a cross-store atomic transaction. Login and step-up audit idempotency keys
must identify distinct server-generated attempts; client trace IDs are
correlation only. Consume the pending-login token atomically and exactly once,
including failed attempts. Match and consume the exact accepted TOTP step;
never substitute a second clock evaluation. Compare-and-update only an
unchanged live session without extending its TTL; never resurrect a revoked
or expired session. Generic IP-rotation warnings omit linkable provider IDs
and IP hashes. These corrections do not grant clinical authority.

The observer remains disconnected; a stalled observation has a bounded
synthetic wait and returns UNKNOWN without changing authentication.
Tests: `tests/test_provider_mfa_anomaly.py`, `tests/test_provider_mfa_anomaly_observer.py`,
`tests/test_auth_routes.py`, `tests/test_provider_mfa_action.py`,
`tests/test_provider_auth_service.py`, and disposable Redis lifecycle tests.
See the [rollout review](../runbooks/PROVIDER_MFA_SHADOW.md). This draft adds
no migration, live account-wide enforcement, or new recovery policy.
