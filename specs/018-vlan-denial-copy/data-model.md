<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Data Model: Guest Wi-Fi Denial Copy

No persisted entities, migrations, or new authorization states.

| Existing or transient data | Fields and relationships | Validation and handling |
| --- | --- | --- |
| Network validation result (existing) | `allowed`, `reason`, `device_vid`, `allowed_vlans`; associated with the selected booking integration or the looked-up voucher | Keep current validation and matching. Consult `reason` for copy only when the existing check denies. Unrestricted `skipped` and matching `allowed` paths bypass the selector. |
| Audit record (existing) | `guest.authorize`, `denied`, existing actor/target fields and `vlan_check_failed` metadata, including `vlan_reason` | One existing event per network denial. Keep its fields, placement, restricted access and logging behavior; do not copy any of those fields into guest presentation or add credential logging. |
| Guest error presentation (transient) | HTTP 403, generic title, fixed plain-text detail, request-local retry suppression; no new public fields | Map `vlan_mismatch` or `missing_vid` to the specified strings; default absent or unknown reasons to neutral guidance on an already-confirmed denial. Never interpolate request or diagnostic data. Suppression defaults to off for other errors. |

**Transition**: Existing validator denial → existing audit write → safe
403 detail and no retry action. No grant, reservation, controller
authorization, or voucher consumption follows the denial. Existing success
and non-network failure transitions are unchanged.
