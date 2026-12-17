<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Tasks: Guest Omada Configuration Reload

**Inputs**: [Plan](plan.md), [specification](spec.md), [model](data-model.md),
[research](research.md), [browser contract](contracts/portal-and-settings.md)
and [validation guide](quickstart.md). Paths below are repository-relative.

**TDD**: Run each Red group against the pre-change behavior and verify that
the new assertions fail for the intended reason; then implement and refactor.
Use deterministic clocks, events and barriers rather than sleeps. At each
checkpoint, run the focused group and the full automated gates in T038.
Manual checks follow green CI only.

**Scope**: No new endpoint, dependency, grant repair, voucher-use recovery,
or `support/v0.4` backport. The separate programmatic booking record route
is a regression boundary, not a feature target.

## Phase 1: Setup

- [X] T001 Sync the locked development environment with `uv sync --locked --project addon --all-extras` using `addon/pyproject.toml` and `addon/uv.lock`; run the baseline commands in `specs/016-guest-omada-config-reload/quickstart.md` and record results before changing code.
- [X] T002 Create `tests/integration/omada_reload_harness.py` with deterministic timers, per-listener/per-revision controller fakes, a temporary file-backed SQLite DB, and controllable probe, dispatch and completion barriers; use separate settings, state, engines and sessions with both real app lifespans.

## Phase 2: Foundational — Atomic Settings and Private Evidence

### Red

- [X] T003 [P] In `tests/unit/persistence/test_migrate_omada_reload.py`, fail on missing revision/intent/status schema, incorrect unset versus partial upgrade backfill, or non-idempotent simultaneous initialization through independent engines; preserve encrypted credentials and preexisting grants and voucher values.
- [X] T004 [P] In `tests/integration/test_omada_config_lifecycle.py`, exercise the persistence/migration boundary with two overlapping saves that preserve omitted secrets and with startup import racing a committed settings write (including disable); require serialized revisions for identical-value saves and no replay of stale YAML/options/env.
  Using the T002 harness, also call real DB-backed settings and captive routes with overlapping ingress and guest lifespans on the same SQLite file. Assert route sessions bind to their own app's distinct engine after both start; shut down each app first in turn and assert only its engine is disposed and the surviving route still uses its own engine. Do not override DB dependencies; verify the isolation assertions fail before T008 production wiring.
- [X] T005 [P] In `tests/unit/persistence/test_omada_reload_state.py`, assert coherent fresh revision/report reads, conditional publication by revision/token, immediate invalidation on save, CAS loss, and safe handling of read/write failures and future or invalid timestamps.

### Green

- [X] T006 Add revision, UTC acceptance time and intent to `addon/src/captive_portal/models/omada_config.py`, register the private singleton from new `addon/src/captive_portal/models/omada_guest_status.py` in `addon/src/captive_portal/models/__init__.py`, and extend `init_db` in `addon/src/captive_portal/persistence/database.py` with an idempotent, concurrent-safe schema upgrade/backfill.
- [X] T007 Add short SQLite writer and fresh reader operations in new `addon/src/captive_portal/persistence/omada_reload_repository.py`: acquire the write lock before reading retained fields, atomically assign revision and accepted UTC, and fence guest publication by revision/token. Route `_migrate_omada_settings` in `addon/src/captive_portal/services/config_migration.py` through the same writer and keep migration precedence and accepted-save guards.
- [X] T008 Wire app-local engine/session bindings in `addon/src/captive_portal/app.py`, `addon/src/captive_portal/guest_app.py`, `addon/src/captive_portal/api/routes/guest_portal.py` and `addon/src/captive_portal/api/routes/omada_settings_ui.py` to pass T004's real-route isolation cases without substituting DB dependencies; preserve separate app state, controllers, tokens and lifespans.

**Checkpoint**: Fresh install, on-disk upgrade, and concurrent initialization
preserve existing data; a committed revision is authoritative before any test
probe finishes. Real-route engine isolation passes for both shutdown orders.

## Phase 3: User Story 1 — Apply Settings Without Restarting (P1)

**Independent test**: Keep both apps up through first setup, correction,
A→B, and disable. Use the actual settings form and both eligible code types
to check the receiving controller before and after the next watcher tick.
The intermediate reload tests can use an injected dispatch seam; repeat on
the real captive route after US3 wiring.

### Red

