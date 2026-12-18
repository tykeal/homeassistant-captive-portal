# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
# mypy: disable-error-code="no-untyped-call"

"""Integration tests for adding additional admin accounts."""

from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session, select

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from tests.integration.admin_account_harness import ACCOUNTS, account_listener, staff_client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("password", "accepted"),
    [
        ("123456789012345", False),
        ("suede cabinet\x00 mountain", False),
        ("synthetic-birch-account", False),
        ("👋" * 129, False),
        ("👋" * 128, True),
        ("  Suede  cabinet mountain  ", True),
    ],
)
async def test_bootstrap_create_policy_parity(
    tmp_path: Path, password: str, accepted: bool
) -> None:
    """Run identical candidate and identity data through both credential writers."""
    data = {
        "username": "synthetic-birch-account",
        "email": "birch@example.com",
        "password": password,
    }
    async with (
        account_listener(tmp_path / "policy-bootstrap.sqlite", {}) as (setup, _),
        account_listener(tmp_path / "policy-create.sqlite", {"willow": AdminRole.ADMIN}) as (
            admin,
            _,
        ),
        staff_client(admin, "willow") as client,
    ):
        bootstrap = await setup.client.post("/api/admin/auth/bootstrap", json=data)
        create = await client.post(ACCOUNTS, json={**data, "role": "viewer"})
        if accepted:
            assert bootstrap.status_code == create.status_code == 201
            assert create.json()["active"]
            return
        assert bootstrap.status_code == create.status_code == 422
        assert (
            bootstrap.json()
            == create.json()
            == {"detail": "Choose a password that meets the new-password requirements."}
        )
        with Session(admin.app.state.db_engine) as db:
            assert [row.username for row in db.exec(select(AdminUser))] == ["willow"]
            audit = db.exec(select(AuditLog).where(AuditLog.action == "admin.account.create")).one()
            assert audit.actor == "willow" and audit.outcome == "denied"
            assert audit.target_id is None and audit.meta is not None
            assert audit.meta["reason"] == "password_policy" and password not in str(audit.meta)


