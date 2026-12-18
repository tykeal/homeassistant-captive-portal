<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Guest Network-Denial Presentation Contract

**Surface**: Existing `GET /guest/authorize` form submission (code and CSRF
token), and `POST /guest/authorize` form submission on the guest listener.
Both methods handle booking references and vouchers. A GET that only
displays the form is unchanged. No request parameter or method changes.

| Internal classification, never returned as a label | User-visible detail |
| --- | --- |
| `vlan_mismatch` | Wi-Fi access isn't available from this connection. Connect to the Wi-Fi network your host provided, then try again. |
| `missing_vid` | Close this page and reopen the portal from your device's Wi-Fi sign-in prompt, not from a bookmark. If the prompt doesn't appear, ask your host for help. |
| Other or absent reason on an existing network denial | Wi-Fi access couldn't be completed. Ask your host for help. |

Network denials return HTTP 403 and the existing themed HTML page with the
title “Access is not available at this time.” Suppress the retry action and
its default fallback link for all three variants; the mismatch instruction
is prose, not a resubmission link. Keep copy autoescaped. A response must
not confirm the credential, expose its type or ownership, or serialize
submitted codes, topology, network/device identifiers, raw reasons or
request parameters in page markup or recovery links. Status and the
existing error shape stay unchanged on the combined app, which renders
the safe detail through its default exception handling.

**Unchanged**: Authorization decisions, denied-path side effects, existing
restricted audit record, success responses, non-network statuses/details
and retry behavior, `/guest/error` and the separate booking JSON API.
Do not treat a general 403 as a network denial.
