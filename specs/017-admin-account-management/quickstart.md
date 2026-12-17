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
| Production wiring and upgrade | Use the real admin factory in addition to fixture-router tests. Start from legacy SQLite rows with history, null history and absent generation; run startup twice. Verify old passwords, roles and status, old login audit sanitation, ingress paths, CSP and cookie behavior, JSON contract and unaffected guest listener. |

Run established voucher, grants and controller performance checks against
their pre-change baselines. Measure eligibility lookup overhead and Argon2
worker memory/latency under representative sign-in load.

## Manual acceptance (after green CI only)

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
