<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Phase 1 Quickstart: Admin Account Management

This is the verification plan for implementation, not instructions to
exercise vulnerabilities. Use disposable databases, obviously synthetic
test-only credentials and separate cookie jars. Do not enter credentials
into shell arguments or issue/PR text.

## Automated checkpoints

From the implementation checkout root:

```bash
uv sync --locked --project addon --all-extras
uv run --locked --project addon ruff check addon/src tests
uv run --locked --project addon mypy --config-file=.mypy.ini
uv run --locked --project addon pytest tests/ --cov=captive_portal \
  --cov-config=addon/pyproject.toml
```

| Check | Evidence |
|---|---|
| Policy and storage | One table of candidates across bootstrap/create/rotate: length boundaries, 64+ characters, non-ASCII, whitespace/passphrases, controls, blocklist and unchanged password. Verify packaged data coverage, no external lookups and legacy sign-in/current-password checks. |
| Authentication | Extend `test_initial_admin_bootstrap.py`, `test_admin_auth_login_logout.py`, `test_admin_session_timeout.py` and `test_admin_session_csrf.py`. Assert bootstrap can retry after rejection, two valid sign-ins advance UTC history, failed logins do not, and old password and both old sessions are denied after rotation. Exercise active non-admin rotation and unchanged sessions on rejected requests. |
| Attempt budgets | With a fake monotonic clock and controlled concurrent checks, verify the principal and aggregate caps, slot release on success/error, shared rotation budget across sessions, generic `429` and `Retry-After`, and retry after expiry without extending the wait. Compare known, inactive and unknown login identities; denied attempts must not hash, change credentials or renew a session through the mutation. |
| Current role/status | Exercise admin list/mutations and both pages for signed-out, inactive and all active roles. Check existing non-account route behavior per active role, including routes that read request state directly and the `/grants` matrix using session principals. Confirm expiry, deactivation, reactivation and username reuse never revive an old session. |
| Write races | Use real file-backed SQLite with distinct connections and synchronization barriers (not timing sleeps). Exercise concurrent bootstrap, duplicate creates/edits, and competing last-admin demote/deactivate/delete operations; assert no second prohibited commit. Coordinate login vs. rotation/deactivation, and rotation or an admin mutation vs. actor role/status/credential changes. Test cancellation and SQLite busy handling. |
| Durable audit | Extend `test_audit_log_completeness.py`; verify attributable success and denial rows, including old/new role/status and retained identity after deletion. Inject audit staging/commit failure and verify no committed account change, revocation or success response. Check log capture, error responses and persisted metadata for absence of credential/session/CSRF sentinel values. |
| Production wiring and upgrade | Use the real admin factory in addition to fixture-router tests. Start from legacy SQLite rows with history, null history and absent generation; run startup twice. Verify old passwords, roles and status, failed-login actor redaction, preserved successful actors/timestamps/outcomes, ingress paths, CSP and cookie behavior, JSON contract and unaffected guest listener. |

## Performance baseline and final gate (T002 and T034)

Run the same workloads on the pre-change and final revisions. Before any
manual or exploratory procedure, including controller measurement and
acceptance, verify green CI **for the exact revision being exercised**.
Record both revision SHAs and use the same hardware, controller/network,
configuration, seeded workload, trial count and observation method.

Run the automated T001/T002 baseline before starting implementation in
task order. Only the physical Omada baseline may be recorded later, as
part of T034 alongside the final measurement. Its fixed baseline is
[`67f0c6504785ba3c7d10217a6e085142945494a0`](https://github.com/tykeal/homeassistant-captive-portal/commit/67f0c6504785ba3c7d10217a6e085142945494a0);
check out that exact commit, not a moving branch. Record the evidence
for both revisions before merge, including green CI on each exact
revision before its manual run.

| Gate | Procedure on both revisions |
|---|---|
| Voucher ≤800 ms p95 | Run `tests/performance/test_captive_post_latency.py`: successful `/guest/authorize` voucher batches at 50 concurrent, with distinct valid codes/devices, warmed listeners and shared file SQLite. |
| Grants ≤1,500 ms p95 | Qualify `tests/performance/test_admin_list_scaling.py` with the real admin listener and signed-in session. Time `/api/grants/?limit=500`; require exactly 500 returned rows, excluding sign-in and assertions from timing. Do not use a bypass fixture or `/grants` placeholder. |
| Controller ≤25 s | On the real guest listener and the same healthy physical Omada controller and test hardware, repeat `/guest/authorize` voucher submissions with fresh valid codes and initially unauthorized test devices using the same workload on both revisions. Measure from submission to positive controller-side confirmation for that device, not the HTTP response. Missing or failed confirmation fails the gate; every trial must confirm within 25 s. No simulated or mocked controller may substitute. |

Record comparable results for all three workloads. A threshold miss or
regression against baseline blocks merge. On the final revision also
verify live-hit eligibility lookup count and measure Argon2 worker
memory/latency under representative sign-in load. Skipped placeholders or
HTTP-response timing alone are not controller evidence.

## Manual acceptance (T037; after green CI on the revision under test)

1. In Home Assistant ingress on a fresh install, check setup failure/retry
   and then sign in. Upgrade a disposable installation and sign in with a
   legacy password; verify role, state and UTC history. Repeat supported
   standalone startup without an ingress prefix.
2. With two admins and a non-admin, check navigation and account creation,
   unique fields, email/role edits, confirmation cancel and permanent
   removal. Use two browser sessions for the target to verify logout after
   rotation or deactivation and no old session after reactivation. Verify
   last-admin refusal and continued access for the remaining administrator.
3. Use five representative staff and five representative administrators
   for timing checks. Require four of five unassisted password changes
   with fresh sign-in within two minutes and four of five Accounts
   discovery/create/deactivate runs within three minutes. Record observed
   times and issues without capturing any submitted passwords or tokens.
