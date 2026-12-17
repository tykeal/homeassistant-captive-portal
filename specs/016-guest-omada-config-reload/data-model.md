SPDX-FileCopyrightText: 2026 Andrew Grimberg
SPDX-License-Identifier: Apache-2.0

# Phase 1 Data Model: Guest Omada Configuration Reload

## Saved Omada settings (`OmadaConfig`, id `1`)

| Field | Rule |
|---|---|
| Existing controller URL, ID, site, TLS, credentials and mode | Keep current normalization, encryption, validation, defaults, migration-only inputs and mode rules. Do not copy credential fields into status. |
| `settings_revision` | DB-assigned monotonic integer, incremented in the same short write transaction as every accepted save or actual startup import; serialize before reading preserved fields. |
| `accepted_utc` | UTC timestamp for that atomic revision; taken in the short commit path, not after the probe. Used independently of guest status to bound Pending. |
| `intent` | Unset, enabled or disabled. Backfill upgrade rows without guessing explicit disable from empty or partial data. No URL/credentials/nondefault connection selection denotes unset; otherwise incomplete intended data is Unavailable. A default-only row created on GET does not count as a save. |

Use the existing lightweight schema upgrade path. Make integration startup
idempotent and safe if both processes first initialize the same file.
Do not treat a rejected save as a revision or overwrite retained secrets
with stale form snapshots. A successfully persisted but unverified enabled
save is still accepted. Do not replay old startup configuration over any
accepted UI save, including disablement.

## Guest status report (private singleton)

| Field | Rule |
|---|---|
| `settings_revision` | Committed configuration revision (absent/default settings use a baseline revision). |
| `runtime_generation` | Opaque token for the listener's current period of use. Rotate at startup, adoption, backend replacement or outage/expiry invalidation. The same token fences publication and confirmation; no separate owner or per-probe sequence needed with one supervised checker. |
| `state` | `pending`, `applied`, `unavailable`, `not_configured`, or `disabled`. Use fixed/safe messages rather than raw errors. |
| `last_checked_utc` | Last successful supported check for the applied runtime. The freshness window expires if the listener stops publishing; a real authorization does not renew it. |
| `access_confirmed` | Set in grant finalization only for a positive real guest authorization and a matching fresh applied runtime generation. Store no device information or response. |

Read settings metadata and status together from a fresh SQLite snapshot.
Render matching applied status only while evidence is fresh. If no guest
result matches a newly accepted revision, show Pending up to 25 s, then
Unavailable. Expired evidence or read errors never render an applied
or confirmed claim. Fail locally on a known outage even if SQLite
cannot persist invalidation immediately; do not renew stale evidence.

**Transitions**:

- New revision: old report becomes unusable immediately. No config / explicit
  disable can settle without network I/O; still require the matching guest
  observation to say those states are settled.
- Enabled: Pending → applied and unverified after supported checks and
  guarded publication. Known unusable or deadline reached → Unavailable.
  Healthy checks renew freshness without clearing confirmation. If
  verification switches backend, install a new generation without
  carrying confirmation across.
- Same revision: applied → Unavailable on known systemic failure or
  expiry. Clear confirmation; after recovery, use a fresh generation
  and show applied but unverified. Monitor and retry without guest
  traffic. An individual device denial does not invalidate the runtime.
- The guest watcher and request completion compare the saved revision
  and expected report token before publishing or updating confirmation.
  If a save, restart, or systemic failure replaced the token, ignore
  the old result. A successful periodic recheck must not overwrite
  confirmation added for its unchanged token or revive confirmation
  after expiry while it was in flight. Once expired, re-enter as a
  new generation. In-flight requests
  capture a local runtime snapshot; DB stores no adapters, token caches,
  or plaintext credentials. Fail closed if status and the
  installed runtime do not match during handoff.

## Captive portal attempt (existing grant and voucher)

Reuse existing captive `PENDING` grants and grant IDs for reservations.
Only new captive reservations carry a deadline, so missed cleanup does
not make retries fail indefinitely. Within a short serialized write
transaction, read the current settings independently of any eligibility
ORM snapshot, require applicable runtime, and reuse or extend the
existing duplicate/limit queries to include live reservations and
exclude expired new ones. Never hold the write lock across controller
I/O. Bound the controller operation below the reservation lifetime,
leaving time for finalization. A temporary reservation conflict is
retryable, not an existing active grant.

- Booking preserves the matched integration, eligibility window, VLAN,
  dates, MAC and booking identity. Voucher preserves validity, max devices,
  first-use/expiry rules and original accounting.
- Positive backend acknowledgment → finalize only the current unexpired
  reservation; activate the grant and update voucher status, count and
  timestamps together. Recheck concurrent voucher eligibility at finalize,
  without extending expiry; do not report success until commit.
- Unapplied settings, unconfirmed/refused response, timeout, cancellation
  or DB failure → no new active grant or voucher use. Delete/fail only
  the owned pending reservation, or let its lease expire and exclude it
  from blocking retries. Stable audit outcome records failure vs success
  without including raw reply, secrets or submitted codes in new diagnostics.
- A confirmed old-generation attempt that started before the newer save
  may finish. Its outcome cannot update the newer guest status. If the
  controller applied a request but local acknowledgment/commit was lost,
  do not infer success, manufacture a duplicate, or retry on another
  backend. Cleanup uses the separate job below, not an active grant.

## Captive revocation job and expiry-only settings

- The reservation transaction inserts an independent job keyed by the
  attempt's grant ID. It stores the MAC and normalized revoke parameters,
  selected controller and backend, exact legacy site override or checked
  OpenAPI site ID, TLS preference, and a copy of only that backend's existing
  encrypted credential. The initial due time is the reservation deadline.
- Finalization converts the job to expiry in the transaction that activates
  the grant, accounts voucher use, records the success audit, and conditionally
  confirms guest evidence. A failed acknowledged attempt can bring cleanup
  forward; if the database is unavailable, the original job remains due
  at the reservation deadline. Definite non-successes can discard their jobs.
- The worker claims a due job under the same SQLite writer lock used for
  reservation. A live grant or lease prevents a claim; a claim prevents both
  listeners from admitting the same device. An unconfirmed revoke retains
  that admission fence, and an expired worker token cannot release a newer
  claim. Controller I/O does not hold a SQLite transaction. These fences
  govern portal operations, not writes by other controller clients.
  A confirmed expiry or manual revoke discards the copied credential and
  retains only a receipt so duplicate manual actions do not guess a new target.
  Login failures before dispatch do not keep an abandoned-attempt job.
  Failed or interrupted revokes retain the device admission fence but rotate
  behind already-due work, including work for the same device pinned to another
  controller. Only a live revoke lease serializes network work for that device;
  another job may claim it after that lease is released or expires, provided
  there is still no live authorization or reservation.
- Disable captures one expiry-only copy of the preceding enabled settings
  in the same commit, even if the disable form clears its connection fields.
  Existing grants without a pin use that copy during normal expiry and
  operator revocation while disabled. Neither runtime watcher reads it.
  This does not discover or repair historical mismatches.
- File listeners use SQLite WAL with `synchronous=FULL`: a coherent reader
  cannot delay an unrelated writer's durable commit. Shared-memory listeners
  keep their existing journal mode.

Preexisting active grants and consumed uses are not repaired. Leave
programmatic booking record and unrelated admin grant lifecycle semantics
unchanged; ensure an unfinalized captive reservation does not become an
active network grant through those paths.
