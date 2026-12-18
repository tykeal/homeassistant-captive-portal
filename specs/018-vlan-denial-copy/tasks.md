<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Tasks: Actionable Wi-Fi Denial Messages

**Input**: [Spec](spec.md), [plan](plan.md), [contract](contracts/guest-network-denial.md),
[research](research.md), [data model](data-model.md), and [quickstart](quickstart.md)
for [#234](https://github.com/tykeal/homeassistant-captive-portal/issues/234).
Paths below are relative to the repo root. Use synthetic records only.

## Single Implementation Phase

Setup, baseline, story checks, and final validation are ordered steps
within this one copy-only phase, not separate phases. The phase checkpoint
requires green CI at T016, followed by SC-002 validation at T017 before merge.

### Setup

- [X] T001 Sync the existing Python 3.12+ environment with `uv sync --project addon --all-extras --locked` using `addon/pyproject.toml` and `addon/uv.lock`; add no dependencies or infrastructure.

### Baseline

- [X] T002 Before production edits, run the existing guest form, error, authorization, controller retry, and VLAN suites per `specs/018-vlan-denial-copy/quickstart.md`. Pin a permitted submission and an unrestricted submission with missing VID in `tests/integration/test_guest_omada_retry.py` using existing checked-controller fixtures. In `tests/integration/test_guest_portal_form_flow.py`, retain or add real-route controls for unknown booking, invalid/unknown voucher as applicable, out-of-window booking 403, and attempt-limit denial. Record and assert baseline access, status, detail, retry behavior (including any preserved query), and applicable accounting/audit; these controls must pass unchanged before the Reds.

### US1 — Switch to the Guest Wi-Fi (P1)

**Goal**: Tell guests to switch to the Wi-Fi their host provided, without confirming their code or disclosing network details.
**Independent test**: For mismatches, both credentials on both form methods yield the exact FR-001 guidance in themed HTML 403, no retry action or access, and one unchanged private denial event.

The shared Reds cover US2 and the fallback here as well: both exits will use the
same selector and renderer, so none of those cases may get incidental Green
before its Red is observed.

#### Red

- [X] T003 [P] [US1] In `tests/unit/test_guest_error_handler.py`, pin the selector's two literal contract messages and absent/unknown fallback. Test request-local retry suppression (including the template's default link), themed HTML 403 and generic title, and unchanged retry URLs/default link for unflagged errors, including an unrelated 403.
- [X] T004 [P] [US1] In `tests/integration/test_guest_portal_form_flow.py`, parameterize real guest-listener `GET /guest/authorize` query and `POST /guest/authorize` form submissions across mismatch/missing VID × booking/voucher. Take CSRF from the rendered form, use valid synthetic device context, seed an in-window booking and integration or an unactivated `UNUSED` voucher with capacity, and set a nonempty allowlist on the relevant record. Submit a disallowed VID or omit it; keep real lookup and validation. Exercise fallback at the same exits by substituting only an already-denied validation result with an unknown reason.
- [X] T005 [P] [US1] In `tests/integration/test_guest_authorization_flow_booking.py`, pin real combined-app HTTP 403 responses for mismatch, missing VID, and neutral fallback: unchanged JSON shape, exact safe `detail`, and no serialized diagnostics. Inject only the unknown reason on an already-denied validation result.
- [X] T006 [US1] Finish the shared guest assertions in `tests/integration/test_guest_portal_form_flow.py`: compare decoded detail exactly to the contract; assert themed HTML 403, the existing generic title, no redirect, and no retry action, fallback link, or hidden retry payload. Check body, page data, and links for no code/credential confirmation, submitted identifiers, topology, continuation URL, or raw reasons/audit fields. Assert no controller authorization, grant, reservation, or voucher use/activation change, and exactly one existing restricted `guest.authorize` denial event with the matching diagnostic. Run T003–T006 against baseline before production edits; confirm the new expectations fail because of missing copy/renderer behavior, not broken fixtures.

#### Green

