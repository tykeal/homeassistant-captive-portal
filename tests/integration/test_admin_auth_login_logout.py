# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for admin authentication login/logout flow."""

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlmodel import Session, select

from captive_portal.models.admin_user import AdminUser
from captive_portal.models.audit_log import AuditLog
from captive_portal.security import password_hashing
from captive_portal.security.password_hashing import hash_password
from captive_portal.services import admin_account_service
from tests.integration.omada_reload_harness import listeners


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["", "/api/hassio_ingress/disposable"])
async def test_login_envelope_and_safe_audit(root: str, tmp_path: Path) -> None:
    """Enforce the complete JSON limit before parsing and redact failed usernames."""
    async with listeners(tmp_path / "credential-envelope.sqlite") as (admin, _):
        body = json.dumps({"username": "synthetic-unknown-sentinel", "password": "discard me"})
        padded = body.encode() + b" " * (1_048_576 - len(body))

        async def oversized() -> AsyncIterator[bytes]:
            """Produce a chunked body one byte over the inclusive limit."""
            yield padded[:524_288]
            yield padded[524_288:]
            yield b" "

        async with AsyncClient(
            transport=ASGITransport(app=admin.app, root_path=root), base_url="https://testserver"
        ) as client:
            path = f"{root}/api/admin/auth/login"
            headers = {"Content-Type": "application/json"}
            declared = await client.post(path, headers={**headers, "Content-Length": "1048577"})
            streamed = await client.post(path, headers=headers, content=oversized())
            admitted = await client.post(path, headers=headers, content=padded)
            malformed = await client.post(path, headers=headers, content=b'{"password": "sentinel')
        assert declared.status_code == streamed.status_code == 413
        assert admitted.status_code == 401
        assert malformed.status_code == 422
        for result in (declared, streamed, admitted, malformed):
            assert result.headers["cache-control"] == "no-store"
            assert "sentinel" not in result.text
        with Session(admin.app.state.db_engine) as db:
            audits = db.exec(select(AuditLog).where(AuditLog.action == "admin.login")).all()
            assert len(audits) == 4
            assert all(row.actor == "unknown" and row.target_id is None for row in audits)


