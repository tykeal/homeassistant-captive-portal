SPDX-FileCopyrightText: 2026 Andrew Grimberg
SPDX-License-Identifier: Apache-2.0

# Feature Specification: Guest Omada Configuration Reload

**Feature Branch**: `016-guest-omada-config-reload`
**Created**: 2026-12-16
**Status**: Draft
**Input**: [Issue #231](https://github.com/tykeal/homeassistant-captive-portal/issues/231) — apply saved Omada settings to the independent guest listener without a restart, and distinguish the admin connection test, guest settings adoption, and confirmed guest access.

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
   applies it and passes supported guest-side connection and authentication
   checks within 25 seconds on a healthy add-on, without restarting either
   service. Eligible booking and voucher submissions can then attempt
   authorization.
2. **Given** broken credentials, controller, or site settings, **When** a
   working correction is saved, **Then** the listener applies and checks it
   within the same window, and new eligible attempts succeed only if the
   backend confirms authorization.
3. **Given** a working configuration, **When** a different working
   configuration is saved, **Then** attempts begun after that save never use
   the superseded settings and can attempt authorization once the new
   settings are applied and pass guest-side checks.
4. **Given** Omada is in use, **When** the operator saves a valid change that
   disables it, **Then** attempts begun after that save do not use the former
   configuration, guest status settles on Disabled within 25 seconds, and
   neither kind of submission claims to grant Wi-Fi access.

---

### User Story 2 - Distinguish Applied Settings From Confirmed Access (Priority: P1)

An operator viewing Omada settings can tell whether a connection test by the
admin app passed, whether the guest listener applied and checked the latest
saved settings, and whether a real guest authorization has been confirmed
under those settings.

**Why this priority**: An admin-side probe can succeed while the guest listener
is still applying a change or cannot use it.

**Independent Test**: Save settings with a successful admin test while holding
guest adoption pending, then let guest-side checks pass. Observe guest status
before and after a confirmed authorization. Repeat with a guest-side failure
while the admin test still passes, then recover without another save.

**Acceptance Scenarios**:

1. **Given** an admin test passes, **When** the running guest listener has not
   adopted the latest save, **Then** settings distinguish the passing test from
   Pending guest status and do not claim guests can get online.
2. **Given** the guest listener has applied and checked the latest save,
   **When** no real guest authorization has been confirmed for that runtime
   generation, **Then** guest status shows “Settings applied; guest access
   not yet verified”, regardless of the admin test.
3. **Given** an eligible guest request receives positive backend confirmation
   for that generation, **When** the operator views settings, **Then** guest
   status indicates confirmed guest access without promising that other
   devices or future attempts will be authorized.
4. **Given** the saved settings fail guest-side checks or do not pass within
   25 seconds, **When** settings are viewed, **Then** guest status is
   Unavailable with a safe next step, even if the admin test passes. When
   service recovers, guest-side checks pass within 25 seconds on a healthy
   add-on. Status shows applied but unverified until a real guest
   authorization is confirmed for the recovered generation.
5. **Given** Omada was never configured or was intentionally disabled,
   **When** the operator views settings after the guest state settles,
   **Then** settings show Not Configured or Disabled, respectively, and do
   not claim guest access.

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
   report success, activate a network grant, or consume a voucher use.

### Edge Cases

- **Multiple saves close together**: Guest status and new attempts follow
  the latest accepted save. Late checks or authorizations from an older
  runtime generation must not establish the current status.
- **Rejected save**: Invalid settings that are not saved do not change the
  previous guest behavior or status.
- **Partial or unusable setup**: Incomplete saved settings for an intended
  controller, a failed connection, or failure of all permitted connection
  methods must not be interpreted as intentional disablement or no setup.
- **Checks pass but authorization is denied**: Neither an admin test nor
  guest-side connection and authentication checks prove permission to
  authorize guests. A denial for an individual device is not confirmation
  and does not, by itself, imply a service-wide outage.
- **Recovery**: A known outage invalidates prior confirmation. Status remains
  Unavailable while the guest listener rechecks the settings, then shows
  applied but unverified unless access is confirmed in the recovered runtime
  generation. A late result from before the outage cannot restore confirmation.
- **Connection mode changes**: After a save in automatic mode, a successful
  OpenAPI connection is preferred and an eligible legacy connection is used
  if OpenAPI is unusable. If OpenAPI is forced and fails, guest status is
  Unavailable even if legacy would work. If legacy is forced and works,
  the listener applies and checks settings through legacy; it still needs a
  real guest authorization to confirm access.
- **Existing eligibility limits**: Invalid or expired codes, disallowed
  networks, device limits, and genuine duplicate grants remain subject to
  existing policy. A temporary controller problem does not extend eligibility.
- **Requests already underway at save time**: The cutover applies to new
  attempts. Earlier attempts must still receive a confirmed controller
  authorization before reporting success for that attempt. Their results
  cannot verify newer settings; the feature does not retroactively revoke
  access already granted.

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
  result separately from guest status for the latest save. It MUST distinguish
  Pending (application or guest-side checks still in progress), Unavailable
  (known unusable or application and checks did not complete successfully
  within the convergence window), Not Configured, Disabled, “Settings applied;
  guest access not yet verified”, and confirmed guest access. Only positive
  backend confirmation of a real guest authorization for the current runtime
  generation establishes confirmed access. The status MUST indicate a
  confirmed authorization, not a guarantee of authorization for every guest.
  A new save or known outage MUST invalidate any prior confirmation; the
  listener MUST NOT carry it into the new generation.
- **FR-004**: On a healthy add-on, the guest listener MUST apply the latest
  stable enabled settings and pass supported guest-side connection and
  authentication checks within 25 seconds of a working save or restoration
  of controller service, without restart or another save. It MUST settle as
  Disabled for valid disablement or Unavailable for an unusable save within
  25 seconds of that save. Checks MUST NOT use unsupported permission probes
  or be taken as proof of permission to authorize guests. A successful real
  guest authorization is not required within the 25-second window.
- **FR-005**: The captive portal MUST allow eligible booking and voucher
  submissions to attempt authorization when the current settings are applied
  and checked, even before guest access is verified. It MUST report Wi-Fi
  success, activate a grant, and consume a voucher use (if applicable) only
  after positive backend confirmation for that attempt. Pending and
  Unavailable states MUST fail closed; denied or unconfirmed attempts MUST
  NOT prevent a still-eligible retry by creating a duplicate grant or using
  up a voucher. The operator and guest MUST receive actionable messages
  without disclosure of credentials or raw controller errors.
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
- **FR-009**: A captive write MUST have durable cleanup evidence before
  dispatch. If the controller confirms authorization but the portal cannot
  finalize it, cleanup MUST retry on the pinned controller, backend, and
  site after restart. A pending cleanup MUST NOT interrupt a newer valid
  authorization or an in-flight captive reservation on the same device.
  Once cleanup claims a device, neither listener may start a conflicting
  authorization until revocation is confirmed. Disable stops new admissions
  but MUST NOT discard the credentials needed for expiry or revocation of
  existing access. Persist only encrypted credentials for this work.

### Key Entities

- **Saved Omada settings**: The operator's latest accepted configuration, its
  intended use or disablement, controller and site, and connection mode.
- **Guest status**: What the independent guest listener has applied and
  checked and what it has confirmed through actual guest authorization,
  distinct from the admin connection test.
- **Guest runtime generation**: One period of use of the applied settings.
  A new generation is established when the listener applies a new save or
  recovers from an outage; confirmation does not transfer between generations.
- **Guest access grant**: The authorization for a device using a booking or
  voucher; an active grant represents confirmed controller authorization for
  new captive-portal attempts covered by this feature.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: In every first-setup, correction, working-configuration switch,
  and disablement acceptance case on a healthy add-on, the running guest
  listener applies the latest stable save and passes supported guest-side
  checks or settles as Disabled within 25 seconds, with zero service restarts
  and zero newly started attempts sent using superseded settings.
- **SC-002**: Every settings acceptance case displays the expected guest
  state independently of the admin test. A failed adoption settles as
  Unavailable within 25 seconds. Passing guest-side checks without a guest
  request shows applied but unverified. A delayed result from an earlier
  generation never verifies the current one. Only positive backend
  confirmation for the current generation changes that status to confirmed.
  An individual denial alone does not mark the service Unavailable.
- **SC-003**: Across both code types, zero attempts without controller
  confirmation report a Wi-Fi success, create a false active grant, or
  consume a voucher use. Every still-eligible failed or deferred test
  attempt can succeed on retry after recovery without deleting a grant or
  replacing a code. In outage-recovery cases on a healthy add-on, settings
  pass guest-side checks and can be used again within 25 seconds of restored
  controller availability, without retaining pre-outage confirmation or
  waiting for a real guest authorization.
- **SC-004**: All controller-mode acceptance cases pass: automatic OpenAPI
  success, automatic legacy fallback, forced OpenAPI with no fallback, and
  forced legacy. The existing voucher redemption baseline remains at or below
  800 ms at the 95th percentile with 50 concurrent requests in steady state.

## Assumptions

- The 25-second window uses the project's existing controller-propagation
  budget. It is measured from the latest accepted save not superseded during
  the window or from restoration of controller availability. It covers
  settings adoption and supported guest-side checks, not guest authorization
  or the duration of a controller outage.
- The [troubleshooting guide](../../docs/troubleshooting.md#q-can-i-run-the-portal-without-the-omada-controller)
  documents that Omada is required to grant Wi-Fi. The existing ability to
  accept codes or create records without a controller is not a supported
  network-access mode.
- Scope covers the captive portal's network authorization for both code types
  and operator-visible Omada status. The separate programmatic booking
  record interface and unrelated settings, expiry, and revocation behavior
  are not redesigned. Normal expiry and operator revocation preserve the
  pinned target for new captive grants. Earlier records without pins use
  the last enabled settings while disabled; their historical controller
  and site cannot be inferred if they differ from those settings.
- Repair or reclassification of already-stored stale `ACTIVE` grants,
  recovery of already-consumed voucher uses, and a `support/v0.4` backport are
  out of scope.
