# Nexa Care Python dependency remediation checkpoint — 21 November 2026

**Source:** [security remediation branch](https://github.com/sohamsadegaonkar/Nexa_Care/tree/security/dependency-audit-foundation-20261121), branched from `main` `6f9959d8ad48804c3bfdac3501fb480f7e2f7708`. This is a source-and-CI *candidate*, **not a verified security clearance or release approval**.

## Prioritized security observations

The public repository pins an older parser/JWT/ASGI dependency set, including `pypdf==5.9.0`, `Pillow==12.3.0`, `PyJWT==2.10.1`, `cryptography==44.0.3` and `fastapi==0.105.0` (pulling an old Starlette). A user-supplied `pip-audit` report found numerous version-matched advisories; **its precise count and reachability have not yet been independently reproduced against the resolved CI install**. The high-priority attack surfaces are untrusted document parsing and patient-session JWT validation. Do not treat a vulnerability count as proof that every finding is exploitable, or a passing unit suite as evidence that the old versions are safe.

This first compatibility slice:
- Pins `python-multipart==0.0.32` instead of the unbounded `>=0.0.9`. This version predates the most recent release and must be checked with the old FastAPI multipart import path and upload endpoints on Python 3.12.
- Replaces **yanked** `alembic==1.15.0` with **non-yanked** `alembic==1.15.2` within the same minor line. Alembic migrations have **not** been run outside disposable CI.
- Moves `pytest==8.4.2` from production to `requirements_dev.txt`. `setuptools==70.2.0` and `wheel==0.47.0` are removed from runtime requirements but remain pinned in the existing `pyproject.toml` build-system section. No runtime app logic or database schema is changed.
- Adds an on-PR/manual-only `pip-audit==2.10.1` workflow with **resolved transitive dependency** scanning. It deliberately fails if any known advisories remain; the failure must not be waived, silently ignored, or interpreted as a runtime test failure. It prints only aggregate package/advisory counts and does not publish environment secrets or Python dependency source artifacts.

## Mandatory qualification before merging

1. Confirm the new Python 3.12 dependency resolver can install the production and dev requirements without yanked/cross-package conflicts.
2. Run backend lint and every unskipped unit + PostgreSQL + Redis partition (including actual PDF/image upload and FastAPI multipart form endpoints).
3. Run the new resolved-dependency audit. Freeze report ID, matched version, advisory, affected path, fix availability and reachable parser/JWT/HTTP entry points; resolve the **security gate** before release, preferably with tested, upgrade-bounded patches.
4. Upgrade `pypdf` and `Pillow` with adversarial document parser fixtures and exact source preservation/size limits; upgrade `PyJWT` with login, expiry, algorithm-confusion, refresh, replay and patient isolation tests; upgrade FastAPI+Starlette as one API compatibility slice with upload/form/error-status/schema/browser/MFA checks; upgrade `cryptography` with patient encryption, enrolled signatures and decrypt/erasure tests.
5. Evaluate provider-wide MFA anomaly ceiling (without easy third-party account lockouts) and legacy UUID break-glass default-off control in separate security changes and route/Redis/adversarial tests.
6. Split brittle Python TSX source-grep tests into frontend Vitest behavior checks without dropping visible ALPHA clinical-truth warnings; reconcile the `main` CI regression with the active integration branch.
7. Review privacy and release exposure before publication: repository visibility is **owner decision**; changing it can disrupt collaborators/forks/deployments. Existing publicly committed threat-model material must be assumed already disclosed, even if the repo becomes private. No repo visibility or sharing setting was changed.

## Ongoing work decisions

**Dependabot:** requires a recurring GitHub update schedule and has not been added, pending explicit owner approval. **CodeQL:** should be added as a separately reviewed PR CI check after baseline build/test compatibility is verified. No timed monitoring, production deployment, clinical/PHI data access, automatic migrations, repo visibility change, or branch cleanup was performed.

**Security/governance:** SEC-001/002/003/005/011/013/016/020/023 and REG-001/003, patient isolation, consent, cryptographic provenance, truthful clinical labels and E0 identity-evidence boundaries remain unchanged. No mutation of patient clinical data, consent/access, audit, identity, AI extraction, storage, erasure or emergency logic. Independent human security/privacy/clinical review and physical-device rehearsal remain HOLD.

## Automated advisory decline and pinned candidate status

A phased upgrade was committed on [draft PR #102](https://github.com/sohamsadegaonkar/Nexa_Care/pull/102) while keeping source upload/clinical authorization unchanged:
- `PyJWT 2.10.1 → 2.15.1` (patient and provider session compatibility tests required)
- `pypdf 5.9.0 → 7.1.1` (high-risk untrusted document parsing compatibility/adversarial tests required)
- `Pillow 12.3.0 → 13.0.0` (image imports and PDF rasterization compatibility/adversarial tests required)
- `cryptography 44.0.3 → 50.0.2` (patient-DEK encryption, JWT signing, P-256 signatures and erasure tests required)
- `python-multipart >=0.0.9 → 0.0.32`, `alembic 1.15.0 (yanked) → 1.15.2`; `pytest` moved out of production requirements; build-system setuptools/wheel unchanged.

**Actual pip-audit chronological evidence**, each against the resolved production dependency tree from the exact listed commit:
| Commit | Vulnerable packages | Matched advisories | Source |
| --- | ---: | ---: | --- |
| `eea849a` initial multipart/Alembic pin | 10 | 202 | [audit 44906119569](https://github.com/sohamsadegaonkar/Nexa_Care/actions/runs/44906119569) |
| `8b96809` + PyJWT | 9 | 180 | [audit 44906288768](https://github.com/sohamsadegaonkar/Nexa_Care/actions/runs/44906288768) |
| `9eeee72` + pypdf | 8 | 77 | [audit 44906341642](https://github.com/sohamsadegaonkar/Nexa_Care/actions/runs/44906341642) |
| `6565be3` + Pillow | 7 | 35 | [audit 44906443967](https://github.com/sohamsadegaonkar/Nexa_Care/actions/runs/44906443967) |
| `7d8879e` + cryptography | 6 | 25 | [audit 44906501601](https://github.com/sohamsadegaonkar/Nexa_Care/actions/runs/44906501601) |

These are **version-based advisory matches, not individual proven exploits**, and counts can vary by advisory database. The audit intentionally reports FAILURE until the resolved dependency tree is cleared. The workflow now emits limited, non-secret per-package name/version/advisory-count summaries for prioritization. No advisories are ignored or auto-fixed.

**CI evidence boundary:** On `9eeee72` the real PostgreSQL, Redis, ClamAV and Azure workflows passed; pure unit CI failed **the same four existing main UI source-grep assertions** (ReviewQueue/ReviewCockpit JSDoc and DocumentPreview count/ALPHA) unrelated to the dependency upgrades. Those failing checks must be fixed with visible clinical-truth behavior and/or properly migrated to Vitest, not silently discarded. Later P0 package revision test suites were still in progress at this documentation checkpoint; check each exact SHA before claiming compatibility. Full live Azure and physical Android evidence remain unavailable.

**Next remediation** is a separate FastAPI/Starlette version-compatibility slice and any remaining vulnerable transitive packages, with real request/form, clinician cookie/CSRF, consent and browser/one-time-source regression qualification. CodeQL is not yet enabled. Do not merge into `main` until runtime CI, advisory gate and human security reviewer gates are resolved.


## 21 November 2026 — ASGI dependency and adversarial regression continuation

**This section supersedes earlier pending/remaining-advisory status above; historical run results remain intact.** PR #102 is still **DRAFT / DO NOT MERGE**, and all evidence is from disposable synthetic CI, not production.

**Candidate versions** staged in `requirements.txt`:
- FastAPI `0.105.0 → 0.165.0` + explicit Starlette `1.10.0` + AnyIO `4.16.0` (jointly tested dependency chain).
- Redis Python client `4.5.1 → 5.3.1`; Flower `1.0.0 → 2.2.0`; python-dotenv `1.0.1 → 1.2.4`.
- Earlier pypdf `7.1.1`, Pillow `13.0.0`, PyJWT `2.15.1`, cryptography `50.0.2` remain candidates.

**Audit evidence:** [intermediate resolved audit 44908484378](https://github.com/sohamsadegaonkar/Nexa_Care/actions/runs/44908484378) reduced 25 advisory matches to **8 across 3 packages** after FastAPI/Starlette/AnyIO. [Follow-up audit 44908561724](https://github.com/sohamsadegaonkar/Nexa_Care/actions/runs/44908561724) **PASSED** after Redis/Flower/dotenv updates. [Post-new-test exact-head audit 44908671410](https://github.com/sohamsadegaonkar/Nexa_Care/actions/runs/44908671410) also **PASSED**. An audit PASS is not proof against unknown vulnerabilities nor evidence of actual endpoint compatibility.

**Focused new regression test:** `tests/security/test_asgi_upgrade_fail_closed.py` checks anonymous PDF/image multipart uploads cannot enter the pipeline; a forged provider session cookie with hostile Origin cannot upload; invalid bearer tokens are never echoed by a protected patient route; untrusted Host is denied before sensitive routing. Source-level clinical-truth regression was addressed with explicit ALPHA labels in `ReviewQueueScreen.tsx` and `ReviewCockpitScreen.tsx`, and a rendered count of actual extracted fields for the selected page in `DocumentPreview.tsx` plus a frontend behavior test. Do not interpret field counts as clinical verification.

**Full-suite qualification still mandatory on exact latest head** (not inferred from audit): `.github/workflows/ci.yml` Partition A lint/pure; Partition B PostgreSQL; Partition C PostgreSQL + Redis; `Frontend CI` Next/Vitest/native; `Clamd Integration`; `Azure Foundation Offline CI`; `CodeQL Security Analysis`. Run/verify existing route, cookie+CSRF, multipart, exception/status, bearer/patient JWT, malformed PDF/image, cryptographic erasure, signed-consent, revoke/replay, cross-patient and cross-hospital negative suites. Any regression requires a new SHA and complete requalification.

**Remaining separate threat-model tracks:**
- [#103 — provider-wide cross-IP MFA abuse ceiling](https://github.com/sohamsadegaonkar/Nexa_Care/issues/103): deny distributed guessing without creating permanent clinician lockout; check Redis outage and parallel writes.
- [#104 — legacy UUID break-glass default-off and discovered-handle migration](https://github.com/sohamsadegaonkar/Nexa_Care/issues/104): explicit emergency continuity, no patient ID oracle, multi-tenant isolation, audit and revocation.
Neither change is included in PR #102. No production flag, repository visibility, recurring Dependabot schedule, PR merge, live Azure, device testing, human sign-off or migration was changed.


## 21 November 2026 — FastAPI 0.137+ included-router migration

A real exact-commit GitHub CI run on the patched FastAPI `0.165.0` / Starlette `1.10.0` candidate [run 44908671418](https://github.com/sohamsadegaonkar/Nexa_Care/actions/runs/44908671418) exposed broad test failures caused by the upstream FastAPI `0.137.0` change from flattened `app.routes` to nested `_IncludedRouter`. Registration-contract tests incorrectly interpreted the internal router structure as missing API endpoints; both pure and PostgreSQL/Redis partitions were red. This is **not evidence the protected routes are absent at runtime** and must not be ignored: verify the actual effective route inventory and HTTP authorization behavior.

A disposable fallback check against FastAPI `0.128.2` / Starlette `0.50.0` restored the legacy route structure but [audit 44908972083](https://github.com/sohamsadegaonkar/Nexa_Care/actions/runs/44908972083) **FAILED with 10 matched Starlette advisories**. That candidate was immediately rejected. Production requirements on PR #102 are **restored to FastAPI `0.165.0`, Starlette `1.10.0`, AnyIO `4.16.0`**, preserving the earlier zero-match audit path.

**Test migration:** Added `tests/registered_routes.py`, a *read-only test helper* that iterates runtime effective candidates across nested routers without changing application routing, security decisions, routes or dependencies. Migrated the identified route-inventory / patient external records / consent / provider trust tests to inspect this effective registration instead of relying on `app.routes` storage internals. Added `tests/test_registered_routes_contract.py` to assert that nested prefix, GET method, endpoint identity and authorization dependency are observed without mutating the router. No CI test was disabled or security assertion intentionally weakened.

**Remaining gate:** All partitions, no-skip checks, real PostgreSQL/Redis, frontend/native, ClamAV, Azure offline, CodeQL and resolved advisory scan must pass at the *latest* test-migration SHA before describing this new pair as compatible. In particular, real request/response CSRF/session, multipart, consent, cross-tenant, PDF/image parse, JWT, encrypted source and revocation tests must remain green. The separate MFA [#103](https://github.com/sohamsadegaonkar/Nexa_Care/issues/103) and legacy break-glass [#104](https://github.com/sohamsadegaonkar/Nexa_Care/issues/104) threat models remain unresolved and not merged. Human security/privacy and clinical review remain HOLD.

## 27 December 2026 — fresh main-based candidate (N4)

This record supersedes the historical audit counts for current main, not the
historical result itself. Main `c7ac7eede8b80f595edc168aadd65cf13a27e603` and
old PR #102 `e92870152bffb5bb2ae5c3371cf1fadf9f28e59c` were independently
read back. The old final audit (job 136863203291) passed on its November
merge checkout, not today's dependency graph.

The independent disposable Python 3.12.16 environment resolved the production
and development requirements and scanned all installed packages with pip-audit
2.10.1. Baseline: 87 packages, 13 affected, 215 raw rows, 154 distinct
package/advisory identifiers (duplicates are not additional exploits).
Refreshed candidate: 86 packages, one affected package, one advisory.
Dependency consistency check passed. Build tools separately scanned at
setuptools 84.1.0, wheel 0.47.0 and packaging 26.4: no known advisories
returned. The container image and separately installed optional components
are not covered by that environment scan.

**HOLD**: Pillow 13.0.0 still matches CVE-2026-137940 (moderate; patched
release unavailable). See https://github.com/advisories/GHSA-rr9w-vmjp-9cg9
and merged upstream https://github.com/python-pillow/Pillow/pull/10641.
No reachable application use of the affected ImageMath operation was
established from source; that is not a waiver or proof of non-exposure.
Do not ignore or suppress the finding. Wait for the published fixed version
or a separately reviewed and approved backport/release policy decision.

The candidate preserves current main's four divergent pipeline UI files.
The newer FastAPI nested route inventory regression preserves the underlying
RecordReadRoute and protected-route cardinality assertions. Pure regression
on the candidate: 4,671 passed, 632 deselected (PostgreSQL/Redis marks),
zero failed/skipped; disposable Redis 7.4.12 runtime subset: five passed,
zero failed/skipped. These are synthetic cloud-computer tests, not a new
GitHub CI result. No PostgreSQL partition, external providers, hosted
runtime, or physical devices were tested. Ruff passed. Frontend inventory
and upgrades are a separate draft and require exact web/native checks.
Optional Azure dependencies, orchestrator gateway and image SBOM/scan
remain separate gates. No migration or security policy relaxation.

The proposed CI dependency audit matrix independently covers runtime,
runtime plus development requirements, and the exact pyproject build-system
pins; fail-fast is off so every scope exposes its own result, and strict
collection failure is red. No advisory is ignored. CodeQL is a separate
static-analysis workflow; publication and any resulting repository security
events require owner authorization, and no fresh CodeQL run is claimed.

Final local follow-up used checksum-verified PostgreSQL 16.16 and Redis
7.4.12 in a separate loopback-only disposable cluster. Fresh-to-head
migration and 37 selected runtime, provider contact/MFA audit and provider
trust step-up integration checks passed (no failures or skips). The full
PostgreSQL/Redis CI partitions, hosted environment, native tests and
CodeQL still require separately authorized exact-head checks.
