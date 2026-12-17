SPDX-FileCopyrightText: 2026 Andrew Grimberg
SPDX-License-Identifier: Apache-2.0

# Phase 0 Research: Guest Omada Configuration Reload

## Shared persistence and ordering

**Decision**: Save the settings revision, acceptance time and explicit intent
atomically with the settings on the singleton `OmadaConfig`. Publish
guest status in a private singleton. Use a lifespan
watcher plus a fresh, metadata-only revision check on every eligible
authorization. Both apps already open the same SQLite path.

**Rationale**: `guest_app.py` selects a DB runtime once at startup.
`app.py` separately loads one and gives it to admin grant expiry; the
settings POST commits first, then rebuilds and tests only the admin
runtime. `OmadaConfig` has no update timestamp or version today. A
monotonic revision assigned inside a serialized SQLite write orders
commits or identical-value saves without depending on wall clock,
credential hashing, or the order slow probes finish. A fresh request
read closes the stale-controller window inherent in polling alone.

**Alternatives considered**: A sentinel, file mtime, signal or reload
endpoint adds a second delivery channel or exposure without atomic ordering.
Request-only rebuild cannot meet idle adoption/recovery; building on every
request adds latency and allows retry storms. `app.state` cannot cross
processes. Use SQLite projections/short transactions, not a broker.

## Configuration intent and admin test

**Decision**: Add an explicit enable/disable control to the existing
admin form; omitted intent preserves the saved intent (for a new or
never-configured row, nondefault connection fields before the first
explicit intent denote intended setup). Validate the resulting enabled
form under current rules; explicit disable is valid regardless of mode
and does not clear credentials. Clearing one required field is not an
implicit disable.

**Rationale**: The current handler preserves masked secrets and can
persist partial data: a blank URL or an incomplete credential pair can
make both completeness tests false. Neither predicate represents
operator intent. Preserve stripping/defaults, URL/ID validation, TLS,
encrypted secrets, omitted password/client secret behavior, and
discovery of omitted controller ID. A successful POST denotes acceptance
at commit even if the subsequent admin test fails; display those as two
outcomes rather than implying rejection. Rebuild/test using the saved
snapshot and discard late admin results, including late writes into
admin/expiry runtime. Do not copy admin tokens/cache to guest.

**Alternatives considered**: Inferring disablement from a blank URL or
failed build misclassifies partial data. Treating every old row as enabled
misclassifies empty defaults created by GET. Keep startup migration from
add-on options/YAML/environment for previously unsaved legacy defaults
under its current precedence, fenced by the same transaction so startup
cannot overwrite an accepted form save or resurrect disabled settings.
No release-branch backport.

## Supported guest checks versus real authorization

**Decision**: Reuse normalized config, decryption, discovery, adapter
construction and backend eligibility; strengthen selection specifically
for guest application checks. Use fresh legacy hotspot login (valid
session and CSRF token) and, for OpenAPI, fresh token authentication and
configured-site lookup via the existing adapter. Use bounded controller-ID
discovery when needed. Automatic mode prefers OpenAPI if its checks pass;
if not, try legacy when existing credential rules allow. Forced modes
never probe the other backend. Every successful check initially means
applied but unverified, not permission to authorize guests.

**Rationale**: `adapter_factory.py` currently checks OpenAPI token acquisition
and constructs legacy config without a login. The OpenAPI adapter can
already resolve the configured site by name. Legacy supports a validated
site override on the request-local adapter, and its supported hotspot
login does not prove that the configured site will authorize a device.
Site and permission denials remain possible after supported checks pass.
Use fresh supported checks for monitoring without discarding the
installed request runtime on every successful check.