- [X] T007 [US1] In `addon/src/captive_portal/guest_errors.py`, implement a typed, documented presentation helper for already-denied results: set a request-local retry suppression flag and return HTTP 403 with only the exact fixed contract detail for `vlan_mismatch`, `missing_vid`, or absent/unknown reason.
- [X] T008 [US1] In `addon/src/captive_portal/guest_errors.py` and `addon/src/captive_portal/web/templates/guest/error.html`, omit retry data and the entire action block (including its default-link fallback) only when explicitly flagged. Keep detail autoescaped, the generic title, existing status and theme, and unflagged retry behavior.
- [X] T009 [P] [US1] In `addon/src/captive_portal/api/routes/guest_authorization/bookings.py`, use the helper only in the existing booking VLAN denial exit, after its audit write; preserve selected-integration matching, validation order, and audit fields.
- [X] T010 [P] [US1] In `addon/src/captive_portal/api/routes/guest_authorization/vouchers.py`, use the helper only in the existing voucher VLAN denial exit, after its audit write; preserve lookup, validation order, audit fields, and voucher state.
- [X] T011 [US1] Rerun the shared unit, guest-form, and combined-app cases in T003–T006 using `specs/018-vlan-denial-copy/quickstart.md`; verify all Reds are Green and the four mismatch cases meet the independent test above.

### US2 — Reopen from the Wi-Fi Sign-In Prompt (P1)

**Goal**: Tell guests to close the stale page and reopen from their device's
Wi-Fi sign-in prompt, not a bookmark; ask the host if the prompt is absent.
**Independent test**: For missing VID, both credentials on both form methods
yield exact FR-002 copy in themed HTML 403, no stale resubmission or access,
and one unchanged private denial event.

- [X] T012 [P] [US2] Verify the four missing-VID cases of the shared Red-to-Green matrix in `tests/integration/test_guest_portal_form_flow.py` meet the independent test above; do not add a separate route or policy path.
- [X] T013 [P] [US2] Verify existing parsing coverage for absent, blank, malformed, and out-of-range VID in `tests/unit/services/test_vlan_validation_service.py`; add any missing classification cases there without repeating the full form matrix or changing parsing.

### US3 — Keep Other Outcomes Unchanged (P2)

**Goal**: Preserve access decisions and all unrelated responses. Only existing
network denials receive the new presentation, with neutral copy for an
unrecognized reason.
**Independent test**: Compare synthetic allowed and unrestricted/missing-VID
requests, rejected credentials, unrelated 403s, and attempt limits with the
baseline; verify fallback discloses no credential or network details.

- [X] T014 [P] [US3] Rerun T002's permitted and unrestricted/missing-VID controls unchanged in `tests/integration/test_guest_omada_retry.py`; confirm identical access, success responses, and accounting.
- [X] T015 [P] [US3] Rerun T002's rejection, unrelated 403, and attempt-limit controls unchanged in `tests/integration/test_guest_portal_form_flow.py`. Rerun the shared fallback cases and confirm no disclosure, state change, or duplicate audit. Leave form-only GET, `/guest/error`, and the separate booking JSON API unchanged.

### Phase Checkpoint: Polish and Gates

- [X] T016 Run the focused and full pytest/coverage suites, Ruff, mypy, and configured hooks per `specs/018-vlan-denial-copy/quickstart.md`; maintain baseline coverage and the 99% floor. Refactor only within the presentation change while keeping tests Green. Require green CI including existing build and performance gates; no new lab run or benchmark.
- [ ] T017 After green CI, follow `specs/018-vlan-denial-copy/quickstart.md` for SC-002: show both synthetic pages to the same five readers; at least four must identify both correct next steps within 30 seconds per message without assuming a replacement code. Record aggregate counts and times only.

## Dependencies and Parallel Work

- `T001 → T002 → (T003 ∥ T004 ∥ T005) → T006 → T007 → T008 → (T009 ∥ T010) → T011`.
- US2 shares US1's Green path: `T011 → (T012 ∥ T013)`. Its two checks touch different test files.
- US3 controls are independently testable against T002; after the shared implementation and US2 checks, run `T014 ∥ T015` in separate files. The fallback verification in T015 depends on T011. Finish with `T016 → T017`.

## Implementation Strategy

Check US1 first, then verify US2 and US3 independently within the same phase.
Ship both P1 experiences together as one copy-only increment after regression
and review gates. Do not change authorization, validation, audit policy, data
models, routes, or dependencies. Keep later task-checkoff commits separate from
functional work. No backport or adjacent feature work.
