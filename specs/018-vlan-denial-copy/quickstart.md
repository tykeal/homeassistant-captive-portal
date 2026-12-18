<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Quickstart: Verify Guest Wi-Fi Denial Copy

These are instructions for the future implementation, not changes or test
results from the plan phase. Run commands from the worktree root.

## 1. Red: pin the route behavior and presentation

Use the guest app and existing test DB/CSRF fixtures. Seed an in-window
booking and its integration, or an otherwise redeemable `UNUSED` voucher
with no activation timestamp and unused capacity.
Set a nonempty VLAN allowlist on the integration or voucher for denial
cases. Submit a VID outside that allowlist for a mismatch, and omit it
for the missing-VID case.
Start from the rendered form to get a real CSRF token. Use the existing
query fields for GET submission and form fields for POST; include valid
synthetic device context so the request reaches the intended decision.
Use actual lookup and VLAN validation, not a stubbed route or exception.

- Parameterize both methods × both credential types × mismatch and missing
  VID. Assert exact rendered detail (compare decoded text), HTML 403 and
  unchanged generic title. Assert no redirect, no controller authorization,
  no new grant or reservation, no voucher use or activation change, and
  exactly one new restricted denial event with the matching diagnostic.
- Inspect the body and link attributes for absence of fixture credential
  strings, submitted identifiers and continuation URL, raw reasons and
  audit fields. Assert there is no “Try Again” action or hidden retry
  payload, including the template's default link. An ordinary reference to
  the host's Wi-Fi is not evidence that a code has been accepted.
- Unit-test the two literal mappings plus missing/unknown fallback. Reach
  fallback through the real routes by substituting an already-denied
  validator result with an unknown reason, not by changing the decision.
  Include absent and unusable VID inputs under existing parsing rules;
  cover blank, malformed and out-of-range values in the validator or route
  tests without duplicating the full matrix for every spelling.
- Preserve representative controls: a permitted request (including
  unrestricted with missing VID, using existing checked-controller test
  fixtures); unknown booking and invalid/unknown voucher as applicable;
  out-of-window booking 403; and rate-limit denial. Check existing status,
  guest detail, retry behavior (including any preserved query on
  non-network errors), and access decision.
- On the combined app, assert HTTP 403 and the unchanged JSON error shape
  for mismatch, missing VID, and the neutral fallback. Compare `detail`
  exactly with the corresponding contract text and verify no internal
  reason is serialized.

Run the new focused tests before production edits and confirm failures are
due to copy or retry presentation, not fixture setup. Reuse
`test_guest_error_handler.py`, `test_guest_portal_form_flow.py`, and existing
checked-controller fixtures from `test_guest_omada_retry.py` where useful.
Run with the existing `test_vlan_*` and guest authorization regressions.

## 2. Green and refactor

Apply the minimal selector and renderer change from the plan. Run the
focused suite again, then keep the existing full project gates:

```bash
uv sync --project addon --all-extras --locked
uv run --project addon pytest tests/ --cov=captive_portal \
  --cov-config=addon/pyproject.toml
uv run --project addon ruff check addon/src tests
uv run --project addon mypy --config-file=.mypy.ini
```

Keep coverage at or above the current baseline and meet the configured 99%
floor. Run the configured pre-commit and commit-message hooks, including
docstring, REUSE and other checks for changed files. Require green CI
(including build, type-check and existing required checks) before any
manual or exploratory validation. No new services, benchmarks, or lab run
are planned for the copy-only change; investigate any actual regression
under the normal constitutional gates.

## 3. Review synthetic pages after green CI

Show both mock pages to the same five representative readers, without
credential or network details. Count a reader as passing only if they
identify the right next step for both messages within 30 seconds per
message and do not assume they need a replacement code. At least four
readers must pass. Record aggregate pass counts and times, not identities
or credentials. This checks SC-002 without contacting real controllers or
using live bookings, vouchers, or topology.