For the actual authorize call, require backend-specific positive wire
acknowledgment. Legacy's supported
[External Portal v5–6.2.0 contract](https://support.omadanetworks.com/ec/document/13080/)
documents explicit `errorCode: 0` with no required `result.authorized`
or controller-assigned grant ID; retain support for that envelope.
An explicit denial still fails. OpenAPI must validate its authorization
response envelope, not infer confirmation merely from HTTP success or
the adapter's synthesized MAC/ID. Missing, malformed, contradictory or
unconfirmed responses are not successes. Test both wire contracts rather
than trusting a fabricated adapter `active` result. Treat per-device
rejections as per-attempt failures; only reliably classified systemic
errors (such as transport or backend authentication failure) invalidate
current guest status. A different backend may be selected by the watcher
later under the same saved revision but a new runtime generation, not
by resending a possibly applied guest request.

**Alternatives considered**: An admin test or guest login alone cannot
confirm access. Do not use optional legacy session reads,
write-permission probes, or synthetic device authorizations. Waiting for
guest traffic cannot meet idle adoption/recovery; PR #278 explicitly
bounds guest-side checks, not authorization.

## Scheduling and failure containment

**Decision**: Observe the current saved revision at least every 2 s on a
healthy DB/scheduler, independent of the verifier. At most one cycle in
flight, with hard cancellable budgets totaling at most 8 s (initial
targets: discovery 2 s, OpenAPI validation 3 s, legacy validation 3 s).
Reserve the fallback slice even if OpenAPI hangs. Start a newly needed
or recovery cycle within 2 s of detection or completion of the previous
cycle. While applied, recheck connectivity/authentication within 4 s of the preceding
cycle's end. Keep retrying failures indefinitely, including failures
to read/publish DB state; do not use unbounded client retries/backoff
inside verification. Finish compare-and-publish within 2 s on a healthy
add-on; expire applied evidence if not refreshed within 15 s of a
successful supported check.

**Rationale**: Conservative stable-save budget including an obstructing
old cycle: `2 + 8 + 2 + 8 + 2 = 22 s`. Recovery just after a failed
sample starts: `8 + 2 + 8 + 2 = 20 s`; even a 4 s healthy-probe wait in
place of the 2 s retry wait fits within 25 s. Lease refresh worst case
`4 + 8 + 2 = 14 s`; failures do not refresh it. Delayed or wedged worker,
restart, DB read error, or failed publication must not retain an applied
or confirmed claim beyond its freshness window: a stopped listener
cannot invalidate its own report. The admin view applies the 25 s Pending cap itself
without requiring a guest publication. When unhealthy, return unknown/
Unavailable instead of treating failed reads as missing config or using
stale runtime. Use monotonic time for scheduling and local expiry, and
shared UTC for persisted comparisons; reject future/invalid timestamps
and never renew a lease on a clock anomaly.

**Alternatives considered**: Controller defaults include several network
timeouts and legacy retries; leaving them uncapped breaks a worst-phase
bound. Full probing on request is too slow. Polling only on config
change never recovers from outages without saves.

## Guest transaction ordering and concurrency

**Decision**: Reuse the existing `PENDING` grant, repository capacity
and duplicate checks, and grant/voucher transaction. Split reserving
from finalizing so only a confirmed attempt updates the voucher. Use
the same gated flow for unified GET submit and POST in either app; leave
`/api/guest/authorize` record behavior alone.

**Rationale**: Booking already inserts a pending grant; voucher service
currently commits activation and counter changes even before controller
I/O. The current voucher queries already count pending grants for
duplicates and capacity. The common authorization helper marks missing adapters and any
non-raising return as active. A transaction held over Omada I/O serializes
unrelated saves/redemptions; checking capacity only after I/O can grant
more devices than policy permits. Both app factories register the
unified portal, making process-local locks alone insufficient.

**Alternatives considered**: Counter increment then compensate can
miscount concurrent attempts and activate a first-use clock incorrectly.
An unbounded `PENDING` marker can strand retries if cancellation or a
failed cleanup leaves the row behind. Scope a bounded reservation deadline
to new captive attempts, using the existing grant ID for ownership.
No new reservation table, lock service, or stale grant repair.