- [X] T009 [P] [US1] Write settings contract cases in `tests/integration/test_omada_settings_ui.py`: explicit disable in every mode retains secrets, omitted intent preserves the saved intent, default GET and rejected form leave revision and status intact, and a committed save remains accepted even if its admin test fails; retain ingress RBAC, CSRF, normalization and password masking.
- [X] T010 [P] [US1] In `tests/unit/controllers/tp_omada/test_adapter_factory_selection.py` and `tests/unit/controllers/tp_omada/test_legacy_adapter_session.py`, require a fresh OpenAPI token plus configured-site lookup, or legacy hotspot login with session and CSRF; cover discovery/TLS/decryption, auto preference, timeout with reserved legacy fallback, neither usable, and both forced modes. Assert no permission probe or synthetic authorization.
- [X] T011 [P] [US1] In `tests/unit/test_guest_omada_monitor.py`, drive the worst-phase stable-save timing from `research.md`, including a cancellation-resistant old check, two intervening revisions, publication delays and failure, and shutdown; require latest-only adoption, bounded checks and retry even with no traffic.
- [X] T012 [P] [US1] In `tests/integration/test_omada_guest_reload.py`, observe the admission/dispatch boundary in both apps: hold an old attempt before save, start a new one after commit but before the next tick, and hold installation/publication out of sync. Assert no stale dispatch, including on ingress while admin/expiry is current but its captive revision or effective backend check is stale; drive same-revision fallback and recovery with the controller fakes. Prove first setup, correction, A→B and disable converge within 25 seconds without restart; rerun against real controller dispatch at T037.

### Green

- [X] T013 [US1] Update `update_omada_settings` and `_get_or_create_omada_config` in `addon/src/captive_portal/api/routes/omada_settings_ui.py`, `OmadaFormData` in `addon/src/captive_portal/api/routes/omada_settings_helpers.py`, and `addon/src/captive_portal/web/templates/admin/omada_settings.html`: save intent and normalized settings via T007, preserve masking/defaults, and run any admin probe on the saved snapshot after the transaction ends.
- [X] T014 [US1] Add a guest-specific checked-selection path alongside `build_omada_config` in `addon/src/captive_portal/config/omada_config.py` and `select_omada_backend` in `addon/src/captive_portal/controllers/tp_omada/adapter_factory.py`; reuse `get_site_id` in `addon/src/captive_portal/controllers/tp_omada/openapi_adapter.py` and hotspot login in `addon/src/captive_portal/controllers/tp_omada/legacy_client.py`, without reusing admin caches or changing admin/expiry selection semantics.
- [X] T015 [US1] Implement the single checker in new `addon/src/captive_portal/services/guest_omada_monitor.py` and supervise it from `_make_guest_lifespan` in `addon/src/captive_portal/guest_app.py`. Observe revision changes, settle unset/disabled without network, and publish/install only matching generations. Enforce the research budget (2/3/3 seconds for discovery/OpenAPI/legacy, bounded observation/publication/retry), monotonic scheduling, and off-loop DB work.
- [X] T016 [US1] Supervise an ingress-owned captive checker and runtime from `addon/src/captive_portal/app.py`, separate from admin probes and grant expiry. Observe committed revisions and recheck supported backend selection and freshness independently, including fallback and outage recovery without a save; keep ingress evidence local and never publish guest status or confirmation. Add admission to `_process_authorization` in `addon/src/captive_portal/api/routes/guest_authorization/orchestration.py` for both form paths in `addon/src/captive_portal/api/routes/guest_portal.py`: read the committed revision independently of eligibility state and pin a fresh checked request-local snapshot matching both that revision and the app's current effective backend. Return non-success without dispatch on missing, stale or mismatched evidence or DB error; replace or invalidate old snapshots on same-revision backend changes.

**Checkpoint**: Save, checked selection and cutover are testable. T016's
admission must also be enforced at reservation time in T031; do not ship
reload without the US3 fail-closed flow.

## Phase 4: User Story 2 — Distinguish Applied Settings From Confirmed Access (P1)

**Independent test**: Pause guest checks with the admin test passing, then
allow checks with no real guest attempt. Inject a positive completion at the
finalization boundary and observe confirmation only for the current guest
generation. Induce an outage and recover without saving or guest traffic;
the recovered generation is applied but not confirmed. T025 repeats the
confirmation step through the real captive route.

### Red

