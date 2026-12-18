<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Feature Specification: Actionable Wi-Fi Denial Messages

**Feature Branch**: `018-vlan-denial-copy`\
**Created**: 2026-12-17\
**Status**: Draft\
**Input**: [#234](https://github.com/tykeal/homeassistant-captive-portal/issues/234)
requests clearer guest guidance when a booking reference or voucher is denied
by an existing network restriction.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Switch to the Guest Wi-Fi (Priority: P1)

As a guest whose device is on a network that cannot be used for this
connection, I want to know what to try before asking for a replacement code.

**Why this priority**: Blaming the code sends guests and hosts down the wrong
troubleshooting path.

**Independent Test**: Review the rendered result for a synthetic, already
classified network mismatch. No real network or booking collision is needed.

**Acceptance Scenarios**:

1. **Given** an existing network-mismatch denial for a booking reference or
   voucher, **when** either supported portal form submission displays it,
   **then** the page directs the guest to the Wi-Fi network their host provided
   and to try again, without naming that network or judging the code.
2. **Given** the same denial, **when** the page is displayed, **then** access
   remains forbidden, and the denial is recorded with its existing diagnostics
   only in restricted audit records.

### User Story 2 - Reopen from the Wi-Fi Sign-In Prompt (Priority: P1)

As a guest whose sign-in attempt lacks usable network information, I want to
know how to start a fresh sign-in instead of retrying a stale page.

**Why this priority**: Switching Wi-Fi or resubmitting the same page isn't
the first step when the portal needs a fresh Wi-Fi sign-in.

**Independent Test**: Review the rendered result for a synthetic, already
classified missing-network-information denial.

**Acceptance Scenarios**:

1. **Given** an existing missing-network-information denial for a booking
   reference or voucher, **when** either supported portal form submission
   displays it, **then** the page tells the guest to close it and reopen the
   portal from their device's Wi-Fi sign-in prompt, not a bookmark.
2. **Given** the same denial, **when** the page is displayed, **then** it
   retains the forbidden status and private audit reason; resubmitting the
   stale page is not presented as the remedy.

### User Story 3 - Keep Other Outcomes Unchanged (Priority: P2)

As a portal operator, I want the copy change to help guests recover without
changing who gets access or giving someone new ways to check guessed codes.

**Why this priority**: A message correction must not change authorization or
disclose information beyond the recovery step.

**Independent Test**: Compare representative existing outcomes and protected
audit expectations against the proposed behavior using synthetic cases only.

**Acceptance Scenarios**:

1. **Given** an existing success or a non-network error, **when** the same
   submission is evaluated, **then** its access decision, status, message,
   and retry behavior are unchanged.
2. **Given** an existing network denial, **when** the guest views its page,
   **then** only generic recovery guidance differs by network reason; the page
   does not affirm the existence, validity, type, or ownership of the code.

### Edge Cases

- An absent, blank, malformed, or out-of-range network identifier uses the
  missing-information message only if the existing checks classify it as a
  network denial for missing information.
- With no applicable network restriction, missing network information alone
  does not gain a denial or a new message.
- A bookmark or stale link is a possible cause, not a diagnosis. If the prompt
  does not appear, guests may ask their host for help; no network name or
  configuration is shown.
- An unrelated forbidden response keeps its current message. An unrecognized
  reason within a network denial uses the neutral fallback, not guessed advice.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: For an existing network-mismatch denial (`vlan_mismatch`),
  the portal MUST show: “Wi-Fi access isn't available from this connection.
  Connect to the Wi-Fi network your host provided, then try again.”
- **FR-002**: For an existing denial due to a missing or unusable network
  identifier (`missing_vid`), the portal MUST show: “Close this page and
  reopen the portal from your device's Wi-Fi sign-in prompt, not from a
  bookmark. If the prompt doesn't appear, ask your host for help.”
  No recovery action on this page may encourage retrying the stale request.
- **FR-003**: The same reason MUST yield the same guidance for booking
  references and vouchers, through both existing form submission methods
  (GET and POST). The existing themed error page, generic title, and HTTP
  403 Forbidden status MUST be preserved for network denials. If an existing
  network denial has no recognized reason, the detail MUST be neutral:
  “Wi-Fi access couldn't be completed. Ask your host for help.”
- **FR-004**: The new denial presentation MUST NOT state or explicitly
  signal credential existence, validity, type, or ownership. It MUST NOT
  expose submitted codes, network names, topology, device or network
  identifiers, configured allowlists, raw reason labels, or other internal
  diagnostics in visible content, associated page data, or recovery links.
- **FR-005**: The portal MUST choose the new guidance only after the existing
  decision has produced a network denial. It MUST NOT change credential
  lookup or matching, validation order, attempt limits, or which requests
  reach a distinguishable denial. It MUST NOT grant access, redeem a
  voucher, or create an authorization as a result of a network denial.
- **FR-006**: Existing restricted audit events for network denials MUST
  retain their outcome and diagnostic reason, and retain their existing
  access and handling safeguards. The copy change MUST NOT add logged
  credential values, duplicate denial events, or widen audit visibility.
- **FR-007**: All success and non-network error outcomes, including other
  forbidden responses, MUST keep their current status, text, retry behavior,
  and access decision.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: All eight combinations of two network denial reasons, two
  credential types, and two submission methods show the prescribed advice
  and return Forbidden without granting access.
- **SC-002**: In a copy review using mock pages, at least four of five
  representative readers identify the correct next step for both messages
  within 30 seconds per message, without inferring that they need a new code.
- **SC-003**: None of the eight denial presentations or the neutral fallback
  exposes restricted details or affirms credential validity. Each recognized
  denial retains its existing private diagnostic reason without a duplicate
  event.
- **SC-004**: Every case in a representative comparison set covering permitted
  access, no applicable restriction, rejected codes, unrelated forbidden
  responses, and attempt limits retains its prior decision, status, and
  guest-facing message.

## Assumptions

- The existing network restriction check supplies the denial reason. Guest
  instructions refer to the network information already provided by the
  host; no deployment-specific network names are needed.
- [#233](https://github.com/tykeal/homeassistant-captive-portal/issues/233)
  provides historical booking-matching context. The current matching behavior
  is the baseline; collision handling is not part of this feature.
- This is a guest-facing presentation change only. Enforcement, audit policy,
  other portal flows, and backports are out of scope. Acceptance uses synthetic
  outcomes and mock pages, not reproduction of a past incident or exploit.
