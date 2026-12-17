<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Tasks: Admin Account Management

**Input**: [Specification](spec.md), [plan](plan.md), [research](research.md),
[data model](data-model.md), [HTTP/UI contract rev. 1](contracts/admin-accounts.md)
and [validation guide](quickstart.md) for [#232](https://github.com/tykeal/homeassistant-captive-portal/issues/232).

**How to execute**: Paths are repository-relative; create files named in
“add” tasks. For each Red task, run the focused pytest target with
`uv run --locked --project addon pytest -x -q <test-path>` before touching
its production behavior. For new modules, add only the importable skeleton
and callable signatures needed to run the test; use inert placeholders, not
working behavior. Record the expected assertion-level failure before adding
the behavior; fixture errors, import failures and skips do not count as Red.
Keep tests and the matching Green change in the same implementation commit;
rerun the tests and refactor only with them green. Existing behavior and
automated performance baselines should pass before changes, not be made
to fail artificially. The physical Omada baseline is governed by T002/T034.
Use disposable data, synthetic secrets and real admin-listener tests in
addition to unit tests. Do not exercise live installations or reproduce
exploits. `[P]` identifies disjoint work after its stated prerequisites.

## Phase 1: Setup

- [X] T001 Run the locked dev setup and baseline commands in `specs/017-admin-account-management/quickstart.md` against `addon/pyproject.toml` and `addon/uv.lock`; record results and the existing coverage threshold without modifying dependencies.
- [ ] T002 Record fresh/legacy SQLite and active-role reference behavior using `tests/integration/test_initial_admin_bootstrap.py`, `tests/integration/test_admin_grants_page.py` and `docs/permissions_matrix.md`. Record the automated voucher and 500-grant baselines using the shared [performance procedure](quickstart.md#performance-baseline-and-final-gate-t002-and-t034). Once the automated setup baseline passes, proceed in task order; only the physical Omada baseline may wait until T034. Use the fixed pre-implementation revision in the procedure for that measurement.

## Phase 2: Foundational — shared by all stories

**Goal**: Deliver migration, current principals, bounded credential
verification, transactional bootstrap/login and the guarded Accounts API
before introducing new UI.

- [ ] T003 [P] Red: Extend `tests/unit/persistence/test_database_migrations.py` for repeat startup of a pre-generation database. Assert generation defaults to 1 without altering IDs, versions, hashes, roles, status, historical duplicates or nullable/recorded history. Seed legacy failed login actors containing synthetic sentinels and an existing username, a successful row with a verified actor and session target ID, and an unrelated audit row. Assert failed actors become `unknown`, token-bearing target IDs are cleared, successful actors and both outcomes/timestamps are preserved, and unrelated rows are unchanged. T009 implements this exact cleanup.
- [ ] T004 [P] Red: Add `tests/unit/security/test_password_policy.py` for 15–128 Unicode code points, 512 UTF-8 bytes, exact spaces/case/Unicode, passphrases without composition rules, CR/LF/NUL and encoding rejection, common/contextual/known-compromised whole-value matching, and fail-closed missing/corrupt resource. Verify the built wheel includes the pinned digest resource and that checking candidates does not use a network service.
- [ ] T005 [P] Red: Add `tests/unit/security/test_admin_credential_limits.py` with fake monotonic time and controlled in-flight work: separate login/rotation budgets, 5 failed-or-in-flight per principal and 60 aggregate per minute per flow, fixed-size state, rounded-up retry delay and no cooldown extension. Verify release on success/error/cancellation, failure retention until expiry, and one shared worker cap of two Argon2 calls with bounded admission/wait.
- [ ] T006 [P] Red: Extend `tests/unit/security/test_session_middleware.py` and add `tests/integration/test_admin_principal.py` for UUID/generation/status eligibility, expiry, logout during resolution, no renewal on rejection, current roles and real-app request-state callers. Count zero session DB reads without a live store hit and one indexed read on a live hit; preserve authenticated active-role behavior for settings/UI and the `/grants` matrix without trusting claimed roles; keep the guest listener unchanged.
- [ ] T007 [P] Red: Add `tests/unit/persistence/test_account_audit_transaction.py` to prove an account write and staged audit either both commit or both roll back in file-backed SQLite. Inject staging/commit failure and verify no independent audit commit, no account change or success, and sanitized storage diagnostics; verify denial recording without account changes.
- [ ] T008 [P] Red: Extend `tests/integration/test_initial_admin_bootstrap.py` and `tests/integration/test_admin_auth_login_logout.py` for shared policy, valid retry, competing first-admin writes, existing-account setup refusal (even with no active admins), legacy verification, and monotonic successful-only UTC history. Assert uniform 401 shape and equivalent Argon2 verification work for admitted unknown, inactive and wrong-password attempts using verifier instrumentation, not timing comparisons. Verify budget refusal short-circuits hashing. In the real listener assert attributable, secret-free bootstrap/login audit (including malformed-input denials) that never echoes the submitted username, existing cookie/CSRF response, no-store, no cookie or timestamp when finalization/audit fails, and no unreturned live login session on observed cancellation.
- [ ] T009 [P] Green for T003: Add `session_generation` to `addon/src/captive_portal/models/admin_user.py` and implement the idempotent additive migration and targeted audit cleanup in `addon/src/captive_portal/persistence/schema_migrations.py` using startup from `addon/src/captive_portal/persistence/database.py`; do not backfill sessions or promote users.
- [ ] T010 [P] Green for T004: Add `addon/src/captive_portal/security/password_policy.py`, `addon/src/captive_portal/security/data/pwned-passwords-top-100k.bin` and `addon/src/captive_portal/security/data/README.md`. Package and verify them in `addon/pyproject.toml`; pin the official frequency-ranked top 100,000 public digests, with digest tie-breaker, count, checksum, date and source terms. Canonicalize only for whole-value blocklist matching; preserve exact Argon2 input; no plaintext corpus or runtime lookup.
- [ ] T011 [P] Green for T005: Add `addon/src/captive_portal/security/admin_credential_limits.py` and integrate bounded off-loop Argon2 in `addon/src/captive_portal/security/password_hashing.py`. Keep exact username matching using process-keyed buckets (same for known and unknown); key rotation by account UUID after CSRF; store no raw credentials, username or session ID. Keep budget separate from worker admission, and hold neither a writer lock nor the finalization gate while hashing.
- [ ] T012 [P] Green for T007: Add a no-commit audit append to `addon/src/captive_portal/services/audit_service.py` and `AuditLogRepository` in `addon/src/captive_portal/persistence/admin_repositories.py`; add a short worker-owned transaction in new `addon/src/captive_portal/services/admin_account_service.py`, following the SQLite pattern in `addon/src/captive_portal/persistence/database.py`. Acquire `BEGIN IMMEDIATE` before decisive reads, stage account and allowlisted audit on the same connection and commit once. After a rolled-back write, record a denial separately if possible; never blindly retry the mutation.
- [ ] T013 Green for T006 (after T009): Wire the admin engine in `addon/src/captive_portal/app.py` and current principal resolution, active-staff/current-admin guards and thread-safe store/finalization in `addon/src/captive_portal/security/session_middleware.py`, where the live store and existing `require_admin` dependency reside. Do short off-loop indexed lookups only on live hits and publish a hash-free principal only if the cookie remains eligible. Bind the `/grants` placeholder in `addon/src/captive_portal/app.py` to that principal, preserving its empty response and the matrix in `addon/src/captive_portal/security/rbac.py`. Preserve the existing active-staff permission rules of `/api/grants/` in `addon/src/captive_portal/api/routes/grants.py` and `/admin/grants/` in `addon/src/captive_portal/api/routes/grants_ui.py`.
- [ ] T014 Green for T008 (after T009–T013): Update `addon/src/captive_portal/api/routes/admin_auth.py`, `addon/src/captive_portal/persistence/admin_repositories.py` and `addon/src/captive_portal/services/admin_account_service.py`: bootstrap with the shared policy and atomic setup audit. For admitted logins use an equivalent bounded off-loop Argon2 verification path for unknown, inactive and wrong-password cases and return the same generic 401 shape; do not hash on budget refusal. Audit only stored identity or fixed unknown markers, never echo the submitted username. Recheck UUID/status/generation/exact stored hash under the writer and commit the later UTC timestamp plus login audit before publishing a cookie. Serialize final DB operation/store publication locally, handle cancellation without orphaning an unreturned login, and never apply new-password rules to legacy login. In `addon/src/captive_portal/app.py` scope fixed-detail validation/denial handling, including pre-handler parse errors, to bootstrap/login at this checkpoint; wire generic 429/503 behavior and integer `Retry-After`.
- [ ] T015 Red: Add `tests/contract/test_admin_accounts_contract.py` for sorted no-store GET with UTC `Z` or null, explicit roles on 201, strict nonempty PATCH (JSON boolean `active`; no nulls or unknown keys, including `password`/`username`), 204 empty DELETE, safe details and no private fields. Cover each role/status, valid/missing/malformed CSRF, authorized lookup before 404, fixed details and sanitized denial audit for pre-handler parse errors, and a password-bearing mixed edit with no partial changes (US1 scenario 4).
- [ ] T016 [P] Red: Extend `tests/integration/test_add_additional_admin.py` for duplicate identities and historical duplicate emails on unrelated edits, active-by-default, UTC login history, role enforcement without revoking a demoted staff user's session, and all-session fencing after deactivation/deletion. Replace the skipped strength test with active bootstrap/create parity cases using the same candidate table as T008: assert accepted candidates create active accounts and rejected candidates return fixed 422 details, leave no account, and emit a sanitized denial. Exercise reactivation, username recreation with a different UUID, self-deactivation cookie clearing with another active admin, and identical edits as audited no-ops.
- [ ] T017 [P] Red: Add `tests/integration/test_admin_account_concurrency.py` with real file-backed SQLite, distinct connections and synchronization barriers (no timing sleeps). Cover last-admin demote/deactivate/delete, combined edit final state, self-removal even with peers, inactive admins not counting, competing two-admin changes, concurrent duplicate create/edit, and actor role/status/credential/session changes between authorization and commit. Assert persisted state and allowed vs. denied audit outcomes, never zero active admins or a partial change.
- [ ] T018 [P] Red: Extend `tests/integration/test_audit_log_completeness.py` and `tests/unit/logging/test_audit_log_fields.py` for create, update, deactivate/reactivate, delete and denials. Verify timestamp/action/outcome, stable actor/target snapshots, old/new role and status, deletion attribution through retention, fixed reason codes, and absence of password/hash/session/CSRF/raw submissions and email-value metadata in persisted audit. Check captured logs, errors and DTOs for secret sentinels, including parse and authorization failures.
- [ ] T019 [P] Red: Add `tests/integration/test_admin_account_finalization.py` for SQLite busy, audit staging/commit failure, denial-audit failure and cancellation at CRUD finalization; assert safe unavailable response where applicable, no success or session revocation on rollback, and no old-generation access after a committed revocation even without cleanup.
- [ ] T020 Green for T015–T019: Replace all CRUD writers together in `addon/src/captive_portal/api/routes/admin_accounts.py`, `addon/src/captive_portal/persistence/admin_repositories.py` and `addon/src/captive_portal/services/admin_account_service.py`; reuse `addon/src/captive_portal/security/csrf.py`. Apply the shared new-password policy and bounded off-loop hashing to account creation, as at bootstrap. Extend the scoped fixed-detail parse/validation and denial-audit boundary in `addon/src/captive_portal/app.py` to Accounts routes. Recheck store membership/expiry and actor UUID/status/role/version/generation under the writer before target reads and decisions; validate uniqueness and proposed final role/status from locked rows, disallow self-removal and loss of the last active admin, stage attributable audit in the same transaction, and commit before generation-based revocation or cookie cleanup. Keep timestamps read-only except login and derive explicit response DTOs without private fields.
- [ ] T021 Checkpoint: Verify the guarded API, bootstrap/create password-policy parity, fresh setup, legacy login and non-account active-role baseline on the real admin listener using `tests/integration/test_initial_admin_bootstrap.py`, `tests/integration/test_add_additional_admin.py`, `tests/integration/test_admin_principal.py`, `tests/integration/test_admin_account_concurrency.py` and `tests/contract/test_admin_accounts_contract.py`; require green CI before rotation. Do not ship an intermediate state with unguarded legacy account writers.

The following Red/Green evidence is part of the named tasks, not deferred.
Use the [fixed limits and legacy rollout guidance](research.md#password-policy-and-worker-limits)
before writing the credential Reds.

| Red | Green |
|---|---|
| T005: Use controlled workers to assert two running calls, four waiting calls, generic `503` on a full queue or at the two-second wait deadline, and release on success, error and cancellation as specified. | T011: Implement these shared off-loop Argon2 limits independently of attempt budgets. |
| T008 (login/bootstrap), T015–T016 (create): Assert the inclusive 1 MiB preparse limit on the real admin app in ingress and standalone, with declared and streamed lengths. Verify generic `413`, no parser or Argon2 call for rejected bodies, and exact legacy login verification for admitted bodies. | T014, then T020: Apply the same limit in `addon/src/captive_portal/app.py` to these credential routes before body parsing in both modes. |
| T006: In `tests/integration/test_admin_auth_login_logout.py` and `tests/integration/test_admin_session_timeout.py`, hold the gate with a worker barrier and verify a separate loop task runs while each of the two logout handlers and each of the two timeout refresh callers waits. Verify deletion or timeout publication and expiry under the gate, with existing response behavior. No account writer is needed for this Red. | T013: Route both logout handlers (`addon/src/captive_portal/api/routes/admin_auth.py` and `addon/src/captive_portal/api/routes/admin_logout_ui.py`) and both async timeout refresh callers (`portal_config.py` and `portal_settings_ui.py` in the same directory) through nonblocking acquisition of the gate in `addon/src/captive_portal/security/session_middleware.py`. Preserve existing route behavior. |
| T019: In `tests/integration/test_admin_account_finalization.py`, use barriers and a fake clock to prove logout or expiry (including expiry by timeout refresh) before the final check prevents a CRUD commit, while an admitted commit finishes before competing logout or refresh. | T020: Use the T013 gate for CRUD finalization following the [DB-first lock order](data-model.md#live-session-sessionstore--sessiondata). |

## Phase 3: User Story 1 — Change my password (P1)

**Goal**: Every active staff role can rotate its own password through UI or API.
**Independent test**: For a seeded staff account and two live cookie jars,
rotate once, verify both old sessions and the old password are denied,
and verify fresh login with the new password. Invalid input or CSRF leaves
both sessions and the credential unchanged. Run the general-edit rejection
check as soon as the shared Accounts writer cutover is green.

- [ ] T022 [P] [US1] Red (after the T021 green CI gate): Add `tests/contract/test_admin_password_contract.py` for `POST /api/admin/auth/password` (active staff + matching CSRF, exactly two password fields, session-owned target, 204/no-store and cleared cookies). Assert fixed 401/403/409/422/429/503 behavior and no echo for malformed bodies, malformed CSRF, wrong/unchanged/disallowed passwords or budget refusal.
- [ ] T023 [P] [US1] Red: Add `tests/integration/test_admin_password_change.py` for all active roles, two sessions and an independent store, legacy verification, shared policy parity, shared per-account budget across sessions, unchanged login history, attributable credential-free audit and preserved sessions on rejection or audit failure. Use synchronized fixtures for verified-state changes (role/status/hash, logout, expiry) and login vs. rotation; assert no stale commit or usable old generation even if local cleanup is missed.
- [ ] T024 [P] [US1] Red: Add `tests/integration/test_admin_password_page.py` for conditional navigation, root-path links/assets/POST/redirect under ingress, standalone URLs, CSP and password-manager/paste behavior; local confirmation must not enter the JSON payload. Assert actionable fixed errors, secret field cleanup and a fresh-login redirect.
- [ ] T025 [US1] Green for T022–T023: Wire the self-service route in `addon/src/captive_portal/api/routes/admin_auth.py`, extend the scoped parse/denial boundary to it in `addon/src/captive_portal/app.py`, reuse `addon/src/captive_portal/security/csrf.py` and the shared credential limits, and implement rotation in `addon/src/captive_portal/services/admin_account_service.py`. Verify exact current value and hash the candidate off-loop, reuse the locked actor/session recheck and compare the verified hash, then increment version and generation in the same commit as `admin.password.change`. Finalize cleanup and cookie removal only after commit; rejections must not renew the session.
- [ ] T026 [US1] Green for T024: Add `addon/src/captive_portal/api/routes/admin_password_ui.py`, `addon/src/captive_portal/web/templates/admin/password.html`, `addon/src/captive_portal/web/templates/admin/account_nav.html` and `addon/src/captive_portal/web/themes/default/admin-password.js`; register in `addon/src/captive_portal/app.py`. Include shared navigation in `addon/src/captive_portal/web/templates/admin/dashboard.html`, `addon/src/captive_portal/web/templates/admin/grants_enhanced.html`, `addon/src/captive_portal/web/templates/admin/integrations.html`, `addon/src/captive_portal/web/templates/admin/omada_settings.html`, `addon/src/captive_portal/web/templates/admin/portal_settings.html` and `addon/src/captive_portal/web/templates/admin/vouchers.html`; render Change Password only for active staff and leave Accounts for T030. Prefix fetches/redirects/assets with root path and reuse existing layout and CSRF. Require green CI for the rotation checkpoint.

In T022–T023 (Red), apply the same 1 MiB preparse admission checks to
rotation under ingress and standalone, and verify exact admitted legacy
current passwords without new-password policy. In T023, apply the T019
ordering cases to rotation, and prove with a fake clock that rejections
leave last activity and the original idle deadline unchanged. In T025
(Green), implement those rotation guarantees using the T013 gate, DB-first
finalization and no idle renewal at request admission.

## Phase 4: Accounts checkpoint (US2 + US3)

### User Story 2 — Manage staff accounts (P1)

**Prerequisite**: Validate T026 (including the T024 page tests) with green
CI before starting either T027 or T028.

**Goal**: Admins can list, create, edit and offboard without direct requests.
**Independent test**: With two seeded admins, create a staff account with an
explicit role, observe Never recorded then latest successful UTC login,
edit email and role, deactivate (all existing sessions denied), reactivate
(only fresh login), cancel removal and then confirm it. Repeat Accounts
authorization with each non-admin role, while staff rotation still works.

- [ ] T027 [P] [US2] Red: Add `tests/integration/test_admin_accounts_page.py` for navigation/page guards, no retained account data on auth failures or self-demotion, explicit unselected role, UTC/Never recorded after UI and direct login, status controls, cancel/no request vs. confirmed removal, safe text rendering, no credential retention, and CSP plus ingress/standalone paths. Assert API use rather than duplicate form writers.
- [ ] T028 [P] [US2] Red: Extend `tests/integration/test_admin_login_csp_compliance.py` for shared policy guidance, safe retry, password-manager compatibility and preserved CSRF/login behavior.
- [ ] T029 [P] [US2] Green for T028: Update `addon/src/captive_portal/web/templates/admin/login.html` and `addon/src/captive_portal/web/themes/default/admin-login.js` to present creation policy only in setup and not truncate pasted values or apply it to login.
- [ ] T030 [P] [US2] Green for T027: Add `addon/src/captive_portal/api/routes/admin_accounts_ui.py`, `addon/src/captive_portal/web/templates/admin/accounts.html` and `addon/src/captive_portal/web/themes/default/admin-accounts.js`; register in `addon/src/captive_portal/app.py` and extend `addon/src/captive_portal/web/templates/admin/account_nav.html`. Use existing Accounts JSON/CSRF, prefix all URLs, display escaped values as text, handle local removal cancellation, and clear data on authorization loss. Present common creation policy without adding password to edits.

### User Story 3 — Keep the installation manageable (P1)

**Goal**: Preserve manageability under concurrent writes and upgrades; keep
security changes durably attributable without exposing credentials.
**Independent test**: On seeded file-backed SQLite with one active admin
and an inactive admin, refuse each last-admin transition. With two active
admins and separate connections, prove that competing transitions cannot
commit zero active admins. Inspect audit and retry fresh setup/legacy
login using the real admin factory.

- [ ] T031 [P] [US3] Expected-green verification: Add `tests/integration/test_admin_account_upgrade.py` as the end-to-end cross-check of T003/T008/T021: run real admin startup twice against legacy fixtures; verify identity/hash, roles, status, history/null history, targeted audit sanitation, no auto-promotion or setup reopening and existing-password login. Exercise prefixed ingress and standalone routing with the active-role baseline and separate guest app. Route any failure through the regression-first handling in T033.
- [ ] T032 [P] [US3] Review T017–T019 and T023 against `addon/src/captive_portal/services/admin_account_service.py` and `addon/src/captive_portal/security/session_middleware.py`: verify every writer locks before decisive reads and stages audit before commit, revocation is durable independent of cleanup, and login/rotation budgets and Argon2 limits are distinct. If a gap is found, add a failing regression before any production fix; rerun the targeted tests.
- [ ] T033 [US3] Review T031 against `addon/src/captive_portal/persistence/schema_migrations.py` and `addon/src/captive_portal/app.py`: confirm repeat startup is idempotent with no auto-promotion or forced reset and unchanged guest/active-staff permissions outside Accounts. Fix only with a failing regression first; rerun the real-app suite and get green CI.

Close the Accounts checkpoint only after T031–T033 and green CI; those
checks verify the existing writer/audit protections before final validation.

## Final Phase: Polish and cross-cutting validation

- [ ] T034 After T036 and green CI on the final revision, rerun the voucher and 500-grant checks from T002. Run the [physical Omada procedure](quickstart.md#performance-baseline-and-final-gate-t002-and-t034) on the final revision and, if not yet measured, the pinned baseline revision. Require green CI on each exact revision before measuring it manually. Block merge if either physical result is missing, any threshold is missed, or any result regresses. Verify live-hit lookup count in `tests/unit/security/test_session_middleware.py` and record Argon2 worker memory/latency.
- [ ] T035 [P] Validate generated OpenAPI against `specs/017-admin-account-management/contracts/admin-accounts.md` via `tests/contract/test_admin_accounts_contract.py` and `tests/contract/test_admin_password_contract.py`. Update `docs/admin_ui_walkthrough.md`, `docs/quickstart.md` and `RELEASE_NOTES.md` for explicit creation roles, allowed PATCH fields, bootstrap/creation policy, session revocation, and the legacy credential envelope and rollout/recovery guidance before release; do not change unrelated API contracts.
- [ ] T036 Run the locked ruff, mypy and pytest coverage commands in `specs/017-admin-account-management/quickstart.md`; get green CI via `.github/workflows/build-test.yaml` and `.github/workflows/type-check.yaml`. Review attempt budgets and worker bounds, authorization/CSRF, audit rollback and redaction, upgrade and concurrent last-admin evidence before approving the implementation.
- [ ] T037 After green CI, execute `specs/017-admin-account-management/quickstart.md` manual acceptance on fresh and upgraded Home Assistant ingress plus standalone; verify unchanged guest and per-active-role permissions. Record sanitized results showing at least 4/5 unassisted staff rotate and sign back in within two minutes and 4/5 admins discover Accounts, create and deactivate in under three minutes.

## Dependencies and parallel execution

```text
Setup → Foundation (T003–T008 Red → T009–T014 Green
                     → T015–T019 Red → T020 cutover → T021 green CI)
T021 green CI gate → US1 rotation API/UI (T022–T024 → T025/T026)
T026 validated with green CI → US2 page Reds (T027/T028) → US2 pages (T029/T030)
US1 + US2 → US3 verification (T031–T033) → Accounts checkpoint (green CI)
Accounts checkpoint → T035 → T036 green CI → T034/T037
```

- **US1**: Contract, rotation integration and UI Reds (T022–T024) use
  separate files. Land API changes before wiring shared app/navigation.
- **US2**: After T026 validation and green CI, Accounts and bootstrap
  browser Reds (T027/T028) may run in parallel. After both Reds, T029 and
  T030 edit separate UI files.
- **US3**: Upgrade integration (T031) and writer/session review (T032)
  are independent once US2 is green. T033 consumes the upgrade results.
  Before any new writer ships, run its shared writer Reds T017–T019.

## Acceptance and invariants

| Requirement | Evidence |
|---|---|
| US1 scenarios 1–3; FR-004, FR-005, FR-006 | T004, T022–T026: exact verification, consistent policy, CSRF, two-session revocation and failed-attempt stability. |
| US1 scenario 4; FR-004 | T015, T020: reject a password-bearing general edit in full. |
| US2 scenarios 1–2; FR-001, FR-002, FR-003, FR-009 | T008, T014–T016, T020, T027, T030: explicit role, UTC-only successful history and empty state. |
| US2 scenarios 3–6; FR-001, FR-002, FR-003, FR-007, FR-010 | T006, T013, T015–T016, T018–T020, T027, T030: lifecycle, current role/status, no stale session, confirmation and API/page guards. |
| US3 scenarios 1–2; FR-008 | T017, T020, T032: atomic final-state guard and no self-removal or lockout across competing connections. |
| US3 scenario 3; FR-010, SC-004 | T004, T007–T008, T014, T016, T018–T021, T023, T025: policy parity, rollback, attribution and no secrets. |
| US3 scenario 4; FR-011, SC-005 | T002–T003, T006, T008–T009, T013–T014, T028–T031, T033, T035, T037: migration, login/setup, ingress, compatibility and docs. |
| SC-001, SC-002 | T037: run both timed acceptance cohorts with the specified pass counts. |
| SC-003 | T006, T008, T015–T017, T019, T022–T023, T027, T031–T033: zero unauthorized changes or last-admin lockouts. |
| Credential limits and performance | T002, T005–T006, T011, T014, T023, T032, T034: budgets, off-loop bounded work, eligibility query cost and established latency targets. |

## Implementation strategy

Treat US1 as the MVP user flow, but retain the plan's safety-first release
order: foundation plus guarded Accounts API (including US1's edit rejection
and US3's writer invariants), then self-service rotation, then Accounts UI.
Do not release an intermediate state with unguarded account writers.
Each checkpoint needs the named automated evidence and green CI.
No administrator reset, recovery flow, new dependencies or settings,
guest changes, or work on #234.