- [X] T017 [P] [US2] In new `tests/integration/test_omada_guest_status.py`, exercise settings GET/POST rendered states, including no listener report at the 25-second cap, partial versus empty configuration, and applied without traffic. Race slow admin probes across saves; assert an old result cannot label or replace the current admin/expiry runtime or affect guest status and that the browser never exposes internal tokens or raw errors.
- [X] T018 [P] [US2] In new `tests/unit/services/test_guest_omada_recovery.py`, simulate dead worker/restart, backend replacement, read/publication failure, and known systemic failure while a check is in flight. Exhaust the 15-second freshness lease, reject stale late success/failure, and verify recovery ≤25 seconds from restoration just after a failed sample, without traffic or a save. Also prove full-budget healthy rechecks keep confirmation fresh without rotating the generation.
- [X] T019 [P] [US2] In new `tests/unit/persistence/test_omada_guest_confirmation.py`, require a positive committed guest attempt for the current fresh applied revision/token; show that unchanged-token rechecks preserve concurrent confirmation, expired tokens cannot be revived, authorization never refreshes check evidence, and old, ingress-only, refused, or rolled-back attempts cannot confirm.

### Green

- [X] T020 [US2] Implement the confirmation CAS and freshness-safe report update in `addon/src/captive_portal/persistence/omada_reload_repository.py`; make it callable inside the grant transaction, preserving confirmation only for unchanged fresh tokens and never renewing freshness from authorization.
- [X] T021 [US2] Extend `addon/src/captive_portal/services/guest_omada_monitor.py` with bounded rechecks while healthy, immediate local systemic invalidation even if SQLite is down, and recovery with a new token. Compare the expected revision/token and freshness before using late check results; renew unchanged healthy evidence without replacing the request runtime.
- [X] T022 [US2] Update `get_omada_settings`, `update_omada_settings` and `_rebuild_runtime_after_save` in `addon/src/captive_portal/api/routes/omada_settings_ui.py`, `rebuild_runtime_after_save` in `addon/src/captive_portal/api/routes/omada_settings_helpers.py`, and `addon/src/captive_portal/web/templates/admin/omada_settings.html`: render the contract's separate admin test and guest states from a fresh coherent read, discard stale admin probe results/mutations, cap Pending independently of the worker and fail closed on invalid evidence. Describe confirmation as an observed authorization, not a guarantee.

**Checkpoint**: Admin probing, guest checks and confirmation are three
separate signals. A new save, restart, backend replacement or outage cannot
inherit confirmation.

## Phase 5: User Story 3 — Retry Safely After Setup Delay or Failure (P1)

**Independent test**: For each code type, retry from the same device
through Pending, controller failure/refusal and recovery. Verify themed
responses, exactly one authorization success after local commit, unchanged
grant/use accounting on failures and no replacement code or manual cleanup.

### Red

- [X] T023 [P] [US3] Extend `tests/contract/tp_omada/test_authorize_flow.py` and `tests/contract/tp_omada/test_openapi_authorize_flow.py` at the HTTP wire boundary: accept legacy `errorCode: 0` without `result.authorized` or grant ID, and positive OpenAPI authorization envelopes; reject refusal, contradictory, missing, malformed and ambiguous replies, including HTTP success without evidence. Assert no second write to the same or another backend after ambiguous dispatch without evidence it was not applied, while safe read retries still work.
- [X] T024 [P] [US3] In `tests/unit/services/test_captive_attempts.py`, race identical booking/voucher attempts and two devices at the last voucher slot using independent file-DB sessions. Cover expired/missed cleanup, late acknowledgments, cancellation and reserve/finalize commit failure; assert lease ownership, retryability, no oversubscription or double count, and unchanged voucher status/count/first-use/expiry on failure. Prove a second writer can commit while controller I/O is blocked.
- [X] T025 [P] [US3] Add the browser contract matrix in `tests/integration/test_guest_omada_retry.py` for eligible booking/voucher GET submit and POST on both app factories: unavailable, pending, disabled/unset, applied-unverified, confirmed, refusal, transport/auth failure, ambiguous acknowledgment, and same-device retry. Race selection with GET/POST admission and prove dispatch uses the admitted snapshot, not an earlier adapter. On ingress, hold its separate captive checks back while admin/expiry state is current; require a fresh checked current revision and effective backend or non-success with no dispatch, including same-revision OpenAPI-to-legacy fallback and recovery. Assert ingress success does not publish guest status or confirmation. Include a pre-save attempt completing after cutover, a result arriving after outage, per-device refusal that does not cause outage, and secret-bearing fake errors with safe themed output and distinct audit outcomes.
- [X] T026 [P] [US3] Extend `tests/integration/test_guest_authorization_flow_booking.py`, `tests/integration/test_guest_authorization_flow_voucher.py`, and `tests/integration/test_omada_graceful_degradation.py` to preserve invalid/expired codes, checkout grace, VLAN/MAC and site rules, genuine duplicates, rate limits, CSRF and safe redirects under confirmed access; assert the separate `/api/guest/authorize` record route and disabled-Omada non-network management remain usable without activating a captive reservation.

