<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Admin Accounts HTTP and UI Contract — revision 1

Design contract for #232; paths are application-relative. Application
OpenAPI and release documentation must reflect this revision before release.
No new guest routes or API namespace.

## JSON API

| Method and path | Authority | Request and success |
|---|---|---|
| `GET /api/admin/accounts` | Active `admin` | `200`, array of account records sorted by username. |
| `POST /api/admin/accounts` | Active `admin` + CSRF | `{username, email, role, password}`; all required. `201`, account record. |
| `PATCH /api/admin/accounts/{admin_id}` | Active `admin` + CSRF | Nonempty subset of `{email, role, active}` with non-null values (`active` is a JSON boolean). `200`, account record. Reject unknown keys, including `password` and `username`, even when null. |
| `DELETE /api/admin/accounts/{admin_id}` | Active `admin` + CSRF | No body. `204`, no content. Never delete self or the last active admin. UI confirmation precedes submission; no server acknowledgement field is added. |
| `POST /api/admin/auth/password` | Any active staff + CSRF | `{current_password, new_password}` only; derive target from session. `204`, no content, clear session and CSRF cookies after commit. |
| `POST /api/admin/auth/bootstrap` | Public, no existing accounts | Existing fields and `201` response; apply shared new-password policy and transactional setup audit. Rejected setup is retryable. |
| `POST /api/admin/auth/login` | Public | Existing `{username, password}` and success response/cookies. `401` with identical generic credentials failure for unknown, inactive or incorrect credentials. Timestamp advances only after successful login finalization. |

Account record: `{id, username, email, role, active, last_login_utc}`.
`id` is a UUID; `role` is `viewer`, `auditor`, `operator`, or `admin`;
`last_login_utc` is `null` or an ISO 8601 UTC value with explicit `Z`.
Use no-store responses for account data and credential flows. Response DTOs
never serialize hashes, credentials, revision or generation. Preserve the
existing login CSRF token response and cookie attributes.

JSON signed-in mutations use `X-CSRF-Token` and the matching existing
`csrftoken` cookie. Malformed tokens are treated as invalid without echo.
Authorization failures return no target data. Use the existing JSON
`detail` field with an allowlisted message (not request-derived validation
details):

| Status | Meaning |
|---|---|
| `401` | Missing, expired, inactive or revoked session, or invalid sign-in credentials. |
| `403` | Signed-in non-admin at an Accounts boundary, invalid CSRF or self-removal. |
| `404` | Unknown account UUID, after authorization for an account operation. |
| `409` | Duplicate username/email, bootstrap already used, last-active-admin rule, or stale verified state (retry with current state). |
| `413` | Credential JSON body exceeds 1 MiB (1,048,576 bytes); rejected before JSON parsing. |
| `422` | Invalid/missing fields, forbidden edit keys, rejected new password, unchanged password or incorrect current password. |
| `429` | Sign-in or current-password attempt budget exhausted. Generic message and `Retry-After` seconds; refused requests do not extend the cooldown. |
| `503` | Account operation temporarily unavailable (writer/audit/storage, or all four Argon2 waiting slots occupied or a two-second wait expired); retry through the current page. |

For malformed JSON and schema failures use fixed safe details; never include
Pydantic `input`, context, request cookies/headers, sensitive exception
strings or request bodies. Errors from business rules, validation,
authentication or CSRF do not partially change an account or revoke sessions.
Rejected password changes do not renew idle activity. The request-body limit
on sign-in, bootstrap, account creation and self-service rotation applies
under ingress and standalone; it is distinct from new-password rules.
See [legacy compatibility and rollout guidance](../research.md#password-policy-and-worker-limits).

## Admin UI

- `GET /admin/accounts/`: admin-only shell with a server-gated Accounts
  navigation link; render records from the existing accounts API. Show UTC
  or “Never recorded.” Create has an explicit, unselected role control;
  edit only email/role; dedicated status action submits `active`; remove
  requests confirmation with a clear cancel path. Do not retain account
  data on authentication/authorization failures.
- `GET /admin/password/`: Change Password link for every active staff role.
  Use `autocomplete="current-password"` and `"new-password"`. Confirmation
  is only a local UX check; clients do not send it to the API. Permit paste
  and password managers, clear secrets from fields when finished, and
  send the user to the login page on success. A stale/invalid session is
  sent back to sign-in; a successful self-demotion drops the Accounts view
  but keeps the active staff session.
- Follow existing layout, external CSP-compatible scripts and server-side
  escaping. Insert server values as text, not markup. Prefix links, actions,
  assets, redirects and API fetches with the ingress root path. Reuse shared
  admin navigation markup for the conditional links without broad restyling.
  Handle signed-out page access using the existing login flow; return a
  forbidden page for an active non-admin at Accounts.
- Retain the login/bootstrap page and its setup detection. Show the common
  policy for first-run, creation and rotation; do not put credentials in
  URLs, storage, analytics, raw form diagnostics or submitted error content.
