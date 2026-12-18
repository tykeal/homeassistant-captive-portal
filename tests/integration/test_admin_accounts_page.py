# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify the Accounts shell delegates data and mutations to the guarded API."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from captive_portal.models.admin_user import AdminRole
from tests.integration.admin_account_harness import ACCOUNTS, account_listener, staff_client

_PAGE = "/admin/accounts/"
_ASSET = "/static/themes/default/admin-accounts.js"


def test_accounts_browser_uses_api_and_discards_account_data() -> None:
    """Run the packaged script against a minimal browser and mock JSON API."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed to exercise the browser script")
    script = (
        Path(__file__).resolve().parents[2]
        / "addon/src/captive_portal/web/themes/default/admin-accounts.js"
    )
    run = subprocess.run(
        [node, str(Path(__file__).with_name("admin_accounts_browser.cjs")), str(script)],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["", "/api/hassio_ingress/disposable"])
async def test_accounts_redirects_signed_out_staff(tmp_path: Path, root: str) -> None:
    """Redirect before exposing the page or issuing any account query."""
    async with (
        account_listener(tmp_path / "accounts-signout.sqlite", {"willow": AdminRole.ADMIN}) as (
            admin,
            _,
        ),
        AsyncClient(
            transport=ASGITransport(app=admin.app, root_path=root), base_url="https://testserver"
        ) as client,
    ):
        reply = await client.get(f"{root}{_PAGE}")
        assert reply.status_code in {302, 303, 307}
        assert reply.headers["Location"] == f"{root}/admin/login"
        assert "willow@example.com" not in reply.text


@pytest.mark.asyncio
@pytest.mark.parametrize("role", list(AdminRole))
@pytest.mark.parametrize("root", ["", "/api/hassio_ingress/disposable"])
async def test_accounts_nav_guard_and_api_shell(tmp_path: Path, role: AdminRole, root: str) -> None:
    """Use a live role for both navigation and page access, without embedding account rows."""
    async with (
        account_listener(
            tmp_path / "accounts-shell.sqlite", {"willow": role, "cedar": AdminRole.ADMIN}
        ) as (admin, _),
        staff_client(admin, "willow", root=root) as client,
    ):
        dashboard = await client.get(f"{root}/admin/dashboard/")
        assert dashboard.status_code == 200
        allowed = role is AdminRole.ADMIN
        assert (f'href="{root}{_PAGE}"' in dashboard.text) is allowed
        page = await client.get(f"{root}{_PAGE}")
        assert page.status_code == (200 if allowed else 403)
        assert "cedar@example.com" not in page.text and "willow@example.com" not in page.text
        assert "no-store" in page.headers["Cache-Control"].split(", ")
        if not allowed:
            assert f"{root}{ACCOUNTS}" not in page.text
            return
        csp = page.headers["Content-Security-Policy"]
        assert "script-src 'self'" in csp and "'unsafe-inline'" not in csp
        assert f'src="{root}{_ASSET}"' in page.text
        assert f"{root}{ACCOUNTS}" in page.text
        assert f"{root}/admin/login" in page.text
        assert 'autocomplete="new-password"' in page.text
        assert re.search(r'<option\b[^>]*value=""[^>]*selected', page.text) is not None
        assert re.search(r"\bon(?:paste|submit|click)\s*=", page.text, re.IGNORECASE) is None
        assert (await client.get(f"{root}{_ASSET}")).status_code == 200


@pytest.mark.asyncio
async def test_accounts_self_demotion_hides_ui_without_signout(tmp_path: Path) -> None:
    """A committed self-demotion removes navigation and account data, not the staff session."""
    async with (
        account_listener(
            tmp_path / "accounts-demotion.sqlite",
            {"willow": AdminRole.ADMIN, "cedar": AdminRole.ADMIN},
        ) as (admin, ids),
        staff_client(admin, "willow") as client,
    ):
        assert (await client.get(_PAGE)).status_code == 200
        assert (
            await client.patch(f"{ACCOUNTS}/{ids['willow']}", json={"role": "viewer"})
        ).status_code == 200
        assert (await client.get(ACCOUNTS)).status_code == 403
        forbidden = await client.get(_PAGE)
        assert forbidden.status_code == 403 and "cedar@example.com" not in forbidden.text
        dashboard = await client.get("/admin/dashboard/")
        assert dashboard.status_code == 200
        assert f'href="{_PAGE}"' not in dashboard.text
        assert 'href="/admin/password/"' in dashboard.text


@pytest.mark.asyncio
async def test_accounts_created_user_history_and_page_csrf(tmp_path: Path) -> None:
    """Source account history from the API and refresh a missing page CSRF cookie."""
    async with (
        account_listener(tmp_path / "accounts-history.sqlite", {"willow": AdminRole.ADMIN}) as (
            admin,
            _,
        ),
        staff_client(admin, "willow") as client,
    ):
        client.cookies.delete("csrftoken")
        page = await client.get(_PAGE)
        assert page.status_code == 200 and client.cookies.get("csrftoken")
        token = client.cookies["csrftoken"]
        assert f'data-csrf="{token}"' in page.text
        password = "separate alpine cabinet"
        created = await client.post(
            ACCOUNTS,
            json={
                "username": "cedar",
                "email": "cedar@example.com",
                "role": "viewer",
                "password": password,
            },
            headers={"X-CSRF-Token": token},
        )
        assert created.status_code == 201 and created.json()["last_login_utc"] is None
        async with staff_client(admin, "cedar", password=password):
            payload = (await client.get(ACCOUNTS)).json()
            cedar = next(row for row in payload if row["username"] == "cedar")
            assert cedar["last_login_utc"].endswith("Z")
