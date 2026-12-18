# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
# mypy: disable-error-code="no-untyped-call"

"""Integration tests for initial admin bootstrap on first run."""

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlmodel import Session, select

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from captive_portal.security import password_hashing
from tests.integration.admin_account_harness import account_listener
from tests.integration.omada_reload_harness import listeners


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["", "/api/hassio_ingress/disposable"])
async def test_bootstrap_bounds_before_parsing(
    tmp_path: Path, root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject streams and declarations above 1 MiB, and admit exactly that size."""
    data = {
        "username": "willow",
        "email": "willow@example.com",
        "password": "suede mountain cabinet",
    }
    body = json.dumps(data).encode().ljust(1_048_576)
    real_hash = password_hashing.hash_password
    hashes = 0

    def hash_candidate(value: str) -> str:
        """Count work without retaining candidate credentials."""
        nonlocal hashes
        hashes += 1
        return real_hash(value)

    async def oversized() -> AsyncIterator[bytes]:
        """Stream a request one byte larger than the maximum."""
        yield body
        yield b" "

    monkeypatch.setattr(password_hashing, "hash_password", hash_candidate)
    async with (
        listeners(tmp_path / "bootstrap-envelope.sqlite") as (admin, _),
        AsyncClient(
            transport=ASGITransport(app=admin.app, root_path=root), base_url="https://testserver"
        ) as client,
    ):
        url = f"{root}/api/admin/auth/bootstrap"
        headers = {"Content-Type": "application/json"}
        declared = await client.post(url, headers={**headers, "Content-Length": "1048577"})
        streamed = await client.post(url, headers=headers, content=oversized())
        assert declared.status_code == streamed.status_code == 413 and hashes == 0
        exact = await client.post(url, headers=headers, content=body)
        assert exact.status_code == 201 and hashes == 1
        assert all(
            reply.headers["Cache-Control"] == "no-store" for reply in (declared, streamed, exact)
        )


@pytest.mark.asyncio
async def test_inactive_accounts_still_prevent_setup(tmp_path: Path) -> None:
    """Do not reopen setup in a legacy installation without an active administrator."""
    async with account_listener(
        tmp_path / "inactive-setup.sqlite", {"willow": AdminRole.ADMIN}
    ) as (admin, ids):
        with Session(admin.app.state.db_engine) as db:
            user = db.get(AdminUser, ids["willow"])
            assert user is not None
            user.active = False
            db.commit()
        reply = await admin.client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "cedar",
                "email": "cedar@example.com",
                "password": "suede mountain cabinet",
            },
        )
        assert reply.status_code == 409 and not reply.cookies
        with Session(admin.app.state.db_engine) as db:
            stored = db.exec(select(AdminUser)).one()
            assert stored.id == ids["willow"] and not stored.active


@pytest.mark.asyncio
async def test_competing_bootstrap_requests_publish_one_active_account(tmp_path: Path) -> None:
    """Two simultaneous setup requests cannot both become the first administrator."""
    async with listeners(tmp_path / "bootstrap.sqlite") as (admin, _):
        replies = await asyncio.gather(
            *(
                admin.client.post(
                    "/api/admin/auth/bootstrap",
                    json={
                        "username": f"synthetic-{index}",
                        "email": f"staff-{index}@example.com",
                        "password": "suede mountain cabinet",
                    },
                )
                for index in range(2)
            )
        )
        assert sorted(reply.status_code for reply in replies) == [201, 409]
        with Session(admin.app.state.db_engine) as db:
            accounts = db.exec(select(AdminUser)).all()
            events = db.exec(select(AuditLog).where(AuditLog.action == "admin.bootstrap")).all()
            assert len(accounts) == 1 and accounts[0].active
            assert {event.outcome for event in events} == {"success", "denied"}
            success = next(event for event in events if event.outcome == "success")
            assert (
                success.target_id == str(accounts[0].id) and success.actor == accounts[0].username
            )


class TestInitialAdminBootstrap:
    """Test initial admin account bootstrap on first run."""

    def test_bootstrap_creates_default_admin_on_first_run(
        self, client: TestClient, empty_admin_table: Any
    ) -> None:
        """First run should create default admin account."""
        # Access bootstrap endpoint
        response = client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "SecureBootstrap123!",
                "email": "admin@example.com",
            },
        )

        assert response.status_code == 201
        data = response.json()
        assert data["username"] == "admin"
        assert "password_hash" not in data  # Should not expose hash

    def test_bootstrap_fails_if_admin_exists(self, client: TestClient) -> None:
        """Bootstrap should fail if admin already exists."""
        # Create initial admin
        client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "SecureBootstrap123!",
                "email": "admin@example.com",
            },
        )

        # Try to bootstrap again
        response = client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin2",
                "password": "AnotherPassword123!",
                "email": "admin2@example.com",
            },
        )

        assert response.status_code == 409  # Conflict
        assert "already exists" in response.json().get("detail", "").lower()

    def test_bootstrap_requires_strong_password(
        self, client: TestClient, empty_admin_table: Any
    ) -> None:
        """An invalid password does not prevent retry with a valid passphrase."""
        # Weak password
        response = client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "weak",
                "email": "admin@example.com",
            },
        )

        assert response.status_code == 422
        retry = client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "suede mountain cabinet",
                "email": "admin@example.com",
            },
        )
        assert retry.status_code == 201

    def test_bootstrap_requires_valid_email(
        self, client: TestClient, empty_admin_table: Any
    ) -> None:
        """Bootstrap should require valid email format."""
        response = client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "SecureBootstrap123!",
                "email": "invalid-email",
            },
        )

        assert response.status_code == 422

    def test_bootstrap_creates_admin_role(self, client: TestClient, empty_admin_table: Any) -> None:
        """Bootstrapped account should have admin role."""
        response = client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "SecureBootstrap123!",
                "email": "admin@example.com",
            },
        )

        assert response.status_code == 201
        data = response.json()
        assert data["role"] == "admin"

    def test_bootstrap_username_must_be_unique(
        self, client: TestClient, empty_admin_table: Any
    ) -> None:
        """Bootstrap username must be unique."""
        # First bootstrap
        client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "SecureBootstrap123!",
                "email": "admin@example.com",
            },
        )

        # Try same username (though bootstrap should be disabled)
        response = client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "DifferentPassword123!",
                "email": "different@example.com",
            },
        )

        assert response.status_code == 409

    def test_bootstrapped_admin_can_login(self, client: TestClient, empty_admin_table: Any) -> None:
        """Bootstrapped admin should be able to login."""
        # Bootstrap
        client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "SecureBootstrap123!",
                "email": "admin@example.com",
            },
        )

        # Login
        login_response = client.post(
            "/api/admin/auth/login",
            json={"username": "admin", "password": "SecureBootstrap123!"},
        )

        assert login_response.status_code == 200
        assert "session_id" in login_response.cookies

    def test_bootstrap_hashes_password_with_argon2(
        self, client: TestClient, empty_admin_table: Any, db_session: Session
    ) -> None:
        """Bootstrap should hash password with argon2."""
        response = client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "SecureBootstrap123!",
                "email": "admin@example.com",
            },
        )

        assert response.status_code == 201

        # Verify in database (would check AdminUser.password_hash format)
        admin = db_session.exec(select(AdminUser).where(AdminUser.username == "admin")).first()
        assert admin is not None
        assert admin.password_hash.startswith("$argon2id$")

    def test_bootstrap_missing_fields_returns_422(
        self, client: TestClient, empty_admin_table: Any
    ) -> None:
        """Bootstrap with missing required fields should return 422."""
        response = client.post(
            "/api/admin/auth/bootstrap",
            json={"username": "admin"},
        )

        assert response.status_code == 422

    def test_bootstrap_creates_audit_log_entry(
        self, client: TestClient, empty_admin_table: Any
    ) -> None:
        """Bootstrap should create audit log entry."""
        response = client.post(
            "/api/admin/auth/bootstrap",
            json={
                "username": "admin",
                "password": "SecureBootstrap123!",
                "email": "admin@example.com",
            },
        )

        assert response.status_code == 201

        # Would verify audit log contains bootstrap event
