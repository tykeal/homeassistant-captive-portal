# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""RBAC allow path tests covering grants list & health endpoints.

Each test includes a docstring so interrogate counts it toward coverage.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from captive_portal.app import create_app
from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.security.password_hashing import hash_password
from tests.integration.omada_reload_harness import listeners

app = create_app()
client = TestClient(app)


ALLOWED: list[tuple[str, int]] = [("operator", 200), ("auditor", 200), ("admin", 200)]


@pytest.mark.asyncio
@pytest.mark.parametrize("role,status", ALLOWED)
async def test_grants_list_allow(role: str, status: int, tmp_path: Path) -> None:
    """Allowed roles get 200 with empty grants list placeholder."""
    password = "disposable exact credential"
    async with listeners(tmp_path / "roles.sqlite") as (admin, _):
        with Session(admin.app.state.db_engine) as db:
            db.add(
                AdminUser(
                    username="synthetic-staff",
                    email="staff@example.test",
                    role=AdminRole(role),
                    password_hash=hash_password(password),
                )
            )
            db.commit()
        login = await admin.client.post(
            "/api/admin/auth/login", json={"username": "synthetic-staff", "password": password}
        )
        assert login.status_code == 200
        listing = await admin.client.get("/grants")
        assert listing.status_code == status
        assert listing.json()["items"] == []


def test_health_allows_viewer() -> None:
    """Viewer role allowed to read health endpoint."""
    r = client.get("/api/health", headers={"X-Role": "viewer"})
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
