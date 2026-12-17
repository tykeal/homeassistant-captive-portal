# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Check account response shape, authorization and preparse validation."""

from pathlib import Path

import pytest

from captive_portal.models.admin_user import AdminRole
from tests.integration.admin_account_harness import ACCOUNTS, account_listener, staff_client

_FIELDS = {"id", "username", "email", "role", "active", "last_login_utc"}


@pytest.mark.asyncio
async def test_accounts_listing_create_and_strict_edit(tmp_path: Path) -> None:
    """Sort account records and reject invalid edits without partial mutation."""
    roles = {"willow": AdminRole.ADMIN, "amber": AdminRole.AUDITOR}
    async with (
        account_listener(tmp_path / "contract.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as client,
    ):
        listing = await client.get(ACCOUNTS)
        assert listing.status_code == 200
        assert listing.headers.get("Cache-Control") == "no-store"
        payload = listing.json()
        assert [row["username"] for row in payload] == ["amber", "willow"]
        assert all(set(row) == _FIELDS for row in payload)
        assert payload[0]["last_login_utc"] is None
        assert payload[1]["last_login_utc"].endswith("Z")
        creation = {
            "username": "brook",
            "email": "brook@example.com",
            "password": "suede mountain cabinet",
        }
        assert (await client.post(ACCOUNTS, json=creation)).status_code == 422
        created = await client.post(ACCOUNTS, json={**creation, "role": "viewer"})
        assert created.status_code == 201 and set(created.json()) == _FIELDS
        assert created.json()["active"]
        location = f"{ACCOUNTS}/{ids['amber']}"
        for body in (
            {},
            {"active": "false"},
            {"active": None},
            {"email": None},
            {"role": None},
            {"username": None},
            {"password": None},
            {"email": "replaced@example.com", "password": "synthetic-sentinel"},
        ):
            denied = await client.patch(location, json=body)
            assert denied.status_code == 422 and "synthetic-sentinel" not in denied.text
        assert (await client.get(ACCOUNTS)).json()[0]["email"] == "amber@example.com"
        new_path = f"{ACCOUNTS}/{created.json()['id']}"
        deleted = await client.delete(new_path)
        assert deleted.status_code == 204 and deleted.content == b""
        assert (await client.patch(new_path, json={"role": "operator"})).status_code == 404
        assert (await client.delete(new_path)).status_code == 404
        assert (
            await client.patch(location, json={"email": "willow@example.com"})
        ).status_code == 409
        for token in ("", "not a valid token"):
            denied = await client.patch(
                location, json={"active": False}, headers={"X-CSRF-Token": token}
            )
            assert denied.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.VIEWER, AdminRole.OPERATOR, AdminRole.AUDITOR])
async def test_non_admin_has_no_accounts_access(tmp_path: Path, role: AdminRole) -> None:
    """List and write authorization precede target lookup and response details."""
    async with account_listener(
        tmp_path / "account-role.sqlite", {"birch": role, "willow": AdminRole.ADMIN}
    ) as (admin, ids):
        assert (await admin.client.get(ACCOUNTS)).status_code == 401
        async with staff_client(admin, "birch") as client:
            assert (await client.get(ACCOUNTS)).status_code == 403
            assert (await client.post(ACCOUNTS, json={})).status_code == 403
            assert (await client.patch(f"{ACCOUNTS}/{ids['willow']}", json={})).status_code == 403
            assert (await client.delete(f"{ACCOUNTS}/{ids['willow']}")).status_code == 403