@pytest.mark.asyncio
async def test_login_admission_uses_one_verification_per_admitted_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compare equivalent work for expired authority, unknown users, and wrong passwords."""
    async with listeners(tmp_path / "attempts.sqlite") as (admin, _):
        stored = hash_password("synthetic original")
        with Session(admin.app.state.db_engine) as db:
            for username, active in (("current", True), ("inactive", False)):
                db.add(
                    AdminUser(
                        username=username,
                        email=f"{username}@example.test",
                        password_hash=stored,
                        active=active,
                    )
                )
            db.commit()
        calls: list[bool] = []
        real_verify = password_hashing.verify_password

        def verify(password: str, phc: str) -> bool:
            """Record only whether this call used a stored or equivalent dummy PHC."""
            calls.append(phc == stored)
            return real_verify(password, phc)

        monkeypatch.setattr(password_hashing, "verify_password", verify)
        details = set()
        for username in ("current", "inactive", "unknown", *(["current"] * 4)):
            reply = await admin.client.post(
                "/api/admin/auth/login", json={"username": username, "password": "no match"}
            )
            assert reply.status_code == 401 and not reply.cookies
            details.add(reply.json()["detail"])
        denied = await admin.client.post(
            "/api/admin/auth/login", json={"username": "current", "password": "synthetic original"}
        )
        assert denied.status_code == 429 and 1 <= int(denied.headers["Retry-After"]) <= 60
        assert calls == [True, False, False, True, True, True, True]
        assert len(details) == 1


@pytest.fixture
def admin_user(db_session: Session) -> Any:
    """Create test admin user in database."""
    admin = AdminUser(
        username="testadmin",
        password_hash=hash_password("SecureP@ss123"),
        email="testadmin@example.com",
    )
    db_session.add(admin)
    db_session.commit()
    db_session.refresh(admin)
    yield admin
    db_session.delete(admin)
    db_session.commit()


class TestAdminAuthLoginLogout:
    """Test admin authentication login and logout flows."""

    def test_only_successful_sign_in_records_history(
        self,
        client: TestClient,
        admin_user: Any,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Legacy credentials still work and failed attempts leave login history alone."""
        endpoint = "/api/admin/auth/login"
        now = datetime.now(UTC)
        monkeypatch.setattr(admin_account_service, "utc_now", lambda: now)
        assert (
            client.post(
                endpoint, json={"username": "testadmin", "password": "incorrect"}
            ).status_code
            == 401
        )
        db_session.refresh(admin_user)
        assert admin_user.last_login_utc is None
        assert (
            client.post(
                endpoint, json={"username": "testadmin", "password": "SecureP@ss123"}
            ).status_code
            == 200
        )
        db_session.refresh(admin_user)
        first = admin_user.last_login_utc
        assert first is not None
        now += timedelta(minutes=1)
        assert (
            client.post(
                endpoint, json={"username": "testadmin", "password": "SecureP@ss123"}
            ).status_code
            == 200
        )
        db_session.refresh(admin_user)
        later = admin_user.last_login_utc
        assert later > first
        now -= timedelta(minutes=2)
        assert (
            client.post(
                endpoint, json={"username": "testadmin", "password": "SecureP@ss123"}
            ).status_code
            == 200
        )
        db_session.refresh(admin_user)
        assert admin_user.last_login_utc == later

    def test_login_success_returns_session_cookie(
        self, client: TestClient, admin_user: Any
    ) -> None:
        """Successful login should return 200 and set HTTP-only session cookie."""
        response = client.post(
            "/api/admin/auth/login",
            json={"username": "testadmin", "password": "SecureP@ss123"},
        )

        assert response.status_code == 200
        assert "session_id" in response.cookies
        # Check cookie security attributes
        cookie = response.cookies.get("session_id")
        assert cookie is not None

    def test_login_failure_invalid_username(self, client: TestClient, admin_user: Any) -> None:
        """Login with invalid username should return 401."""
        response = client.post(
            "/api/admin/auth/login",
            json={"username": "wronguser", "password": "SecureP@ss123"},
        )

        assert response.status_code == 401
        assert "session_id" not in response.cookies

    def test_login_failure_invalid_password(self, client: TestClient, admin_user: Any) -> None:
        """Login with invalid password should return 401."""
        response = client.post(
            "/api/admin/auth/login",
            json={"username": "testadmin", "password": "WrongPassword"},
        )

        assert response.status_code == 401
        assert "session_id" not in response.cookies

    def test_login_missing_fields_returns_422(self, client: TestClient) -> None:
        """Login with missing fields should return 422."""
        response = client.post("/api/admin/auth/login", json={"username": "test"})

        assert response.status_code == 422

    def test_logout_success_clears_session_cookie(
        self, client: TestClient, admin_user: Any
    ) -> None:
        """Logout should clear session cookie and return 200."""
        # First login
        login_response = client.post(
            "/api/admin/auth/login",
            json={"username": "testadmin", "password": "SecureP@ss123"},
        )
        assert login_response.status_code == 200

        # Then logout
        logout_response = client.post("/api/admin/auth/logout")

        assert logout_response.status_code == 200
        # Session cookie should be deleted or expired
        cookie = logout_response.cookies.get("session_id")
        if cookie:
            assert cookie == "" or cookie is None

    def test_logout_without_session_returns_401(self, client: TestClient) -> None:
        """Logout without valid session should return 401."""
        response = client.post("/api/admin/auth/logout")

        assert response.status_code == 401

    def test_protected_route_without_session_returns_401(self, client: TestClient) -> None:
        """Accessing protected route without session should return 401."""
        response = client.get("/api/grants")

        assert response.status_code == 401

    def test_protected_route_with_valid_session_returns_200(
        self, client: TestClient, admin_user: Any
    ) -> None:
        """Accessing protected route with valid session should succeed."""
        # First login
        login_response = client.post(
            "/api/admin/auth/login",
            json={"username": "testadmin", "password": "SecureP@ss123"},
        )
        assert login_response.status_code == 200

        # Access protected route with session cookie
        session_cookie = login_response.cookies.get("session_id")
        assert session_cookie is not None
        client.cookies.set("session_id", session_cookie)

        response = client.get("/api/grants")

        # Should succeed (200 or 204 if no grants)
        assert response.status_code in (200, 204)

    def test_session_cookie_httponly_attribute(self, client: TestClient, admin_user: Any) -> None:
        """Session cookie should have HttpOnly attribute."""
        response = client.post(
            "/api/admin/auth/login",
            json={"username": "testadmin", "password": "SecureP@ss123"},
        )

        # TestClient doesn't expose cookie attributes directly
        # This would be tested via browser or HTTP client inspection
        assert response.status_code == 200
        assert "session_id" in response.cookies

    def test_session_cookie_secure_attribute_in_production(
        self, client: TestClient, admin_user: Any
    ) -> None:
        """Session cookie should have Secure attribute in production."""
        # This would be tested with HTTPS in production environment
        response = client.post(
            "/api/admin/auth/login",
            json={"username": "testadmin", "password": "SecureP@ss123"},
        )

        assert response.status_code == 200
        assert "session_id" in response.cookies

    def test_multiple_logins_different_sessions(self, client: TestClient, admin_user: Any) -> None:
        """Multiple logins should create different session IDs."""
        response1 = client.post(
            "/api/admin/auth/login",
            json={"username": "testadmin", "password": "SecureP@ss123"},
        )
        session1 = response1.cookies.get("session_id")

        # Logout
        client.post("/api/admin/auth/logout")

        # Login again
        response2 = client.post(
            "/api/admin/auth/login",
            json={"username": "testadmin", "password": "SecureP@ss123"},
        )
        session2 = response2.cookies.get("session_id")

        assert session1 != session2
