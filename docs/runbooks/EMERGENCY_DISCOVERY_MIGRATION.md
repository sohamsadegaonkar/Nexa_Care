# Emergency discovery cutover · 25 December 2026

[Issue #104](https://github.com/sohamsadegaonkar/Nexa_Care/issues/104) is a local candidate. Do not deploy until the owner, security, clinical and privacy reviewers approve the emergency fallback and evidence below.

## Contract

Authenticated clinical admission remains mandatory. The deprecated direct endpoint returns HTTP 403 with `BREAK_GLASS_DISCOVERY_REQUIRED` after admission. It accepts no patient input, consumes no discovery handle, queues no notification and mints no token. Authentication and clinical eligibility can reject earlier. No environment flag, special header or client role can enable issuance. No schema migration or grant invalidation is required.

Use exact discovery or NFC, then submit the handle, reason and justification to `POST /api/v2/consent/break-glass/discovered/issue`. Use only the patient resolved by the server. The existing clinical path enforces recent MFA and scope checks and records the emergency grant. Keep the token in memory. Do not log entered identifiers, handles, justification, record data or tokens. Use aggregate counts by route and outcome only.

## Migration order

1. Inventory external integrations and supported client versions. Replace `requestBreakGlassConsent`, `issueBreakGlassV1` and `breakGlassIssue` with the clinician discovery flow before deploying the denial. Do not silently translate UUIDs into discovery requests.
2. Verify the existing discovery backend and ship compatible clients first. The old web entry points open `/doctor/emergency-access`. Expo has no equivalent clinician viewer route. It directs staff to the clinician web portal without moving identity or session data. Demonstrate the portal and the facility downtime procedure with clinical staff on every supported shift. Block rollout if native-only facilities lack a tested alternative.
3. On disposable PostgreSQL and Redis with synthetic tenants, validate spoofed roles, wrong facility, stale and concurrent handle claims, expired MFA, rate limits, session changes and cross-purpose use. Confirm the required emergency purpose and request binding at creation and redemption. The existing shared discovery handle is session-bound. A literal emergency purpose on the issuer alone does not establish purpose binding at creation.
4. Exercise audit failure before and after minting, revoke-before-use, expiry, replay and original document denial. Require zero usable grants after an audit failure and an auditable authorized success. Confirm that denied direct requests cannot expose patient existence. Review the results independently.
5. After sign-off, deploy the backend denial only when clients have migrated. Check aggregate denied-direct requests and discovered grants, emergency notification, audit and revocation outcomes. Stop on unexpected denial, data exposure, missing audit or delayed care.

## Rollback

Before cutover, halt deployment if any gate fails. After cutover, keep the direct route denied. Restore only a known discovery-compatible client or backend that preserves the denial. If no such build is available, maintain the approved emergency downtime workflow and escalate to the clinical lead and security owner. Never restore a UUID-capable issuer or bypass discovery, MFA or audit. Verify existing grants still expire and revoke normally.
