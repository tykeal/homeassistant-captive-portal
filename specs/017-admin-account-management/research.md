<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Phase 0 Research: Admin Account Management

## Password policy and worker limits

**Decision**: For new passwords, accept 15–128 Unicode code points and at most
512 UTF-8 bytes; allow spaces and passphrases without composition rules.
Reject values the browser password field cannot round-trip (CR/LF, NUL) or
that cannot be encoded as UTF-8, never truncate. Preserve exact password
semantics across creation and verification: no trimming, case folding or
normalization for the Argon2 input. Use normalized/case-folded forms only for
whole-value blocklist and contextual matching. Apply no new-password length
or blocklist rule to sign-in/current-password verification. Use the existing
Argon2id parameters and UTF-8 handling, with a shared admin-worker limiter
(two running calls and four waiting calls per admin process, with a
two-second monotonic queue wait per call, not a hash execution timeout).
Return generic `503` if the queue is full or no slot opens by the deadline.
Cancellation removes a waiter; it does not free a running slot until the
underlying call exits. The limiter applies to verification and hashing.

Cap each credential body at 1 MiB (1,048,576 bytes of the entire JSON
request, inclusive) before JSON parsing on ingress and standalone.
Reject an oversized declared length early and count received bytes even
without a reliable length. Return generic `413` without echoing input.
Do not retain secrets in limiter or rate-limit state.

The 1 MiB envelope leaves ample room for two JSON-escaped policy-sized
passwords and historically long credentials while capping preparse input.
Two running calls preserve the roughly 128 MiB Argon2 memory budget; four
waiters allow a short staff burst without an unbounded backlog. The
two-second wait sheds sustained contention without interrupting a hash.

**Legacy compatibility and rollout**: Keep exact password verification
for any admitted body, with no new per-password restriction on sign-in or
current-password verification. Before upgrade, document the envelope and
advise rotating unusually large legacy credentials on the old release
where possible using an already supported workflow. After a `413`, retry
with compact JSON if formatting overhead caused the rejection; never
trim, normalize or truncate the password. If the exact credential still
cannot fit, use the existing supported backup/restore and operator support
path, not a new bypass or reset. Retain a pre-upgrade backup and verify
admin access before retiring it.

