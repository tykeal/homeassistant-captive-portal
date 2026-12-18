<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Phase 0 Research: Guest Wi-Fi Denial Copy

## Use the decision already made (FR-001–006)

**Decision**: Consume `VlanValidationResult.reason` only at the two existing
network-denial raises in `guest_authorization/bookings.py` and `vouchers.py`,
after their existing `guest.authorize` denied audit write.

**Rationale**: `GET /guest/authorize` (submission with code and CSRF token)
and `POST /guest/authorize` both reach `_process_authorization` in
`guest_authorization/orchestration.py`. Booking uses the selected
integration, then checks VLAN before booking-window and duplicate-grant
checks. Voucher uses the looked-up voucher, then checks VLAN before
eligibility/reservation or redemption. Both use `VlanValidationService`;
unrestricted settings yield `skipped`, while a restricted check with an
unusable VID yields `missing_vid` and a disallowed parsed VID yields
`vlan_mismatch`. Both denial branches currently use the same code-blaming
403 detail and write the diagnostic reason to the existing audit metadata.

**Alternatives considered**: Re-parse VID at the renderer, change service
results, or change eligibility/matching order. All would duplicate or alter
policy; an HTTP 403 by itself also cannot distinguish booking-window and
network denials.

## Reuse the error renderer; do not reuse the network-denial retry link

**Decision**: Add one small guest-presentation helper returning the existing
403 HTTP exception with a fixed, allowlisted detail and setting a
request-local suppression flag for the retry action. Default unmapped
network reasons to the spec's neutral copy. Have the guest exception handler
omit retry data for flagged errors, and the existing template omit its
action block (including its default-link fallback) only when explicitly
suppressed.

**Rationale**: `guest_errors.py` renders the same themed `guest/error.html`
for both methods on the guest listener. The existing retry query replays
network and device fields and optional continuation data; rendering it
would expose them and invite reuse of stale context. Plain, autoescaped
detail carries only safe copy, including when the same router is mounted
under the combined app's default JSON exception handler. No reason label,
trace, or input should enter the presentation context. Preserve the current
generic title, status, response formats, and other errors' retry behavior.

**Alternatives considered**: Two new pages, string matching in the
exception handler, an HTTP header or structured public detail carrying the
reason, or a link that replays the original request. These add complexity,
misclassify unrelated exceptions, leak information, or contradict the
missing-context remedy.

## Test through real routes with synthetic state

**Decision**: Use the guest app and existing test infrastructure around real
booking and voucher records. Stub only external controller boundaries for
positive controls, and inject an unfamiliar validator result only to cover
the fallback. Reuse existing pytest/HTTPX or TestClient fixture patterns.

**Rationale**: The VLAN tests primarily exercise validation results, and
the older booking and voucher route tests use the combined app. Neither
alone proves the rendered guest response. The form-flow fixtures show
guest-app startup and CSRF submission; checked-controller fixtures in
`test_guest_omada_retry.py` provide a real-route success control without
hardware. This covers the copy path with no new infrastructure.

**Alternatives considered**: Mock the entire decision branch, test only
the selector, or recreate behavior on physical hardware. Selector and
renderer unit tests complement but cannot replace the route matrix. The
change adds no I/O or dependency, so no standalone hardware or performance
baseline is needed beyond existing project gates.
