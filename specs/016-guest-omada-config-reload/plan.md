SPDX-FileCopyrightText: 2026 Andrew Grimberg
SPDX-License-Identifier: Apache-2.0

# Implementation Plan: Guest Omada Configuration Reload

**Branch**: `016-guest-omada-config-reload-plan-231` | **Date**: 2026-12-16 | **Spec**: [spec.md](spec.md)
**Input**: Approved spec as revised by PR #278 for [issue #231](https://github.com/tykeal/homeassistant-captive-portal/issues/231).

## Summary

Use shared SQLite for an atomic saved-settings revision and a private
guest status report. A bounded guest lifespan worker adopts and checks
the latest settings without waiting for guests. Eligible requests can
authorize once those checks pass. Only a positive acknowledgment for a
real attempt can confirm guest access, and confirmation does not carry
across saves or outages. Both captive code paths check the committed
revision before using local runtime and finalize grants and voucher use
only after confirmation. No public reload route, IPC service, or secret store.

## Technical Context

**Language/Version**: Python 3.12+ as declared by `addon/pyproject.toml`.
**Primary Dependencies**: FastAPI, SQLModel/SQLAlchemy, httpx, Jinja2; no additions.
**Storage**: Existing shared SQLite file, in-place migrations and existing encrypted Omada credentials.
**Testing**: pytest/httpx, deterministic clocks and controller fakes, two app lifespans with separate state and DB engines; locked environment via uv.
**Target Platform**: Home Assistant add-on on Linux; independent ingress and guest uvicorn processes.
**Project Type**: Python add-on/web service with admin and captive HTML interfaces.
**Performance Goals**: ≤25 s propagation and recovery; voucher redemption ≤800 ms p95 at 50 concurrent; preserve the ≤1500 ms p95 admin grant-list target at 500 grants.
**Constraints**: Fail closed, no network I/O in SQLite transactions, no unsupported permission probes, no grant repair/backport, no new externally exposed reload interface.
**Scale/Scope**: One shared DB, one active guest listener as shipped, one current config and guest status report; booking and voucher in the unified captive flow, not the programmatic booking record route.

## Constitution Check

| Principle | Pre-research gate | Post-design gate |
|---|---|---|
| I. Code quality | Existing stack and repo checks. | Pass: small typed, documented helpers; C901 ≤10, SPDX, ruff, mypy and interrogate. |
| II. TDD | Red-Green-Refactor per change; no manual tests before green CI. | Pass: quickstart specifies deterministic red cases and retains coverage. |
| III. UX and contracts | Existing HTML surfaces and auth boundaries. | Pass: independent admin test, checked settings and real authorization evidence; safe themed retry and no new route. |
| IV. Performance | Keep existing budgets and avoid blocking async I/O. | Pass at design: bounded guest checks, narrow DB operations off the event loop, and no controller probe on the successful request path. Implementation must measure both budgets. |
| V. Compliance | Docs-only planning; hooks, SPDX, DCO and atomic commits. | Pass at design: no production changes; implementation and task closure must remain separate commits. |
| VI. Phased development | Independent checkpoints with green CI. | Pass: implementation increments and gates below. |

No exceptions or waivers. Preserve Home Assistant startup, RBAC/CSRF,
encrypted storage and safe structured audit.

## Project Structure

### Documentation (this feature)

```text
specs/016-guest-omada-config-reload/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
└── contracts/portal-and-settings.md
```

### Source Code (planned; repository-relative)

```text
addon/src/captive_portal/
├── app.py, guest_app.py
├── api/routes/{omada_settings_ui,omada_settings_helpers,guest_portal}.py
├── api/routes/guest_authorization/{orchestration,bookings,vouchers,controller,errors}.py
├── config/omada_config.py
├── controllers/tp_omada/                 # verification and acknowledgments
├── models/                               # singleton metadata and attempt lease
├── persistence/                          # migrations and short DB operations
├── services/                             # migration, guest monitor, grant/voucher logic
└── web/templates/admin/omada_settings.html
tests/{unit,contract,integration,performance}/
docs/{addon,admin_ui_walkthrough.md,troubleshooting.md}
```

**Structure Decision**: Extend existing listener, persistence, controller
and route boundaries. Store only process coordination metadata in the DB;
keep runtime adapters and credential material in their existing trust
boundaries. Admin settings probes and grant expiry keep their existing
runtime. The ingress app owns a separate captive runtime, refreshed by a
bounded app-local checker supervised by its lifespan. It observes saved
revisions and rechecks the effective backend using the same supported
selection and freshness rules as the guest listener, including same-revision
fallback, invalidation and recovery. It does not borrow the admin/expiry
adapter or use an admin probe as evidence. Only the guest listener publishes
guest status or confirmation; ingress authorization never updates either.

Both captive form paths require a fresh checked snapshot matching the
committed revision **and** the app's current effective backend, or return
non-success without dispatch. Replace or invalidate the snapshot when
backend selection changes even if the revision does not; a revision
match alone is insufficient. GET and POST dispatch only with the admitted
request-local snapshot, not an adapter acquired before admission.
Keep safe read retries, but after an ambiguous authorization dispatch do
not replay the write on the same or another backend without evidence that
the prior attempt was not applied.

## Phases and Checkpoints

- **Phase 0 — Research**: [Decisions and timing budget](research.md).
- **Phase 1 — Design**: [Data model](data-model.md),
  [behavior contract](contracts/portal-and-settings.md) and
  [validation guide](quickstart.md). No new agent technologies.
- **Phase 2 — Handoff**: Generate `tasks.md` separately. Preserve the
  following independently testable implementation increments. End each with
  its automated checks green before manual validation or the next increment:
  1. In Foundation Red, run real DB-backed routes in overlapping app
     lifespans and verify the isolation test fails on pre-T008 behavior.
     Require each app to use its own engine and remain usable after the
     other app shuts down.
     Then implement atomic generation/intent persistence and scoped
     migration, wire app-local DB ownership, and add the guest watcher,
     supported guest-side checks, and independent admin display
     (FR-001–004, FR-007). Check applied-but-unverified status on both backends
     before any guest authorization is attempted.
  2. Fail-closed unified authorization, confirmed grants and atomic voucher
     use; add retry, concurrency, refusal and audit assertions (FR-002,
     FR-005–006, FR-008). The watcher and request fence ship together.
  3. Run real-route propagation, compatibility, latency and isolation gates
     (SC-001–004); update operator docs that currently prescribe a restart.

## Complexity Tracking

No constitution violations or design exceptions.