**Rationale**: The existing `security/password_hashing.py` accepts raw
strings and uses 64 MiB per invocation. Limiting new inputs and hash
concurrency protects scarce resources without making legacy accounts rotate
their passwords on upgrade. Exact verification avoids maintaining two
credential encodings; NFC for verification is a recommendation, not a
requirement in [NIST SP 800-63B-4](https://pages.nist.gov/800-63-4/sp800-63b/authenticators/#passwordver).
Use a bounded verification pipeline, not the new-password cap on a legacy
credential. Compare the proposed password with the already verified current
value under exact semantics before hashing the replacement.

**Alternatives considered**: Apply an HTML `maxlength` (counts UTF-16 code
units and can truncate paste); normalize all verification (changes semantics
for legacy hashes); run Argon2 in an async route or hold a database lock
while hashing (blocks unrelated requests/writes).

## Local blocklist

**Decision**: Bundle a pinned, frequency-ranked snapshot of the top 100,000
public password digests from official [Pwned Passwords](https://haveibeenpwned.com/Passwords)
data. Record the snapshot date, source terms, deterministic selection
(frequency descending, digest as tie-breaker), count and checksum. Use the
public corpus's SHA-1 only for local membership testing, not password storage.
Test exact and canonical whole candidate digests plus independent local
common/expected values (including predictable full-value service and account
identifiers and simple variants). Do not ban substrings in passphrases.
Package the resource in the wheel/add-on, check it at load, and fail closed
for new passwords if unavailable without blocking legacy login. Refresh via
normal releases; do not make runtime network calls or send candidates or
derived values anywhere. Document that the snapshot is not exhaustive.

**Rationale**: [Provider terms](https://haveibeenpwned.com/TermsOfUse) permit
lawful use of the downloadable hashes in products. The packed digest payload
is about 2 MB; use a compact sorted representation, not an unbounded corpus
or a service lookup. A known-compromised fixture above the minimum and a
packaging check prevent silently shipping an ineffective blocklist.

**Alternatives considered**: Third-party mirrors with unclear inherited
terms, guess-only lists without breach coverage, full corpus and remote
queries. Do not vendor plaintext credential lists.

## Failed credential attempts

**Decision**: Before Argon2, apply a process-local attempt budget separate
from the worker limiter to sign-in and current-password verification. Give
each flow its own buckets: five failed or in-flight attempts per principal
and 60 aggregate failed or in-flight attempts per one-minute window. Use
monotonic time, reserve a slot before checking and release it on success or
non-credential errors. Failures consume the slot until it expires. Refused
attempts do not extend the wait. Return a generic `429` with a `Retry-After`
delay in seconds (round up to whole seconds).

**Rationale**: Login keys use a bounded, process-keyed digest bucket of the
submitted username with the same exact matching rules for known and unknown
accounts. Password rotation keys use the authorized session's account UUID
after CSRF; the budget is shared across that account's sessions. Fixed-size
bucket tables bound state even with arbitrary usernames, and the aggregate
budget limits rotation across keys. Store no passwords, raw usernames or
session IDs in limiter state. This fits the existing single admin process
and avoids permanent lockouts, database writes for counters and any
dependency on whether ingress preserves client IPs. Denied attempts use the
same sanitized audit boundary as other denials.

**Alternatives considered**: A worker concurrency cap alone allows steady
sequential guessing. IP-only controls can penalize every user behind
ingress. Per-account only limits do not bound aggregate guessing or
resource use. Persistent lockouts add operator recovery and state.

## Authority, session and timestamp boundaries

**Decision**: At the admin middleware boundary, resolve a current active
principal using a short, off-loop read from the admin listener's own engine,
for an unexpired store hit only. Verify UUID and persisted session generation
before publishing request state or renewing activity; do not renew on
rotation requests. Use two guards: active staff and current `admin` role.
Capture the authorization revision for
account mutations and recheck it under the writer lock. Update the session
generation on rotation and deactivation; role-only edits change current
permission without ending the active session. Account removal invalidates by
missing UUID. On login, verify outside the writer, then recheck UUID,
generation, active status and exact stored hash against the verified snapshot.
Commit a monotonic UTC login timestamp plus safe login audit before issuing
the cookie. No timestamp on other operations.

**Rationale**: `session_middleware.py` is the live store; the SQLModel
`AdminSession` table is not used. Several UI/config paths and login redirect
read request state directly. Most `require_admin` callers today need only
staff authentication; some settings operations already have separate role
checks. Preserve these distinctions, but convert the admin app's explicitly
protected `/grants` placeholder to take its role from the active session
while keeping its existing permission matrix and empty-result behavior.
No global role reinterpretation or guest-side lookup.

**Alternatives considered**: Process-local session deletion alone cannot
fence concurrent login or a separate store; a durable session table or Redis
adds unnecessary lifecycle and operator burden. Caching active role beyond a
request conflicts with immediate enforcement. `AdminUser.version` serves as
an authorization revision, not a session generation: role-only edits must
not revoke staff access.

## Atomic writes and audit

**Decision**: Use a new short worker-owned transaction with `BEGIN IMMEDIATE`
before any decisive read. SQLite lock ownership precedes current actor,
target, uniqueness, bootstrap existence and last-active-admin checks.
Stage audit and account writes on the same connection, then commit once.
Record denied operations with allowlisted fields and fixed reason codes,
without an account change. If a failed write already aborted the transaction,
append any denial separately, without retrying the mutation blindly.
Return a generic unavailable error on writer/audit failure. Use the app's
short local finalization gate after acquiring the SQLite writer for final
session eligibility, commit and publication/cleanup. Use the same gate
for both logout handlers and runtime timeout refresh, as specified in the
[session data model](data-model.md#live-session-sessionstore--sessiondata).
The committed generation/missing row remains the authority if cleanup is
interrupted.

**Rationale**: `persistence/database.py` and existing writer repositories use
this SQLite pattern. `AuditService.log()` presently commits via its repository;
reuse the audit model/repository, but provide an append-only, no-commit path
for account writes. Transactional uniqueness checks preserve exact existing
username and validated-email comparisons without destructive cleanup of
historical rows. Serialize all writers of these fields through the same
service and keep database exceptions/SQL parameters out of diagnostics.

**Alternatives considered**: Separate preflight reads, ORM-only optimistic
checks of the target row, or process-only mutexes do not protect the
multi-row invariant across database connections; post-commit audit leaves a
durability gap. Avoid adding email's unique index retroactively (it could
block upgrades with historical duplicates).

## Browser and API boundary

**Decision**: Two protected Jinja shells and external scripts with ingress
`root_path`; CRUD stays on `/api/admin/accounts`. Use existing double-submit
cookie/header CSRF for signed-in account/password mutations and explicit
JSON DTOs. Scope a safe validation/audit error boundary to these and
bootstrap/login, including parse errors occurring before handlers. Keep the
first-run and existing logout behavior separate from account mutations.

**Rationale**: `admin-login.js` already calls auth JSON endpoints under
ingress while the admin templates link with `request.scope.root_path`.
`CSRFProtection` already supplies token issuance and validation. FastAPI's
default validation output is not suitable for credential-bearing requests;
the account/audit boundary must sanitize errors even if validation never
reaches business logic.

**Alternatives considered**: Duplicating mutation logic in form routes,
changing cookie scope or guest CSRF, relying on hidden UI links for
authorization, or treating a rejected general edit as a password reset.
