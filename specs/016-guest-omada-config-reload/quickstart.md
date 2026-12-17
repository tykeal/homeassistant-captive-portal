SPDX-FileCopyrightText: 2026 Andrew Grimberg
SPDX-License-Identifier: Apache-2.0

# Phase 1 Validation Guide

This is the implementation-stage validation design, not a claim that the
feature has been implemented. Use Red-Green-Refactor per increment;
manual add-on testing follows green CI.

## Test harness

Use a temporary on-disk SQLite database and the real guest/admin factories
and route handlers. Use distinct `AppSettings`/state instances, independent
engines and sessions over the same file, and independent controller fakes
per app and revision. Avoid relying on module-global DB bindings in this
test topology: inject per-app session/engine bindings or isolate the apps
in separate processes for startup/wiring coverage. A test must not pass
by mutating both apps' state, sharing runtime/token caches, solely using a
single `TestClient`, or skipping the guest lifespan. Assert both apps
stay up and observe which controller actually receives the request.

Drive clock, worker ticks and network scheduling with injected timers and
barriers, not 25-second sleeps. Include a cancellation-resistant
late-result fake for fencing tests (use a cancellable real transport for
the production budget). Validate output at the relevant cutoff, not just
after eventual success.

## Automated acceptance matrix

| Gate | Cases |
|---|---|
| SC-001 / FR-001–002, FR-004, FR-006 | First save, correction, working A→B, explicit disable from each mode and restart with old YAML/env present. Pause old probe, save twice, complete earlier probe last. Hold a request begun before save while another starts after commit but before the next tick; new request never calls old controller. Reject invalid save without version/status change. |
| SC-002 / FR-003 | Admin pass with guest Pending and Unavailable; idle checks produce applied but unverified. A fresh positive guest authorization changes the current runtime status to confirmed without promising future access. Test partial/empty config, dead worker, restart, read/publication failure, 25 s Pending cap, slow admin probe racing saves, guest failure racing a recheck, and expired check evidence. Late success or failure cannot change the status of a newer generation. |
| SC-003 / FR-004–006, FR-008 | With both code types and both shared form submission paths, exercise Pending, unconfigured, disabled, unavailable, applied but unverified, refusal, malformed/ambiguous response, cancellation and persist failure. Assert no success, active grant or changed voucher count/status/expiry timestamps without confirmation; test same eligible code/device after repeated failed cycles. With no new saves or guest traffic, recover to applied but unverified within 25 s, then verify actual guest success can confirm the recovered generation. An individual refusal does not mark service down. |
| SC-003 / eligibility and races | Existing invalid/expired codes, VLAN policies, MAC handling, checkout grace, rate limits, true duplicates and device limits. At last available voucher slot, race different devices and identical attempts across app state; ensure no oversubscription, double count, or permanent block on leased pending crash/retry. Validate audit outcomes and safe rendering even when fake exceptions include sensitive text. |
| SC-004 / FR-007 | Auto OpenAPI preference; hung/failed OpenAPI token or site lookup with eligible legacy login fallback; neither backend usable; forced OpenAPI no fallback; forced legacy no OpenAPI attempt. Verify no synthetic authorization or permission probe and no access claim from checks alone. Cover controller-ID discovery, TLS, masked credential preservation and legacy site parameters. Exercise vendor-compatible positive acknowledgment without `result.authorized`, and negative/missing/malformed acknowledgments for both backends. |
| SC-004 / latency | Replace or supplement skipped `tests/performance/test_redeem_latency.py` placeholders: they post to an obsolete `/guest/redeem` route and are not baseline evidence. Measure successful real `/guest/authorize` voucher POSTs with independent valid codes/devices, real shared file DB, healthy deterministic fake Omada, warmed guest runtime and watcher enabled. Run batches of 50 concurrent requests, assert every response and persisted grant/use, and require ≤800 ms p95. Include contention with the watcher; don't time only rejected requests or substitute an in-memory DB. Retain the 500-grant admin listing baseline if touched. |
| FR-009 / revocation | Acknowledge a captive booking or voucher and force finalization to fail. Restart with different saved settings, fail the first revoke, then confirm a retry on the original backend/controller/site without voucher consumption or an active grant. Exercise lease, valid newer grant, claim takeover, legacy site override and OpenAPI site ID. Disable with blank connection fields, restart, and verify both timer expiry and operator revocation use retained ciphertext while both captive listeners refuse new authorization. Treat malformed, negative, and bare not-found replies as unconfirmed in scoped cleanup. |

Recovery clock starts just after the failed sample of an already
running full-budget cycle, with no guest request or settings poll to
trigger recovery. Test preferred backend timeout plus reserved fallback,
multiple failures past freshness expiry and recovery with publication costs
included in the [timing budget](research.md#scheduling-and-failure-containment).
Also exercise consecutive successful checks using the full start,
check and publication budgets: confirmed status must remain fresh
throughout, without changing the runtime generation.

## Repository checks at each implementation checkpoint

From the repository root:

```bash
uv sync --locked --project addon --all-extras
uv run --locked --project addon pytest tests/ --cov=captive_portal --cov-config=addon/pyproject.toml
uv run --locked --project addon ruff check addon/src tests
```

Run configured pre-commit and CI gates; after green CI, repeat the
first-save, switch/disable and outage-recovery stories on a supported
Home Assistant add-on with distinct listener processes and real
supported controller firmware. Check the existing guest routes and
ingress isolation, and update operator guidance that currently requires
a restart for guest adoption. No historic grant cleanup is part of
these checks.