### Green

- [X] T027 [US3] Validate backend-specific authorization acknowledgments in `OmadaLegacyAdapter.authorize` in `addon/src/captive_portal/controllers/tp_omada/legacy_adapter.py` and `OmadaOpenApiAdapter.authorize` in `addon/src/captive_portal/controllers/tp_omada/openapi_adapter.py`; inspect actual envelopes before synthesizing IDs, preserve legacy compatibility, and distinguish per-device denial/unconfirmed replies from reliably systemic transport/auth failures. After ambiguous dispatch, prevent automatic authorization write replay on the same or another backend unless there is evidence the prior write was not applied; keep safe read retries.
- [X] T028 [US3] Add a nullable captive-only reservation deadline to `addon/src/captive_portal/models/access_grant.py` and migrate it in `addon/src/captive_portal/persistence/database.py`; extend `find_pending_or_active_by_mac` and voucher capacity queries in `addon/src/captive_portal/persistence/access_grant_repository.py` for live reservations without changing existing record/admin semantics.
- [X] T029 [US3] Implement reserve/finalize/release operations in new `addon/src/captive_portal/services/captive_attempt_service.py`, using the existing grant ID as lease owner. In a short serialized reservation transaction re-read settings and recheck duplicates/capacity; at finalization recheck ownership, deadline and voucher eligibility. Atomically activate the grant, update voucher accounting and apply T020 for eligible guest evidence, or roll back all three; release only the owned pending lease or let it expire.
- [X] T030 [US3] Adapt `_create_booking_grant` and `authorize_booking` in `addon/src/captive_portal/api/routes/guest_authorization/bookings.py` and `authorize_voucher` in `addon/src/captive_portal/api/routes/guest_authorization/vouchers.py` to use the captive reservation flow, factoring existing rules from `VoucherService.redeem` in `addon/src/captive_portal/services/voucher_service.py` without consuming a use before confirmation or changing the programmatic record interface.
- [X] T031 [US3] Wire `_finalize_controller_authorization` and `_complete_success` in `addon/src/captive_portal/api/routes/guest_authorization/orchestration.py` to T029 and `authorize_with_controller` in `addon/src/captive_portal/api/routes/guest_authorization/controller.py`. Dispatch GET and POST exclusively with the T016 snapshot admitted for that attempt, never an adapter resolved earlier. Bound I/O below the lease and outside transactions; apply the validated legacy site override only to the request-local adapter and keep the OpenAPI configured site. Require positive acknowledgment and committed finalization before success; let a confirmed pre-cutover attempt commit its own grant without confirming a newer generation.
- [X] T032 [US3] Route deferral, denial, unconfirmed outcome, systemic failure and local commit failure through `addon/src/captive_portal/api/routes/guest_authorization/errors.py`, `addon/src/captive_portal/api/routes/guest_authorization/orchestration.py`, and `addon/src/captive_portal/services/audit_service.py` with actionable themed retry/contact-host responses and stable audit reasons, no raw error or new sensitive fields. Invalidate only the matching app-local captive runtime on a reliably systemic failure; only the guest listener invalidates published guest evidence via `addon/src/captive_portal/services/guest_omada_monitor.py`.

**Checkpoint**: Run T009–T012, T017–T019 and T023–T026 through the wired
flow. No new attempts can use stale settings; no failed attempts leave
false active grants, consumed uses or permanent duplicate blocks.

## Phase 6: Polish & Cross-Cutting Gates

