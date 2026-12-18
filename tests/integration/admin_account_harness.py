# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Disposable staff fixtures using the real admin listener and HTTPS cookies."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

from httpx import ASGITransport, AsyncClient
from sqlmodel import Session

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.security.password_hashing import hash_password
from tests.integration.omada_reload_harness import Listener, listeners

STAFF_FIXTURE = "synthetic staff reference credential"
ACCOUNTS = "/api/admin/accounts"


@asynccontextmanager
async def account_listener(
    path: Path, roles: dict[str, AdminRole]
) -> AsyncIterator[tuple[Listener, dict[str, UUID]]]:
    """Seed named roles and start a real isolated listener."""
    async with listeners(path) as (admin, _):
        ids = {}
        phc = hash_password(STAFF_FIXTURE)
        with Session(admin.app.state.db_engine) as db:
            for name, role in roles.items():
                staff = AdminUser(
                    username=name, email=f"{name}@example.com", role=role, password_hash=phc
                )
                db.add(staff)
                ids[name] = staff.id
            db.commit()
        yield admin, ids


@asynccontextmanager
async def staff_client(
    admin: Listener, username: str, *, root: str = "", password: str = STAFF_FIXTURE
) -> AsyncIterator[AsyncClient]:
    """Log in once with an independent cookie jar and set its matching CSRF header."""
    async with AsyncClient(
        transport=ASGITransport(app=admin.app, root_path=root), base_url="https://testserver"
    ) as client:
        login = await client.post(
            f"{root}/api/admin/auth/login", json={"username": username, "password": password}
        )
        assert login.status_code == 200
        client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
        yield client
