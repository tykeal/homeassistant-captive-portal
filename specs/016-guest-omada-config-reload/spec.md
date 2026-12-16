SPDX-FileCopyrightText: 2026 Andrew Grimberg
SPDX-License-Identifier: Apache-2.0

# Feature Specification: Guest Omada Configuration Reload

**Feature Branch**: `016-guest-omada-config-reload`
**Created**: 2026-12-16
**Status**: Draft
**Input**: [Issue #231](https://github.com/tykeal/homeassistant-captive-portal/issues/231) — apply saved Omada settings to the independent guest listener without a restart, and distinguish an admin connection test from actual guest authorization readiness.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Apply Omada Settings Without Restarting (Priority: P1)

An operator sets up Omada for the first time, corrects a broken configuration,
or changes a working configuration. The running guest listener takes up the
latest saved settings without a service restart. The operator can also disable
Omada for new guest authorizations without restarting.

**Why this priority**: A successful save must change which settings govern
guest Wi-Fi; restarting the add-on is disruptive and does not undo prior false
successes.

**Independent Test**: Keep the admin app and guest listener running separately.
Save a working configuration from an unconfigured state, correct a broken
configuration, switch between working configurations, and disable Omada. For
each case, exercise booking and voucher authorization with eligible test codes
and observe which controller receives the guest authorization, if any.

**Acceptance Scenarios**:

1. **Given** a running guest listener without Omada settings, **When** the
   operator saves the first working configuration, **Then** the guest listener
   uses it for eligible booking and voucher submissions within 25 seconds,
   without restarting either service.
2. **Given** broken credentials, controller, or site settings, **When** a
   working correction is saved, **Then** new eligible attempts succeed through
   the corrected configuration without a restart.
3. **Given** a working configuration, **When** a different working
   configuration is saved, **Then** attempts begun after that save never use
   the superseded settings and succeed through the new settings once ready.
4. **Given** Omada is in use, **When** the operator saves a valid change that
   disables it, **Then** attempts begun after that save do not use the former
   configuration, guest readiness settles on Disabled within 25 seconds, and
   neither kind of submission claims to grant Wi-Fi access.

---

### User Story 2 - See What Is Ready for Guests (Priority: P1)

An operator viewing Omada settings can tell whether a connection test by the
admin app passed and, separately, whether the running guest listener is ready
to authorize guests using the latest saved settings.

**Why this priority**: An admin-side probe can succeed while the guest listener
is still applying a change or cannot use it.

**Independent Test**: Save settings with a successful admin test while holding
guest adoption pending, then make the controller usable from the guest side.
Repeat with a guest-side failure while the admin test still passes. Observe the
two status indicators independently.

**Acceptance Scenarios**:

1. **Given** an admin test passes, **When** the running guest listener has not
   adopted the latest save, **Then** settings distinguish the passing test from
   Pending guest readiness and do not claim guests can get online.
2. **Given** the guest listener has adopted the latest save and can authorize
   through it, **When** the operator views settings, **Then** guest status is
   Ready, identified separately from the admin test.
3. **Given** the saved settings cannot be used by the guest listener or guest
   readiness cannot be established within 25 seconds, **When** settings are
   viewed, **Then** guest status is Unavailable with a safe next step, even if
   the admin test passes.
4. **Given** Omada was never configured or was intentionally disabled,
   **When** the operator views settings after the guest state settles,
   **Then** settings show Not Configured or Disabled, respectively, and do
   not present either state as Ready.

---

### User Story 3 - Retry Safely After a Setup Delay or Failure (Priority: P1)

A guest submitting an eligible booking or voucher code during setup or an
outage sees a truthful message and can retry when service is restored. The
temporary problem does not falsely use up their opportunity to connect.

**Why this priority**: A false success can keep the device captive while also
making subsequent attempts look like duplicates.

**Independent Test**: For each code type, submit from the same device while
the latest save is pending, then while it is unusable, and finally after
recovery. Verify the guest message, grant and voucher state, and controller
outcome at each step.

**Acceptance Scenarios**:

1. **Given** the latest settings are Pending, **When** a guest submits an
   otherwise eligible booking or voucher code, **Then** the guest sees a
   temporary setup message and can retry; no connection success, active
   grant, or voucher use is recorded for the attempt.
2. **Given** the latest settings are Unavailable, or the controller refuses
   or cannot confirm the authorization, **When** the guest submits an
   otherwise eligible code, **Then** the guest sees that access could not be
   granted and is advised to retry or contact the host. The attempt does not
   activate a grant or consume a voucher use.
3. **Given** an eligible attempt was deferred or failed for either reason,
   **When** the operator corrects the settings or the controller recovers and
   the guest retries with the same still-eligible code and device, **Then**
   authorization can succeed normally without a restart, grant cleanup, or
   replacement voucher.
4. **Given** the installation has no configured controller or Omada is
   intentionally disabled, **When** a guest submits either kind of code,
   **Then** the portal makes clear that Wi-Fi cannot be granted and does not
   report a successful connection.

### Edge Cases

- **Multiple saves close together**: Readiness and new attempts follow the
  latest accepted save. An earlier save completing later must not become
  effective or be displayed as current.
- **Rejected save**: Invalid settings that are not saved do not change the
  previous guest behavior or its readiness.
- **Partial or unusable setup**: Incomplete saved settings for an intended
  controller, a failed connection, or failure of all permitted connection
  methods must not be interpreted as intentional disablement or no setup.
- **Admin probe passes but the guest controller cannot authorize**: An admin
  test alone does not establish guest readiness. A rejection of an individual
  device does not, by itself, imply a service-wide outage.
- **Connection mode changes**: After a save in automatic mode, a successful
  OpenAPI connection is preferred and an eligible legacy connection is used
  if OpenAPI is unusable. If OpenAPI is forced and fails, guest status is
  Unavailable even if legacy would work. If legacy is forced and works,
  the listener becomes Ready through legacy.
- **Existing eligibility limits**: Invalid or expired codes, disallowed
  networks, device limits, and genuine duplicate grants remain subject to
  existing policy. A temporary controller problem does not extend eligibility.
- **Requests already underway at save time**: The cutover applies to new
  attempts. Earlier attempts must still receive a confirmed controller
  authorization before reporting success; the feature does not retroactively
  revoke access already granted.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The independent guest listener MUST adopt the first saved Omada
  configuration, subsequent changes and corrections, and saved disablement
  without restarting either service. Only accepted saves change the effective
  settings; the latest accepted save wins.
- **FR-002**: Once a change is saved, new Wi-Fi authorization attempts MUST
  either use the latest saved settings or return a non-success outcome. They
  MUST NOT use superseded settings or bypass controller authorization.
- **FR-003**: The Omada settings page MUST show the admin connection-test
  result separately from effective guest readiness for the latest save. It
  MUST distinguish Pending (not yet verified or applied), Ready (applied and
  usable for guest authorization), Unavailable (known unusable or readiness
  could not be established within the convergence window), and the settled
  Not Configured and Disabled states. Unknown guest readiness MUST NOT be
  presented as Ready.
- **FR-004**: A working save or valid disablement MUST take effect, and an
  unusable save MUST be shown as Unavailable, within 25 seconds of a stable
  save on a healthy add-on. When a temporary controller outage clears and the
  saved settings work again, guest readiness MUST recover within 25 seconds
  without restart or another save.
- **FR-005**: Both booking and voucher submissions through the captive portal
  MUST report Wi-Fi success and activate a grant only after confirmation from
  the controller. Pending and Unavailable attempts MUST NOT show the success
  page, create a newly active grant, block a retry as a duplicate, or consume a
  voucher use. The operator and guest MUST receive actionable messages without
  disclosure of credentials or raw controller errors.
- **FR-006**: Explicitly disabling Omada MUST stop new authorizations against
  the former controller. When disabled or not configured, the portal MUST NOT
  claim to provide Wi-Fi or activate a network grant. Existing non-network
  functions, such as managing vouchers and grants, MUST remain available.
- **FR-007**: Reload and recovery MUST preserve supported Omada compatibility:
  automatic selection prefers usable OpenAPI and falls back to legacy when
  eligible under existing rules; forced OpenAPI does not fall back, and forced
  legacy continues to use legacy. Fallback uses only the latest saved
  settings.
- **FR-008**: Existing booking and voucher eligibility, authorization
  safeguards, and successful guest flows MUST remain unchanged where the
  controller confirms access. Controller-related deferrals and failures MUST
  be distinguishable from successes in audit records without disclosing
  credentials.

### Key Entities

- **Saved Omada settings**: The operator's latest accepted configuration, its
  intended use or disablement, controller and site, and connection mode.
- **Guest readiness**: Whether the independent guest listener can authorize
  using the saved settings, distinct from the admin connection test.
- **Guest access grant**: The authorization for a device using a booking or
  voucher; an active grant represents confirmed controller authorization for
  new captive-portal attempts covered by this feature.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: In every first-setup, correction, working-configuration switch,
  and disablement acceptance case, the running guest listener reflects the
  latest stable save within 25 seconds, with zero service restarts and zero
  newly started attempts sent using superseded settings.
- **SC-002**: Every settings acceptance case displays the expected guest
  state independently of the admin test, including a passing admin test
  paired with Pending and with Unavailable. A failed adoption does not leave
  the page showing Pending beyond 25 seconds.
- **SC-003**: Across both code types, zero attempts without controller
  confirmation report a Wi-Fi success, create a false active grant, or
  consume a voucher use. Every still-eligible failed or deferred test
  attempt can succeed on retry after recovery without deleting a grant or
  replacing a code. In outage-recovery cases, guest readiness returns within
  25 seconds of restored controller availability.
- **SC-004**: All controller-mode acceptance cases pass: automatic OpenAPI
  success, automatic legacy fallback, forced OpenAPI with no fallback, and
  forced legacy. The existing voucher redemption baseline remains at or below
  800 ms at the 95th percentile with 50 concurrent requests in steady state.

## Assumptions

- The 25-second window uses the project's existing controller-propagation
  budget. It is measured from the latest accepted save not superseded during
  the window; becoming Unavailable within the window does not require an
  unreachable controller to recover within it.
- The [troubleshooting guide](../../docs/troubleshooting.md#q-can-i-run-the-portal-without-the-omada-controller)
  documents that Omada is required to grant Wi-Fi. The existing ability to
  accept codes or create records without a controller is not a supported
  network-access mode.
- Scope covers the captive portal's network authorization for both code types
  and operator-visible Omada status. The separate programmatic booking
  record interface and unrelated settings, expiry, and revocation behavior
  are not redesigned.
- Repair or reclassification of already-stored stale `ACTIVE` grants,
  recovery of already-consumed voucher uses, and a `support/v0.4` backport are
  out of scope.