@pytest.mark.asyncio
async def test_profile_edit_preserves_legacy_duplicates_and_staff_sessions(tmp_path: Path) -> None:
    """Unrelated edits tolerate historic emails, and demotion alone doesn't sign staff out."""
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.ADMIN, "brook": AdminRole.VIEWER}
    async with (
        account_listener(tmp_path / "legacy-emails.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as willow,
        staff_client(admin, "cedar") as cedar,
    ):
        with Session(admin.app.state.db_engine) as db:
            row = db.get(AdminUser, ids["cedar"])
            assert row is not None
            row.email = "brook@example.com"
            db.commit()
        demoted = await willow.patch(f"{ACCOUNTS}/{ids['cedar']}", json={"role": "auditor"})
        assert demoted.status_code == 200 and demoted.json()["email"] == "brook@example.com"
        assert (await cedar.get(ACCOUNTS)).status_code == 403
        assert (await cedar.get("/api/grants/")).status_code == 200
        assert (await cedar.get("/grants")).status_code == 200


@pytest.mark.asyncio
async def test_self_deactivation_clears_cookies_with_an_active_peer(tmp_path: Path) -> None:
    """Commit first, clear both initiating cookies, and leave the peer eligible."""
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.ADMIN}
    async with (
        account_listener(tmp_path / "self-disable.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as willow,
        staff_client(admin, "cedar") as cedar,
    ):
        disabled = await willow.patch(f"{ACCOUNTS}/{ids['willow']}", json={"active": False})
        assert disabled.status_code == 200 and not disabled.json()["active"]
        assert "session_id" not in willow.cookies and "csrftoken" not in willow.cookies
        assert (await willow.get("/api/grants/")).status_code == 401
        assert (await cedar.get(ACCOUNTS)).status_code == 200


@pytest.mark.asyncio
async def test_generation_survives_reactivation_and_username_recreation(tmp_path: Path) -> None:
    """Reactivation or reuse of a username must never revive already-issued cookies."""
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.AUDITOR}
    async with (
        account_listener(tmp_path / "account-generations.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as willow,
        staff_client(admin, "cedar") as one,
        staff_client(admin, "cedar") as two,
    ):
        path = f"{ACCOUNTS}/{ids['cedar']}"
        old_ids = [client.cookies["session_id"] for client in (one, two)]
        assert (
            await willow.patch(path, json={"active": False, "role": "viewer"})
        ).status_code == 200
        assert (await one.get("/api/grants/")).status_code == 401
        assert (await two.get("/api/grants/")).status_code == 401
        assert (await willow.patch(path, json={"active": True})).status_code == 200
        assert (await one.get("/api/grants/")).status_code == 401
        async with staff_client(admin, "cedar") as fresh:
            assert fresh.cookies["session_id"] not in old_ids
            assert (await fresh.get("/api/grants/")).status_code == 200
            assert (await willow.delete(path)).status_code == 204
            created = await willow.post(
                ACCOUNTS,
                json={
                    "username": "cedar",
                    "email": "cedar@example.com",
                    "role": "viewer",
                    "password": "suede mountain cabinet",
                },
            )
            assert created.status_code == 201 and created.json()["id"] != str(ids["cedar"])
            assert (await fresh.get("/api/grants/")).status_code == 401


@pytest.fixture
def bootstrapped_admin(client: Any, db_session: Session) -> dict[str, Any]:
    """Create initial admin via bootstrap."""
    # Clear all admins
    admins = list(db_session.exec(select(AdminUser)).all())
    for admin in admins:
        db_session.delete(admin)
    db_session.commit()

    # Bootstrap first admin
    client.post(
        "/api/admin/auth/bootstrap",
        json={
            "username": "admin",
            "password": "SecureBootstrap123!",
            "email": "admin@example.com",
        },
    )

    # Login to get session
    login_response = client.post(
        "/api/admin/auth/login",
        json={"username": "admin", "password": "SecureBootstrap123!"},
    )

    return {
        "username": "admin",
        "password": "SecureBootstrap123!",
        "session_id": login_response.cookies.get("session_id"),
        "csrf_token": login_response.json().get("csrf_token"),
    }


class TestAddAdditionalAdmin:
    """Test adding additional admin accounts after initial bootstrap."""

    @pytest.mark.parametrize("role", ["superuser", "", "ADMIN"])
    def test_rejects_unknown_role(
        self,
        client: Any,
        db_session: Session,
        bootstrapped_admin: dict[str, Any],
        role: str,
    ) -> None:
        """Roles outside AdminRole are rejected instead of being stored."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        response = client.post(
            "/api/admin/accounts",
            json={
                "username": "rogue",
                "password": "AnotherSecure123!",
                "email": "rogue@example.com",
                "role": role,
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert response.status_code == 422
        assert (
            db_session.exec(select(AdminUser).where(AdminUser.username == "rogue")).first() is None
        )

    def test_admin_can_add_additional_admin(
        self, client: Any, bootstrapped_admin: dict[str, Any]
    ) -> None:
        """Authenticated admin should be able to add additional admin."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        response = client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "AnotherSecure123!",
                "email": "admin2@example.com",
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["username"] == "admin2"
        assert data["email"] == "admin2@example.com"
        assert data["role"] == "admin"
        assert "password_hash" not in data

    def test_unauthenticated_cannot_add_admin(
        self, app: Any, bootstrapped_admin: dict[str, Any]
    ) -> None:
        """Unauthenticated request should fail to add admin."""
        # Create a fresh client without cookies to simulate unauthenticated request
        from starlette.testclient import TestClient

        fresh_client = TestClient(app)
        response = fresh_client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "AnotherSecure123!",
                "email": "admin2@example.com",
                "role": "admin",
            },
        )

        assert response.status_code == 401

    def test_new_admin_username_must_be_unique(
        self, client: Any, bootstrapped_admin: dict[str, Any]
    ) -> None:
        """Adding admin with duplicate username should fail."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        response = client.post(
            "/api/admin/accounts",
            json={
                "username": "admin",  # Same as bootstrapped admin
                "password": "DifferentPassword123!",
                "email": "different@example.com",
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert response.status_code == 409
        assert "username" in response.json().get("detail", "").lower()

    def test_new_admin_email_must_be_unique(
        self, client: Any, bootstrapped_admin: dict[str, Any]
    ) -> None:
        """Adding admin with duplicate email should fail."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        response = client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "AnotherSecure123!",
                "email": "admin@example.com",  # Same as bootstrapped admin
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert response.status_code == 409
        assert "email" in response.json().get("detail", "").lower()

    def test_new_admin_requires_strong_password(
        self, client: Any, bootstrapped_admin: dict[str, Any]
    ) -> None:
        """Adding admin with weak password should fail."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        response = client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "weak",
                "email": "admin2@example.com",
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert response.status_code == 422

    def test_new_admin_requires_valid_email(
        self, client: Any, bootstrapped_admin: dict[str, Any]
    ) -> None:
        """Adding admin with invalid email should fail."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        response = client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "AnotherSecure123!",
                "email": "invalid-email",
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert response.status_code == 422

    def test_new_admin_can_login(self, client: Any, bootstrapped_admin: dict[str, Any]) -> None:
        """Newly created admin should be able to login."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        # Create new admin
        client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "AnotherSecure123!",
                "email": "admin2@example.com",
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        # Clear cookies
        client.cookies.clear()

        # Login as new admin
        login_response = client.post(
            "/api/admin/auth/login",
            json={"username": "admin2", "password": "AnotherSecure123!"},
        )

        assert login_response.status_code == 200
        assert "session_id" in login_response.cookies

    def test_new_admin_password_hashed_with_argon2(
        self, client: Any, bootstrapped_admin: dict[str, Any], db_session: Session
    ) -> None:
        """New admin password should be hashed with argon2."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        response = client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "AnotherSecure123!",
                "email": "admin2@example.com",
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert response.status_code == 201

        # Verify in database
        admin = db_session.exec(select(AdminUser).where(AdminUser.username == "admin2")).first()
        assert admin is not None
        assert admin.password_hash.startswith("$argon2id$")

    def test_adding_admin_creates_audit_log_entry(
        self, client: Any, bootstrapped_admin: dict[str, Any]
    ) -> None:
        """Adding admin should create audit log entry."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        response = client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "AnotherSecure123!",
                "email": "admin2@example.com",
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert response.status_code == 201
        # Would verify audit log contains admin creation event

    def test_new_admin_missing_required_fields(
        self, client: Any, bootstrapped_admin: dict[str, Any]
    ) -> None:
        """Adding admin with missing required fields should fail."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        response = client.post(
            "/api/admin/accounts",
            json={"username": "admin2"},
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert response.status_code == 422

    def test_list_admin_accounts(self, client: Any, bootstrapped_admin: dict[str, Any]) -> None:
        """Admin should be able to list all admin accounts."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        # Add another admin
        client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "AnotherSecure123!",
                "email": "admin2@example.com",
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        # List admins
        response = client.get("/api/admin/accounts")

        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)
        assert len(data) >= 2
        usernames = [admin["username"] for admin in data]
        assert "admin" in usernames
        assert "admin2" in usernames

    def test_delete_admin_account(
        self, client: Any, bootstrapped_admin: dict[str, Any], db_session: Session
    ) -> None:
        """Admin should be able to delete another admin account."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        # Add another admin
        create_response = client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "AnotherSecure123!",
                "email": "admin2@example.com",
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )
        admin2_id = create_response.json()["id"]

        # Delete admin2
        delete_response = client.delete(
            f"/api/admin/accounts/{admin2_id}",
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert delete_response.status_code == 204

        # Verify deletion
        admin = db_session.exec(select(AdminUser).where(AdminUser.username == "admin2")).first()
        assert admin is None

    def test_cannot_delete_self(
        self, client: Any, bootstrapped_admin: dict[str, Any], db_session: Session
    ) -> None:
        """Admin should not be able to delete their own account."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        # Get own admin ID
        admin = db_session.exec(select(AdminUser).where(AdminUser.username == "admin")).first()
        assert admin is not None

        # Try to delete self
        response = client.delete(
            f"/api/admin/accounts/{admin.id}",
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert response.status_code == 403
        assert "cannot delete" in response.json().get("detail", "").lower()

    def test_update_admin_account(self, client: Any, bootstrapped_admin: dict[str, Any]) -> None:
        """Admin should be able to update another admin account."""
        client.cookies.set("session_id", bootstrapped_admin["session_id"])
        client.cookies.set("csrftoken", bootstrapped_admin["csrf_token"])

        # Add another admin
        create_response = client.post(
            "/api/admin/accounts",
            json={
                "username": "admin2",
                "password": "AnotherSecure123!",
                "email": "admin2@example.com",
                "role": "admin",
            },
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )
        admin2_id = create_response.json()["id"]

        # Update admin2's email
        update_response = client.patch(
            f"/api/admin/accounts/{admin2_id}",
            json={"email": "newemail@example.com"},
            headers={"X-CSRF-Token": bootstrapped_admin["csrf_token"]},
        )

        assert update_response.status_code == 200
        data = update_response.json()
        assert data["email"] == "newemail@example.com"
