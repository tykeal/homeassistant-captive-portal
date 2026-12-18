<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Implementation Plan: Actionable Wi-Fi Denial Messages

**Branch**: `docs/plan-234` | **Date**: 2026-12-17 | **Spec**: [spec.md](spec.md)
**Input**: Merged spec from [#291](https://github.com/tykeal/homeassistant-captive-portal/pull/291)
for [#234](https://github.com/tykeal/homeassistant-captive-portal/issues/234).

## Summary

For already-classified booking and voucher network denials, select one of
two fixed recovery messages or a neutral fallback after the existing audit
write. Reuse the guest listener's themed 403 page, but omit the retry action
on these denials so the page neither echoes network context nor invites the
guest to retry a stale request. Do not change authorization or create new
ways to reach a distinguishable denial.

## Technical Context

| Area | Decision |
| --- | --- |
| Language/Version | Python 3.12+ |
| Primary Dependencies | Existing FastAPI/Starlette, Jinja2, SQLModel and form/CSRF handling; no new dependencies |
| Storage | Existing SQLite via SQLModel; no schema, persistence or audit changes |
| Testing | pytest with existing guest-app HTTP fixtures and synthetic records; unit Red–Green–Refactor plus route regression tests |
| Target Platform | Linux Home Assistant add-on guest listener; keep combined-app HTTP error format |
| Project Type | FastAPI web application, server-rendered guest pages |
| Performance Goals | Preserve voucher p95 ≤800 ms at 50 concurrent requests, admin grant-listing p95 ≤1500 ms at 500 grants, and propagation ≤25 s |
| Constraints | Fixed public copy, generic title, 403, no retries or diagnostics in network-denial pages; existing authorization, auditing and other error behavior retained |
| Scale/Scope | Two denial exits, one shared selector, one existing handler and template; no controller, config, API schema, or lockfile changes |

## Constitution Check

*Pre-research gate: pass for the docs-only scope. Post-design gate: pass,
subject to the implementation and merge checkpoints below. No waiver needed.*

| Principle | Design and gate |
| --- | --- |
| I. Code quality | Keep the helper typed and documented, complexity ≤10, and SPDX on new files; retain ruff, mypy and interrogate gates. |
| II. TDD | Start with failing selector and renderer unit tests before corresponding production changes, and fail the route-copy matrix before wiring the two exits. Preserve coverage; CI must be green before manual review. |
| III. UX and interfaces | Reuse the same themed template and generic title across guest form methods and captive entry points. Document the copy contract; no API paths, formats, admin UI or configuration changes. |
| IV. Performance | A fixed mapping and one request-local flag add no I/O, blocking calls or meaningful resource cost. Keep existing CI and performance gates; no additional lab baseline for this copy-only change. |
| V. Compliance | Atomic SPDX-covered docs; DCO, signed commits, co-authorship, pre-commit and commit-message hooks. Keep later task-tracking commits separate from functional work. |
| VI. Phases | Deliver one independently testable implementation increment. The phase ends only after green CI and post-CI validation. |
| Additional constraints | No secrets, dependencies or packaging changes. Preserve existing Home Assistant build validation, structured logging, audit contents and access controls. |

## Project Structure

```text
specs/018-vlan-denial-copy/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
└── contracts/
    └── guest-network-denial.md
```

```text
addon/src/captive_portal/
├── api/routes/guest_portal.py                      # existing GET and POST
├── api/routes/guest_authorization/
│   ├── orchestration.py                           # shared flow, unchanged
│   ├── bookings.py                                # existing deny exit
│   └── vouchers.py                                # existing deny exit
├── guest_errors.py                                 # existing HTML renderer
├── services/vlan_validation_service.py            # classifier, unchanged
└── web/templates/guest/error.html                 # optional retry action
tests/
├── unit/test_guest_error_handler.py
└── integration/
    ├── test_guest_portal_form_flow.py
    └── test_guest_omada_retry.py
```

**Structure decision**: Keep copy selection with guest presentation, close
to `guest_errors.py`; neither validation nor persistence owns UI copy.
Extend existing test patterns, not the lab or app architecture.

## Completed Planning Steps

- **Research**: Trace production GET/POST routing, actual denial
  and audit branches, and renderer behavior. Decisions and alternatives:
  [research.md](research.md).
- **Design**: Confirm no persistence changes in the
  [data model](data-model.md); freeze the
  [guest page contract](contracts/guest-network-denial.md) and
  [test quickstart](quickstart.md). Copilot context is unchanged because no
  technology is added. Spec Kit's setup, prerequisite and context scripts
  were not executed because they evaluate shell-generated assignments;
  verified the merged spec, branch, template and existing context directly.

## Single Implementation Phase

Deliver one copy-only increment using the ordered steps in
[tasks.md](tasks.md). Setup and baseline checks (T001–T002), US1
Red–Green and the US2 and US3 checks (T003–T015) are steps within
this phase, not separate phases. Fail the selector, renderer, and
live-route expectations before wiring the two audited denial exits
and suppressing only their retry markup.

The phase checkpoint requires T016's focused and full checks and green CI,
including the existing build and performance gates. Only after CI is green,
complete T017's SC-002 validation with synthetic pages before merging the
implementation. No backport or adjacent feature work is in scope.
