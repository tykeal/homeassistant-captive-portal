<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Phase 1 Data Model: Admin Account Management

## Staff account (`AdminUser`)

| Field | Rule |
|---|---|
| `id` | Existing UUID, immutable; never reuse on username recreation. |
| `username`, `email` | Username fixed, required, nonblank, at most 64 characters, exact unique comparison. Email uses existing `EmailStr` validation, at most 255 characters after validation, exact stored comparison. Require uniqueness on create and on email changes. Preserve historical duplicates and permit unrelated edits to those rows. |
| `role`, `active` | Four existing enum members; create explicitly assigns a role and starts active. Bootstrap alone assigns `admin` to the first account. Both fields are required when supplied; null is not a transition. |
| `password_hash` | Private Argon2id PHC string; only bootstrap, creation and verified self-rotation write it. |
| `created_utc`, `last_login_utc` | Existing fields. New records have null last sign-in; successful login writes the later of previous and current UTC under lock. Treat legacy naive SQLite timestamps as UTC when serializing; do not synthesize history. |
| `version` | Existing counter; increment on role, status and credential changes. Snapshot/recheck for sensitive mutations; do not advance on login timestamps. |
| `session_generation` | Add non-null integer with default `1` for existing and new rows; increment on active-to-inactive and successful rotation. Never reset on reactivation. |

Transition checks (including self-removal denial, even with other admins)
run against locked current rows. Refuse demotion, deactivation or removal
of an active admin if there is no *other* active admin; inactive admins
do not count. A combined edit is one decision against the proposed final
state. No automatic promotion on upgrade and no new bootstrap path when
any account already exists. Identical accepted profile values are a
successful no-op; record the operation without inventing field changes.

## Live session (`SessionStore` / `SessionData`)

Keep the opaque cookie ID, account UUID, generation, creation/activity and
expiry timestamps in memory. Never serialize the store or put password
hashes or roles in it. Expired, missing, inactive and generation-mismatched
records are ineligible; evict invalid records without renewing activity.
Publish only the active principal snapshot to downstream auth consumers
(UUID, role, revision and generation, no hash); a role change takes effect
at the next protected request without rotating the cookie.

For account mutations, also recheck store membership/expiry and
UUID/generation/authorization revision with the locked actor record.
For rotation, verify the current password and hash the candidate off-loop
before the writer; inside the writer additionally compare the stored hash to
the verified snapshot. If it changed or the actor/session is no longer
eligible, reject rather than retrying stale authorization. Requests begun
after a committed revocation cannot authorize; do not promise to undo
already authorized, unrelated operations in flight.

Serialize the short final DB operation plus store publication/purge locally
so a finalized login cannot insert an old-generation entry after local
cleanup. Use the durable generation check even if a different store or a
cancelled request missed cleanup. Keep store checks and modifications
thread-safe if called from worker threads, without holding store locks while
waiting for SQLite or Argon2. If a cookie was deleted during the off-loop
read, do not republish request identity. Await the finalizer through
cancellation; avoid retaining an unreturned login session where cancellation
is observed, and reap expired entries with the existing store cleanup.
Password change and self-deactivation clear the initiating session/CSRF
cookies after commit; demotion alone does not.

## Account audit (`AuditLog`)

- Actions: `admin.bootstrap`, `admin.account.create`, `admin.account.update`,
  `admin.account.deactivate`, `admin.account.reactivate`,
  `admin.account.delete`, `admin.password.change`, and existing `admin.login`.
  Combined role/status edits can emit separate events in the same commit.
- Existing timestamp/outcome and actor/role snapshot fields; target type
  `admin_account` with stable UUID when known. Include in metadata actor UUID,
  target username snapshot when known, changed-field names, old/new role or
  status and fixed reason codes, as appropriate. Do not record email values
  in metadata. No foreign key tying audit retention to target existence.
- Use a fixed unauthenticated/unknown actor marker when no account can be
  established; do not echo failed username submissions. For a known login
  target use stored UUID/username rather than a session ID. Bad CSRF,
  validation/parse, authorization and business-rule denials produce safe
  denied events, including known actor/target when available without
  disclosing them in the response. No raw request, exception payload or
  SQL bindings in logs or diagnostics. If denial recording itself is
  unavailable, emit a sanitized operational error without mutating state.

## Upgrade

Use the existing startup migration transaction. Add the generation column
idempotently; keep IDs, `version`, hashes, roles, active state and history.
Scrub historical `admin.login` records whose target was a live session:
clear the token-bearing target ID, retain actor/time/outcome, and do not
reassign old events by username. This is safe across restarts and does not
extend audit retention. Sessions already end on process restart; no new
session table backfill. Verify old schema, repeat startup, existing legacy
credentials and history, unknown login history, no-admin existing databases,
and future account recreation.
