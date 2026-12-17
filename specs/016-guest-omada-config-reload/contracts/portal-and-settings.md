SPDX-FileCopyrightText: 2026 Andrew Grimberg
SPDX-License-Identifier: Apache-2.0

# Omada Settings and Captive Portal Behavior Contract v1

These are changes to existing browser interfaces, not new routes or a
public API for cross-process state.

## Admin settings (`GET` / `POST /admin/omada-settings/`)

- Retain ingress routing, admin access, CSRF, existing field/default and
  secret masking behavior. The form adds explicit Omada enable/disable
  intent. Invalid submissions leave previous settings and guest status
  intact. Accepted saves become authoritative at DB commit, not HTTP
  response or admin test completion. A failed admin test after commit must
  not read as a rejected save.
- Render a labeled **Admin connection test** (passed, failed or not run)
  independently of **Guest status**. Admin evidence must describe the
  rendered settings revision or be shown as not run/unverified; a stale probe
  cannot publish over a later save. Render from a current coherent DB
  snapshot after any awaited test, and do not keep an old DB snapshot
  open during that test.

| Guest status | Meaning | Operator next step |
|---|---|---|
| Pending | Current save is awaiting guest adoption and supported checks, within 25 s. | Wait briefly and refresh. |
| Settings applied; guest access not yet verified | Current guest settings passed supported connection/authentication checks. No real guest authorization has been confirmed for this runtime generation. | Try an eligible guest authorization. |
| Guest access confirmed | A real guest attempt received positive backend confirmation in the current runtime generation. This does not guarantee future authorizations. | No action. |
| Unavailable | Checks failed, did not pass within 25 s, or applied evidence expired. | Check settings/controller and guest-listener connectivity, then refresh; recovery does not require saving again. |
| Not Configured | Guest acknowledged an unset controller. | Configure Omada to grant Wi-Fi. |
| Disabled | Guest acknowledged explicit disablement. | Enable Omada to grant Wi-Fi. |

A new save, known outage, or runtime replacement invalidates confirmation.
After recovery without a save or guest attempt, show applied but unverified.
Expose neither internal revision/generation fields nor raw errors, token,
cookie, keys, or decrypted credentials in UI, redirects, logs or audit.

## Unified captive authorization (`/guest/authorize`)

The existing GET form and valid GET submission, and existing form POST
remain. Apply the same rules to booking and voucher in the shared
orchestrator. Preserve CSRF, MAC/VLAN, rate limits, validation, redirect
safety, genuine duplicates and other eligibility responses. Do not
reclassify the separate programmatic booking record route.

| Eligible attempt outcome | Browser behavior | Side effects |
|---|---|---|
| Pending | Existing themed retry/error path; setup in progress, retry shortly. | No new active grant or voucher use. |
| Unavailable or refusal/unconfirmed response | Themed error; access could not be granted, retry or contact the host. | No success redirect, active grant, consumed use or durable duplicate block. |
| Disabled or Not Configured | Themed notice that Wi-Fi cannot be granted; contact host. | No controller call, new active grant, or voucher use. |
| Applied (with or without prior confirmation) | Attempt controller authorization. Use the existing safe success redirect/welcome only after positive confirmation and local commit. | On success, active grant; only vouchers update redemption accounting. |

Attempts beginning after a save cannot dispatch against superseded
settings. Earlier attempts may complete only following positive
confirmation and cannot update status for a later runtime. A device-specific
refusal does not establish a site-wide outage. Do not accept client-supplied status; preserve legacy site
override validation on the request-local adapter and OpenAPI configured
site resolution.
