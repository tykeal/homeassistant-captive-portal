<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Implementation Plan: Admin Account Management

**Branch**: `017-admin-account-management-plan` | **Date**: 2026-12-17 |
**Spec**: [Merged feature specification](spec.md) |
**Issue**: [#232](https://github.com/tykeal/homeassistant-captive-portal/issues/232)

## Summary

Add admin-only Accounts and staff-wide Change Password pages over the existing
admin listener and JSON API. Use current account state for authentication;
preserve the existing non-account permission rules for active staff. Serialize
account decisions with the SQLite writer and commit a safe audit event with
each mutation. Fence session use with a persisted generation and keep the
live session store in memory.

## Technical Context

- **Language/Version**: Python 3.12+ and existing browser JavaScript.
- **Primary Dependencies**: Existing FastAPI, Pydantic, SQLModel, Jinja2 and
  Argon2-cffi; no new runtime library or service.
- **Storage**: Existing SQLite `/data/captive_portal.db`, audit retention and
  in-process session store. One additive account column and targeted audit
  sanitation on upgrade.
- **Testing**: pytest, HTTP contracts, real file-backed SQLite concurrency,
  CSP/cookie and HA ingress regression coverage.
- **Target Platform**: Linux Home Assistant add-on (admin listener on
  ingress 8080, separate guest listener) and existing standalone admin access.
- **Project Type**: Existing FastAPI service plus server-rendered admin UI.
- **Performance Goals**: No regression to voucher redemption (800 ms p95 at
  50 concurrent), admin grants listing (1,500 ms p95 for 500), or controller
  propagation (25 s). One indexed eligibility lookup per live-cookie request;
  no database work for cookie-free requests in session middleware.
- **Constraints/Scope**: No forced rotation, admin resets, recovery,
  new role hierarchy, guest changes, or operator configuration. Offload
  blocking SQLite/Argon2 work; bound concurrent Argon2 operations. A small
  packaged local blocklist is application data, not a network dependency.

## Constitution Check

| Gate | Before research | After design |
|---|---|---|
| I. Code quality | Pass: use existing modules and tooling. | Typed service boundaries, docstrings, C901 ≤10, SPDX and existing lint/type/coverage checks. |
| II. TDD | Pass: design only; test-first increments required. | Each increment starts with failing unit tests, adds applicable integration tests and maintains coverage. No manual checks before green CI. |
| III. UX and compatibility | Pass: reuse existing UI, ingress and roles. | Versioned contract documents caller changes; UI retains CSP, root path, actionable feedback and current permissions. |
| IV. Performance | Pass: no network dependency or guest change. | Indexed lookup, worker-thread I/O, bounded hashes and short transactions; measure existing baselines before implementation merge. |
| V. Compliance | Pass: docs-only design with signed/DCO commits and hooks. | SPDX for all artifacts; no application or locked-dependency changes. Delivery still requires hooks, review and CI. |
| VI. Phased development | Pass: independently testable checkpoints. | Increments below each require green CI and validation before the next. |

No exceptions or unresolved product decisions. See [research](research.md),
[data model](data-model.md), [HTTP/UI contract](contracts/admin-accounts.md)
and [validation guide](quickstart.md).

## Project Structure

```text
specs/017-admin-account-management/
├── spec.md                     # Feature requirements
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
└── contracts/admin-accounts.md
```

```text
addon/src/captive_portal/
├── api/routes/                 # admin_auth, admin_accounts and admin pages
├── app.py                       # admin-only route/middleware wiring
├── models/                      # admin_user and existing audit_log
├── persistence/                 # database, migrations, admin repository
├── security/                    # session middleware, Argon2, CSRF, policy
├── services/                    # account workflow and existing audit layer
└── web/                         # Jinja admin templates and default assets
tests/
├── unit/                        # policy, session, persistence, audit
└── integration/                # real admin app, API/UI, concurrency, upgrade
```

**Structure decision**: Keep one add-on; add a small account service with an
explicit transaction boundary. No broader RBAC, session-storage, ORM, or UI
rewrite. Keep the unused persistent `AdminSession` table out of runtime auth.

## Phased Development

1. **Authentication and account API (FR-002–FR-003, FR-006–FR-011).** Test
   policy, migration, session eligibility, role isolation, audit rollback and
   competing writes alongside each change. Deliver safe bootstrap/login,
   current staff resolution and admin-only list/create/edit/delete through
   the guarded transaction service. Replace the existing write handlers
   together: none can bypass the policy, last-admin check, or audit, and
   general edits no longer accept password fields. Validate setup, legacy
   login and non-account role baselines against the real listener.
2. **Self-service rotation (FR-004–FR-006, FR-010).** Test verification,
   rejection, stale inputs, transactional audit and multi-session revocation
   first. Deliver the direct operation and ingress-compatible password page.
   Validate T026 with green CI before starting the Accounts page Reds
   (T027/T028).
3. **Accounts UI (FR-001–FR-003, FR-007–FR-008, FR-010).** Test navigation,
   client validation, confirmation and ingress paths. Deliver Accounts
   against the API from the first checkpoint. Include US3 upgrade,
   writer/session and audit verification (T031–T033) in the Accounts
   checkpoint. Finish with full automated regression and green CI on the
   measured revision before manual performance or operator scenarios.

Each checkpoint includes applicable contract tests and green CI. The
[validation guide](quickstart.md) defines the same workload for baseline
and final performance runs, gated on green CI for the exact revision
before manual work. Implementation may start in task order after the
automated setup baseline passes. Only the physical Omada baseline may
be deferred: measure the pinned pre-implementation revision and the
final revision on physical hardware and pass the comparison before merge.
Before release, update generated OpenAPI/user documentation, bootstrap
examples and release notes for the explicit role, edit shape, stricter
creation policy and new revocation rules.

## Complexity Tracking

None. SQLite is the shared source of truth; in-process cleanup only manages
memory and is not the authorization boundary.
