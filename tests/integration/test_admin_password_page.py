# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify the rotation page and navigation under standalone and ingress paths."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from captive_portal.models.admin_user import AdminRole
from tests.integration.admin_account_harness import account_listener, staff_client

_PAGE = "/admin/password/"
_ASSET = "/static/themes/default/admin-password.js"


def test_rotation_client_does_not_send_confirmation_or_retain_credentials() -> None:
    """Execute the packaged script against a minimal browser form and fetch harness."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed to exercise the browser script")
    source = (
        Path(__file__).resolve().parents[2]
        / "addon/src/captive_portal/web/themes/default/admin-password.js"
    )
    run = subprocess.run(
        [node, str(Path(__file__).with_name("admin_password_browser.cjs")), str(source)],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["", "/api/hassio_ingress/disposable"])
async def test_rotation_page_redirects_signed_out_clients(tmp_path: Path, root: str) -> None:
    """Use the existing sign-in flow without exposing the password form when signed out."""
    async with (
        account_listener(tmp_path / "rotation-signed-out.sqlite", {}) as (admin, _),
        AsyncClient(
            transport=ASGITransport(app=admin.app, root_path=root), base_url="https://testserver"
        ) as client,
    ):
        reply = await client.get(f"{root}{_PAGE}")
        assert reply.status_code in {302, 303, 307}
        assert reply.headers["Location"] == f"{root}/admin/login"
        assert "current-password" not in reply.text


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["", "/api/hassio_ingress/disposable"])
@pytest.mark.parametrize("role", list(AdminRole))
async def test_rotation_page_navigation_and_password_manager_markup(
    tmp_path: Path, root: str, role: AdminRole
) -> None:
    """Active staff see the page, scoped assets and compatible password fields."""
    async with (
        account_listener(tmp_path / "rotation-page.sqlite", {"willow": role}) as (admin, _),
        staff_client(admin, "willow", root=root) as client,
    ):
        dashboard = await client.get(f"{root}/admin/dashboard/")
        assert dashboard.status_code == 200 and f'href="{root}{_PAGE}"' in dashboard.text
        page = await client.get(f"{root}{_PAGE}")
        assert page.status_code == 200
        assert "no-store" in page.headers["Cache-Control"]
        csp = page.headers["Content-Security-Policy"]
        assert "script-src 'self'" in csp and "'unsafe-inline'" not in csp
        assert f'src="{root}{_ASSET}"' in page.text
        assert f"{root}/api/admin/auth/password" in page.text
        assert f"{root}/admin/login" in page.text
        assert 'autocomplete="current-password"' in page.text
        assert page.text.count('autocomplete="new-password"') >= 2
        assert re.search(r"\bon(?:paste|submit|click)\s*=", page.text, re.IGNORECASE) is None
        assert all(
            "maxlength=" not in tag and 'value=""' not in tag
            for tag in re.findall(r'<input\b[^>]*type="password"[^>]*>', page.text)
        )
        script = await client.get(f"{root}{_ASSET}")
        assert script.status_code == 200
        assert "current_password" in script.text and "new_password" in script.text