- [X] T033 [P] Replace or supplement obsolete `/guest/redeem` placeholders in `tests/performance/test_redeem_latency.py`: warm the guest lifespan with the watcher active, use independent valid codes/devices and real shared SQLite, race watcher work with batches of 50 real `/guest/authorize` voucher POSTs, verify every success and stored grant/use, and require ≤800 ms p95. Run `tests/performance/test_admin_list_scaling.py` for the ≤1500 ms p95 500-grant baseline.
- [X] T034 [P] Run `tests/unit/test_security_matrix.py`, `tests/unit/test_guest_app_routes.py` and `tests/integration/test_guest_portal_form_flow.py` against completed wiring; extend assertions where needed for ingress-only settings, guest route surface, themed errors and captive GET/POST parity. No public reload/status route or new secret exposure.
- [X] T035 [P] Update `docs/addon/configuration.md` and the Omada-specific instructions in `docs/addon/config.md` and `docs/tp_omada_setup.md`: remove obsolete guest-reload restart advice, keep migration-only options and unrelated restart requirements distinct, and explain saved intent, mode selection and recovery timing.
- [X] T036 [P] Update `docs/admin_ui_walkthrough.md` and `docs/troubleshooting.md` with the separate admin test, applied-unverified, confirmed and unavailable states, safe retry steps, and the difference between no network grant and non-network management.
- [X] T037 Run the real-route SC-001–004 matrix in `specs/016-guest-omada-config-reload/quickstart.md` with `tests/integration/test_omada_guest_reload.py`, `tests/integration/test_omada_guest_status.py` and `tests/integration/test_guest_omada_retry.py`; verify cutoff-time and backend assertions alongside T033–T034, not only eventual success.
- [X] T038 Run locked full pytest with coverage and `ruff check addon/src tests` as in `specs/016-guest-omada-config-reload/quickstart.md`; pass `.pre-commit-config.yaml` and `.github/workflows/build-test.yaml` / `.github/workflows/type-check.yaml` gates, preserving coverage, SPDX, typing, docstrings and C901 ≤10. Keep implementation commits separate from task-status updates to `specs/016-guest-omada-config-reload/tasks.md`.
- [ ] T039 After green CI, execute the supported Home Assistant add-on and controller smoke checks in `specs/016-guest-omada-config-reload/quickstart.md`: first save, switch, disable and idle outage/recovery with separate listeners, both code types, and unchanged ingress isolation; record firmware, convergence timing and outcomes in the implementation PR.
- [X] T040 [US3] Regress and implement durable, pinned cleanup for an acknowledged captive write whose finalization fails; fence competing device operations and require positive revocation before retiring the job. Verify restart, transient failure, expiry routing, and receipt parsing on both backends.
- [X] T041 [US3] Preserve existing expiry and operator revocation across disable/restart using encrypted, expiry-only data; validate that the retained configuration is never used for new authorization or historical grant repair.

## Dependencies & Parallel Execution

`Setup → Foundation → US1 → US2 → US3 → Polish → green CI → manual smoke`

US1 supplies revision-fenced runtimes; US2 supplies generation-scoped status
and confirmation persistence; US3 connects both to actual browser attempts
and owns the release boundary. Test each story at its own boundary as above.
Do not treat an intermediate checkpoint as a deployable increment.

| Phase | Independent work once its prerequisites are green |
|---|---|
| Foundation | T003–T005: migration, save ordering, real-route engine isolation and evidence tests |
| US1 | T009–T012: settings, checked selection, timing and cutover tests |
| US2 | T017–T019: page status, idle recovery and confirmation CAS tests |
| US3 | T023–T026: wire acknowledgment, reservation races, browser contract and policy regressions |
| Polish | T033–T036: latency, isolation and two non-overlapping doc groups |

Within each story, finish its Red group before source changes. Execute
Green tasks in checklist order where they share files or interfaces. T033
and T034 can be prepared separately; do not run the latency measurement
concurrently with other resource-intensive tests. T037 precedes the final
T038 sign-off; T039 waits for green CI.
T040 and T041 are review-driven release requirements and precede the
final T038 sign-off.

## Requirement Coverage & Delivery Strategy

| Coverage | Primary tasks |
|---|---|
| FR-001, SC-001 — reload/disable, latest accepted save | T003–T004, T009, T011–T013, T015, T037 |
| FR-002, SC-001 — no post-save stale dispatch | T012, T016, T025, T029, T031 |
| FR-003, SC-002 — separate operator evidence, generation-safe confirmation | T005, T017–T022, T025, T029, T031–T032 |
| FR-004, SC-001–003 — bounded idle adoption and recovery | T010–T011, T014–T015, T018, T021, T037, T039 |
| FR-005, SC-003 — fail closed and retry safely | T023–T032, T036–T037 |
| FR-006, SC-001, SC-003 — disable authorization without losing non-network functions | T009, T012, T015–T016, T025–T026, T036–T037 |
| FR-007, SC-004 — controller modes and backend compatibility | T010, T014, T023, T027, T031, T035, T037 |
| FR-008, SC-003 — existing eligibility, success flows and safe audit | T024–T026, T028–T032, T034 |
| FR-009 — pinned cleanup and disable-safe expiry | T040–T041 |
| SC-004 — successful voucher latency with watcher | T033, T037 |

**MVP first**: Demonstrate US1's save-to-checked-runtime loop first, then
complete independent admin status (US2) and confirmed captive authorization
and safe retry (US3). The smallest shippable scope is the watcher plus the
revision fence and fail-closed booking/voucher flow together, with truthful
operator status and the final gates. No historic data repair.
