<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Feature Specification: Admin Account Management

**Feature Branch**: `017-admin-account-management`\
**Created**: 2026-12-17\
**Status**: Draft\
**Input**: [Issue #232](https://github.com/tykeal/homeassistant-captive-portal/issues/232)
and operator requirements for account administration and password rotation.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Change my password (Priority: P1)

A signed-in staff user, regardless of role, can change their own password
from the admin interface without asking another administrator.

**Why this priority**: Staff need to rotate credentials without reinstalling
the add-on or sharing passwords.

**Independent Test**: Use an existing staff account and two signed-in
sessions; change its password and verify that only a fresh sign-in with
the new password succeeds.

**Acceptance Scenarios**:

1. **Given** an active staff account, **When** its owner supplies the correct
   current password and an acceptable new password, **Then** the password
   changes, all its sessions end, and the owner is prompted to sign in again.
2. **Given** a signed-in owner, **When** the current password is incorrect,
   the proposed password is unchanged, or it fails policy, **Then** the
   owner sees safe, actionable feedback and neither the password nor the
   sessions change.
3. **Given** a signed-out user or an invalid request authenticity check,
   **When** a password change is submitted, **Then** it is denied and
   the account is unchanged.
4. **Given** an administrator using general account editing, **When** a
   password is included with other edits, **Then** the entire edit is
   rejected and no values change.

### User Story 2 - Manage staff accounts (Priority: P1)

An administrator opens Accounts from the admin navigation to see staff
accounts and their roles, status, and most recent successful sign-in. They
can create accounts, edit contact email and role, deactivate or reactivate
accounts, and permanently remove another account when appropriate.

**Why this priority**: Operators need to onboard and offboard staff through
the add-on, without manual account calls or a reinstall.

**Independent Test**: With two administrators, create a staff account,
sign in as that user, then edit, deactivate, reactivate, and remove it.
Verify that an active non-admin can change their own password but cannot
use account management in either interface.

**Acceptance Scenarios**:

1. **Given** an active administrator, **When** they create an account with
   unique details, an explicit supported role, and an acceptable initial
   password, **Then** it appears active and its last sign-in reads
   "Never recorded" until that user signs in successfully.
2. **Given** a previously recorded sign-in, **When** the user signs in
   successfully again through the interface or direct sign-in operation,
   **Then** Accounts shows the latest successful sign-in in UTC. A failed
   sign-in does not change it.
3. **Given** a staff account with more than one live session, **When** it
   is deactivated, **Then** new sign-ins and subsequent protected requests
   from its old sessions are denied. After reactivation, only a fresh
   sign-in restores access.
4. **Given** an administrator editing an account, **When** they change its
   email or assign a valid role, **Then** the saved values are visible and
   subsequent requests reflect the current role.
5. **Given** an authorized administrator reviewing removal of another
   account, **When** they cancel, **Then** it is unchanged; **When** they
   confirm and removal is allowed, **Then** the account disappears, its old
   sessions cannot be used, and the removal remains auditable.
6. **Given** a signed-out, inactive, or non-admin caller, or a mutation
   without valid request authenticity protection, **When** they request
   account management, **Then** no unauthorized account data is returned
   and no account changes are made.

### User Story 3 - Keep the installation manageable (Priority: P1)

An administrator can safely adjust accounts without losing the last active
administrator, and can trace security-relevant changes without exposing
credentials.

**Why this priority**: Routine account changes and upgrades must not create
an administrative lockout or leak secrets.

**Independent Test**: Start with one active administrator and attempt every
operation that would remove that status. Repeat with two administrators
making competing changes and inspect the resulting audit records.

**Acceptance Scenarios**:

1. **Given** a single active administrator, **When** a change would
   deactivate, demote, or remove that account, **Then** the change is refused
   with an actionable explanation and an active administrator remains.
2. **Given** two active administrators, **When** competing changes would
   leave neither active with the admin role, **Then** only changes that
   preserve at least one active administrator succeed.
3. **Given** successful creation, profile or role edits, deactivation,
   reactivation, removal, and password rotation, **When** the audit trail
   is inspected, **Then** each event shows who did what, to which account,
   when, and with what outcome, without revealing credentials.
4. **Given** a new installation or a working upgraded installation,
   **When** an operator opens the add-on through a supported deployment
   entry point, **Then** first-run setup or existing sign-in still works
   as appropriate, and existing non-account feature permissions are
   unchanged for active users.

### Edge Cases

- Duplicate username or email at creation, duplicate email when editing,
  unknown account, invalid or omitted creation role, and missing required
  input: reject the operation without partial changes.
- If account status, role, or current credential changes while a sensitive
  request is being processed, do not accept a mutation using stale
  authorization or stale current-password verification.
- If an account mutation cannot be durably audited, it must not be reported
  as successful or leave a committed account change without its audit event.
- Deactivating or removing an account ends its access even on pages that
  previously needed only a signed-in session. Reactivation or reuse of a
  removed account's username does not revive an old session.
- An inactive administrator does not count towards the last-active-admin
  safeguard. A previously unknown last sign-in stays "Never recorded"
  until the next successful sign-in; history is not fabricated.
- Invalid credentials and inactive sign-in attempts receive the same
  generic sign-in failure. A password rejected at bootstrap leaves setup
  available for a valid retry.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The admin interface MUST offer an Accounts navigation entry
  to active users with the `admin` role. It MUST show username, email,
  role, active status, and last successful sign-in, and support creation,
  email and role edits, deactivation, reactivation, and permanent removal
  with confirmation. Username is fixed after creation.
- **FR-002**: The Accounts interface MUST use the existing account API.
  Listing, creation, updates, and deletion MUST be authorized server-side:
  only an active signed-in user whose current role is `admin` is allowed.
  Account creation, updates, deletion, and self-service password change
  MUST enforce existing cross-site request protections. This requirement
  does not change unrelated operations or existing logout behavior.
- **FR-003**: Account creation MUST require unique username and email, an
  initial password meeting FR-006, and an explicit assignment of one of
  `viewer`, `auditor`, `operator`, or `admin`. Edits MUST validate submitted
  email and role under the same uniqueness and role rules. Unrecognized or
  empty roles MUST be rejected; omission during an edit preserves the role.
  A valid role change MUST apply to subsequent authorization decisions.
- **FR-004**: A self-service password change MUST be available in the admin
  interface and to direct callers for every active signed-in staff user.
  It MUST derive the target from the session, verify the current password,
  and require a different new password. The general account edit operation MUST
  reject a password field without modifying the account; it MUST NOT
  silently accept or perform a credential replacement. Setting the initial
  password when creating a new account is not a reset.
- **FR-005**: On successful password change, all sessions for that account,
  including the initiating session, MUST become unusable on the next
  protected request; the old password MUST no longer work. Validation or
  authorization failures MUST leave the credential and sessions unchanged.
- **FR-006**: First-run bootstrap, account creation, and self-service
  password change MUST use the same policy for new passwords: at least
  15 characters, a supported maximum of at least 64 characters, rejection
  of common, expected, and known-compromised passwords using a local
  blocklist, and no mandatory character-class combinations. Password
  entry MUST permit passphrases, paste and password managers. Unsupported
  or over-limit passwords MUST be explicitly rejected, never silently
  truncated. Existing passwords MUST NOT be revalidated against this
  policy at sign-in or during current-password verification.
- **FR-007**: Deactivated or removed accounts MUST NOT sign in or retain
  access through existing sessions. This MUST cover all protected admin
  pages and direct operations, starting with requests after the change
  succeeds. Reactivation MUST require fresh sign-in; old sessions MUST NOT
  become usable again.
- **FR-008**: Once bootstrapped, the system MUST refuse any deactivation,
  role change, or removal that would leave zero active `admin` accounts,
  including concurrent changes. Self-removal MUST remain prohibited even
  if another administrator exists. A refused operation MUST leave account
  state unchanged.
- **FR-009**: Successful staff sign-ins MUST persist and display the
  latest successful sign-in in UTC to account administrators. Failed
  sign-ins, session use, and password changes MUST NOT advance that value.
- **FR-010**: The existing audit trail MUST record first-admin setup and
  staff-account creation, email and role edits, deactivation, reactivation,
  removal, password changes, and denied account mutations. Each entry MUST
  include a timestamp, action, outcome, and identifiable actor and target
  when known; role and status changes MUST identify the old and new values.
  Events for removed accounts MUST remain attributable within the existing
  retention policy. Successful mutations MUST leave a durable audit event.
  Account and sign-in audit, other logs, and diagnostics
  MUST NOT contain passwords, password hashes, session identifiers,
  anti-forgery tokens, or raw credential submissions. Account listings and
  mutation responses MUST NOT expose passwords or hashes.
- **FR-011**: Fresh setup MUST still create the first active administrator,
  and bootstrap MUST remain unavailable once accounts exist. Upgrades MUST
  preserve account identity, credentials, roles, status and recorded
  sign-in history. Account management MUST work through supported Home
  Assistant add-on access without new external services or mandatory
  configuration. Existing permissions for active accounts outside account
  management MUST remain unchanged; guest behavior is unaffected. Any
  caller-visible account contract changes MUST be documented before release.

### Key Entities

- **Staff account**: Stable identity, username, email, assigned role,
  active status, and optional last successful sign-in time.
- **Staff session**: A signed-in context linked to one staff account,
  subject to that account's current eligibility and session revocation.
- **Account audit event**: A retained record of an action and outcome,
  linked to actor and target where known without containing credentials.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: At least 4 of 5 representative staff users complete a
  successful password change and fresh sign-in within two minutes on their
  first attempt without assistance.
- **SC-002**: At least 4 of 5 representative administrators find Accounts,
  create a staff account, and deactivate it in under three minutes without
  manually issuing account requests.
- **SC-003**: In all acceptance cases covering sign-in, protected access
  after deactivation or removal, session use after reactivation, current
  role enforcement, and competing last-administrator changes, access and
  account state match the expected outcomes with zero unauthorized changes
  or last-administrator lockouts.
- **SC-004**: In every tested fresh-setup, account-creation, and password
  change path, the same candidate passwords pass or fail the same policy;
  every required audit action appears and zero credential or session
  secrets appear in inspected logs or audit records.
- **SC-005**: Both fresh install and upgrade are verified using supported
  Home Assistant ingress; every exercised non-account permission matches
  the pre-upgrade baseline for each active role, and upgraded users can sign
  in with existing passwords regardless of the new-password minimum.

## Assumptions

- Password policy is informed by the single-factor password guidance in
  [NIST SP 800-63B-4](https://pages.nist.gov/800-63-4/sp800-63b.html#passwordver).
  There is no forced periodic rotation or forced upgrade-time password
  change. Forgotten-password recovery and administrator resets of another
  account's password are out of scope.
- The four existing role names are retained without introducing a role
  hierarchy. Assigning a non-admin role does not introduce new
  distinctions outside the account-management boundary.
- First-run setup is not a recovery path. The no-lockout safeguard starts
  from a successfully bootstrapped or already manageable installation; no
  automatic promotion of existing inactive or non-admin accounts occurs.
- Existing session timeout settings, deployment topology, and audit
  retention remain in effect. Deactivation is reversible and keeps the
  account record; removal is permanent and does not erase retained audit.
