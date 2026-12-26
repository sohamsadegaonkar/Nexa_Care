# Provider MFA shadow evaluation, 25 December 2026

[Issue #103](https://github.com/sohamsadegaonkar/Nexa_Care/issues/103)
requires a dedicated review and human security and privacy approval.
Keep the observer disconnected. There is no production switch. No new
account-wide lock, challenge, automatic recovery or clinical authority exists.

## What the local experiment measures

After a password-bound provider login or authenticated action step-up rejects
a verification, tests can count it in one window per server-resolved UUID.
IP, browser, claimed account and hospital are absent from the key. Existing
per-IP and composite throttles, one-use TOTP checks, session checks and
step-up audit checks remain authoritative. Invalid requests rejected before
verification, enrollment and credential changes are outside this experiment.
Rejected verifications can include replay-store failures, so the signal alone
cannot identify malicious activity.

Only the synthetic harness supplies a Redis client and a separate HMAC key.
Use an isolated store to avoid eviction or availability pressure on replay
and session state. The atomic counter expires from its first increment. The disabled synthetic observer also has a bounded, cooperative async wait (at most one second in the experiment) and does not retry a failed or timed-out observation. A
later failure or success cannot extend the window. A single crossing emits
a generic warning. Store errors produce a generic unknown signal. Neither
signal changes the response. The unit fixture uses three rejections in
60 seconds, and the Redis fixture uses five in 60 seconds. These are test
values only. No live threshold or cooldown has been selected.

## Release decisions and evidence still required

1. Run the Redis partition against a disposable isolated fixture. Verify
   concurrent increments, expiry, a second provider and replay independence.
   Evicting a shadow bucket loses its history. Evicting an authoritative
   used-step marker can allow a replay. Require no-eviction and failover
   evidence for the authoritative store or a durable replay design before
   rollout. Never infer replay safety from the shadow counter.
2. Exercise audit rejection and Redis failure with the provisional inactive
   session and separately audited, atomic activation. No token may reach a
   client before both audit receipts and acknowledged activation; a staged
   orphan cannot authorize. Lost activation acknowledgement can leave an
   undisclosed already-audited token; revoke when available, retain only safe
   diagnostics, and require operator detection and expiry evidence. Distinct
   server-generated audit operation keys prevent client trace reuse from
   substituting prior audit acceptance. Verify audit failure and recovery for
   downstream emergency access with N3.
3. Security and privacy owners must approve scope, key handling and rotation,
   observation duration, warning threshold and response. Review window-edge
   bursts, Redis timeouts, false positives and missed events. Keep generic
   logs separate from the trusted audit ledger.
4. With clinical operations, test urgent workflows and messages during
   outages. Verify an eligible user can sign in normally once existing limits
   expire using a fresh pending session and unused code. Before proposing a
   challenge or denial, specify a maximum non-extending cooldown and an
   independently verified recovery path. Never clear existing throttles,
   skip MFA or grant clinical access to recover an account.
5. Review the dedicated PR, including web and bearer login, new audit volume
   and rollback. If the experiment harms access or privacy, disconnect the
   observer and let buckets expire. Preserve the mandatory audit gates.


## Draft recovery and urgent-care continuity (not approved policy)

- Keep the current authoritative password, composite IP and one-use TOTP
  controls; use only the existing audited clinical capability gates. Never
  clear counters, skip MFA, or treat an observer result or login as clinical
  authorization. A rejected password-bound challenge is already single-use;
  the user starts a fresh password challenge and supplies a fresh unused code.
- Before choosing a live threshold, measure cross-client correlation, window
  boundary bursts, false positives, failure-rate and outage behavior under an
  independent, bounded synthetic test plan. Redis errors and suspected
  eviction are unknown observations. Separate shadow storage from replay
  and session storage; prove no-eviction capacity and failover/replay behavior.
- Any future cooldown must be non-extending, finite, and never permit an
  unauthenticated attacker to indefinitely lock a clinician. No numerical
  policy, challenge, live switch or automated lockout is approved. Define
  independent operator-verified recovery/credential rotation and revocation
  with durable audits; no recovery by clearing counters or bypassing MFA.
- For urgent care, show a stable unavailable/retry state without credentials
  or patient identifiers. Follow the hospital's approved downtime/emergency
  protocol outside the product when normal authentication cannot safely
  complete. Clinical, privacy and security owners must approve messages and
  recovery coverage; device and service-failure evidence remain required.
- Inherited separate review items: provider refresh rotation uses read then
  best-effort delete, provider-wide revocation is not fenced against issuance,
  and web/step-up admission limits need independent compatibility review.
  Keep separate from this MFA-only draft.
