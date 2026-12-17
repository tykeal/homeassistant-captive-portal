# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Integration tests for Omada settings UI routes."""

from __future__ import annotations

from collections.abc import Generator
from html.parser import HTMLParser
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import quote_plus

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from captive_portal.controllers.tp_omada.adapter_factory import OmadaRuntimeConfig
from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.omada_config import OmadaConfig

_TEST_RUNTIME = OmadaRuntimeConfig(
    selected_backend="openapi",
    selection_reason="test runtime",
    base_url="https://omada.test:8043",
    controller_id="0123456789ab",
    site_name="Default",
    verify_ssl=True,
)


class _InputValueExtractor(HTMLParser):
    """Collect input values by name from rendered form HTML."""

    def __init__(self) -> None:
        """Initialize an empty input value mapping."""
        super().__init__()
        self.values: dict[str, str | None] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Record values from input tags with a name attribute."""
        if tag != "input":
            return

        attr_dict = dict(attrs)
        name = attr_dict.get("name")
        if name is not None:
            self.values[name] = attr_dict.get("value")


def _extract_input_values(html: str) -> dict[str, str | None]:
    """Return rendered form input values keyed by field name."""
    parser = _InputValueExtractor()
    parser.feed(html)
    return parser.values


@pytest.fixture
def admin_role_user(db_session: Session) -> Generator[AdminUser, None, None]:
    """Create an admin-role user for testing.

    Args:
        db_session: Database session.

    Yields:
        AdminUser with admin role.
    """
    from captive_portal.security.password_hashing import hash_password

    user = AdminUser(
        username="omadaadmin",
        password_hash=hash_password("SecureP@ss123"),
        email="omadaadmin@example.com",
        role=AdminRole.ADMIN,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    yield user
    db_session.delete(user)
    db_session.commit()


@pytest.fixture
def authenticated_client(client: TestClient, admin_role_user: AdminUser) -> TestClient:
    """Return a client with an authenticated admin session.

    The CSRF token from login is stored as a cookie for form submissions.

    Args:
        client: Test HTTP client.
        admin_role_user: Admin user fixture.

    Returns:
        Authenticated TestClient.
    """
    response = client.post(
        "/api/admin/auth/login",
        json={"username": "omadaadmin", "password": "SecureP@ss123"},
    )
    assert response.status_code == 200
    # The login response includes a csrf_token in JSON body.
    # The server also sets it as a cookie, but since the cookie is
    # Secure=True and TestClient uses HTTP, we must set it manually.
    csrf_token = response.json().get("csrf_token", "")
    if csrf_token:
        # Clear any existing csrftoken cookies to avoid conflict
        client.cookies.delete("csrftoken")
        client.cookies.set("csrftoken", csrf_token)
    return client


class TestOmadaSettingsGet:
    """Tests for GET /admin/omada-settings/."""

    def test_default_get_does_not_save_revision(
        self, authenticated_client: TestClient, db_session: Session
    ) -> None:
        """Rendering defaults must not create an accepted configuration."""
        assert db_session.get(OmadaConfig, 1) is None
        assert authenticated_client.get("/admin/omada-settings/").status_code == 200
        assert db_session.get(OmadaConfig, 1) is None

    def test_renders_form(self, authenticated_client: TestClient) -> None:
        """GET returns 200 with form elements."""
        response = authenticated_client.get("/admin/omada-settings/")
        assert response.status_code == 200
        assert "controller_url" in response.text
        assert "username" in response.text
        assert "password" in response.text
        assert "csrf_token" in response.text

    def test_shows_masked_password_when_stored(
        self,
        authenticated_client: TestClient,
        db_session: Session,
    ) -> None:
        """GET shows placeholder when password is stored."""
        config = OmadaConfig(
            id=1,
            controller_url="https://omada.test:8043",
            username="admin",
            encrypted_password="some_encrypted_value",
        )
        db_session.merge(config)
        db_session.commit()

        response = authenticated_client.get("/admin/omada-settings/")
        assert response.status_code == 200
        assert "placeholder" in response.text

    def test_shows_saved_values(
        self,
        authenticated_client: TestClient,
        db_session: Session,
    ) -> None:
        """GET shows saved config values in form fields."""
        config = OmadaConfig(
            id=1,
            controller_url="https://omada.test:8043",
            username="testoperator",
            site_name="MySite",
            controller_id="aabbccdd1122",
        )
        db_session.merge(config)
        db_session.commit()

        response = authenticated_client.get("/admin/omada-settings/")
        assert response.status_code == 200
        input_values = _extract_input_values(response.text)
        assert input_values["controller_url"] == "https://omada.test:8043"
        assert input_values["username"] == "testoperator"
        assert input_values["site_name"] == "MySite"
        assert input_values["controller_id"] == "aabbccdd1122"

    def test_requires_authentication(self, client: TestClient) -> None:
        """GET returns 401/redirect when not authenticated."""
        response = client.get("/admin/omada-settings/", follow_redirects=False)
        # Should either be 401 or redirect to login
        assert response.status_code in (401, 302, 303, 307)


class TestOmadaSettingsPost:
    """Tests for POST /admin/omada-settings/."""

    def _get_csrf_token(self, client: TestClient) -> str:
        """Extract CSRF token from the client's cookies.

        In the double-submit cookie pattern, the form field must match
        the cookie value set at login.

        Args:
            client: Authenticated test client.

        Returns:
            CSRF token string from cookie.
        """
        return client.cookies.get("csrftoken") or ""

    @pytest.mark.parametrize("mode", ["auto", "legacy", "openapi"])
    def test_explicit_disable_persists_intent_without_clearing_secrets(
        self, authenticated_client: TestClient, db_session: Session, mode: str
    ) -> None:
        """Disable can be accepted in every mode without a credential test."""
        db_session.merge(
            OmadaConfig(
                encrypted_password="retained-password",
                encrypted_client_secret="retained-client-secret",
            )
        )
        db_session.commit()
        with patch(
            "captive_portal.config.omada_config.build_omada_config", new_callable=AsyncMock
        ) as probe:
            response = authenticated_client.post(
                "/admin/omada-settings/",
                data={
                    "csrf_token": self._get_csrf_token(authenticated_client),
                    "intent": "disabled",
                    "openapi_mode": mode,
                },
                follow_redirects=False,
            )
        assert "success" in response.headers["location"]
        probe.assert_not_awaited()
        config = db_session.get(OmadaConfig, 1, populate_existing=True)
        assert config is not None
        assert config.intent == "disabled"
        assert config.settings_revision == 1
        assert config.encrypted_password == "retained-password"
        assert config.encrypted_client_secret == "retained-client-secret"

    def test_admin_test_failure_does_not_reject_committed_save(
        self, authenticated_client: TestClient, db_session: Session
    ) -> None:
        """An enabled settings revision is accepted even if its admin test fails."""
        with (
            patch(
                "captive_portal.config.omada_config.build_omada_config",
                new_callable=AsyncMock,
                return_value=_TEST_RUNTIME,
            ),
            patch(
                "captive_portal.api.routes.omada_settings_ui._test_omada_connection",
                new_callable=AsyncMock,
                return_value="error",
            ),
            patch(
                "captive_portal.api.routes.omada_settings_ui.encrypt_credential",
                return_value="test-ciphertext",
            ),
        ):
            response = authenticated_client.post(
                "/admin/omada-settings/",
                data={
                    "csrf_token": self._get_csrf_token(authenticated_client),
                    "intent": "enabled",
                    "controller_url": "https://omada.test:8043",
                    "username": "operator",
                    "password": "test-password",
                    "password_changed": "true",
                },
                follow_redirects=False,
            )
        assert "success" in response.headers["location"]
        config = db_session.get(OmadaConfig, 1, populate_existing=True)
        assert config is not None and config.intent == "enabled"
        assert config.settings_revision == 1

    def test_omitted_intent_and_rejected_save_keep_settings(
        self, authenticated_client: TestClient, db_session: Session
    ) -> None:
        """Omitting intent preserves disabled; rejection does not replace guest evidence."""
        from captive_portal.models.omada_guest_status import OmadaGuestStatus

        db_session.merge(OmadaConfig(intent="disabled", settings_revision=1))
        db_session.commit()
        form = {
            "csrf_token": self._get_csrf_token(authenticated_client),
            "controller_url": "https://omada.example.test",
        }
        response = authenticated_client.post(
            "/admin/omada-settings/", data=form, follow_redirects=False
        )
        assert "success=" in response.headers["location"]
        db_session.add(
            OmadaGuestStatus(settings_revision=2, runtime_generation="disabled", state="disabled")
        )
        db_session.commit()
        response = authenticated_client.post(
            "/admin/omada-settings/",
            data={**form, "intent": "invalid"},
            follow_redirects=False,
        )
        assert "error=" in response.headers["location"]
        config = db_session.get(OmadaConfig, 1, populate_existing=True)
        report = db_session.get(OmadaGuestStatus, 1)
        assert config is not None and config.intent == "disabled"
        assert report is not None and report.settings_revision == config.settings_revision == 2

    def test_saves_valid_settings(
        self,
        authenticated_client: TestClient,
        db_session: Session,
    ) -> None:
        """POST saves valid settings and redirects with success."""
        csrf_token = self._get_csrf_token(authenticated_client)

        with (
            patch(
                "captive_portal.config.omada_config.build_omada_config",
                new_callable=AsyncMock,
                return_value=_TEST_RUNTIME,
            ),
            patch(
                "captive_portal.api.routes.omada_settings_ui.encrypt_credential",
                return_value="test_encrypted_password",
            ),
            patch(
                "captive_portal.api.routes.omada_settings_ui._test_omada_connection",
                new_callable=AsyncMock,
                return_value="connected",
            ),
        ):
            response = authenticated_client.post(
                "/admin/omada-settings/",
                data={
                    "csrf_token": csrf_token,
                    "controller_url": "https://omada.test:8043",
                    "username": "operator",
                    "password": "secret",
                    "password_changed": "true",
                    "site_name": "TestSite",
                    "controller_id": "",
                    "verify_ssl": "true",
                },
                follow_redirects=False,
            )

        assert response.status_code == 303
        assert "success" in response.headers.get("location", "")

        # Verify DB
        db_session.expire_all()
        config = db_session.get(OmadaConfig, 1)
        assert config is not None
        assert config.controller_url == "https://omada.test:8043"
        assert config.username == "operator"
        assert config.encrypted_password == "test_encrypted_password"
        assert config.site_name == "TestSite"

    def test_preserves_password_when_not_changed(
        self,
        authenticated_client: TestClient,
        db_session: Session,
    ) -> None:
        """POST preserves existing password when password_changed is false."""
        # Set up existing config with password
        config = OmadaConfig(
            id=1,
            controller_url="https://omada.test:8043",
            username="operator",
            encrypted_password="existing_encrypted_value",
        )
        db_session.merge(config)
        db_session.commit()

        csrf_token = self._get_csrf_token(authenticated_client)

        with (
            patch(
                "captive_portal.config.omada_config.build_omada_config",
                new_callable=AsyncMock,
                return_value=_TEST_RUNTIME,
            ),
            patch(
                "captive_portal.api.routes.omada_settings_ui._test_omada_connection",
                new_callable=AsyncMock,
                return_value="connected",
            ),
        ):
            response = authenticated_client.post(
                "/admin/omada-settings/",
                data={
                    "csrf_token": csrf_token,
                    "controller_url": "https://omada.test:8043",
                    "username": "operator",
                    "password": "",
                    "password_changed": "false",
                    "site_name": "Default",
                    "controller_id": "",
                },
                follow_redirects=False,
            )

        assert response.status_code == 303

        db_session.expire_all()
        updated = db_session.get(OmadaConfig, 1)
        assert updated is not None
        assert updated.encrypted_password == "existing_encrypted_value"

    def test_rejects_invalid_url(
        self,
        authenticated_client: TestClient,
    ) -> None:
        """POST rejects invalid controller URL."""
        csrf_token = self._get_csrf_token(authenticated_client)

        response = authenticated_client.post(
            "/admin/omada-settings/",
            data={
                "csrf_token": csrf_token,
                "controller_url": "not-a-url",
                "username": "operator",
                "password": "",
                "password_changed": "false",
                "site_name": "Default",
                "controller_id": "",
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert "error" in response.headers.get("location", "")

    def test_rejects_invalid_controller_id(
        self,
        authenticated_client: TestClient,
    ) -> None:
        """POST rejects non-hex controller ID."""
        csrf_token = self._get_csrf_token(authenticated_client)

        response = authenticated_client.post(
            "/admin/omada-settings/",
            data={
                "csrf_token": csrf_token,
                "controller_url": "https://omada.test:8043",
                "username": "operator",
                "password": "",
                "password_changed": "false",
                "site_name": "Default",
                "controller_id": "not-hex!",
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert "error" in response.headers.get("location", "")

    def test_encodes_validation_error_redirect(
        self,
        authenticated_client: TestClient,
    ) -> None:
        """POST URL-encodes validation errors before redirecting."""
        csrf_token = self._get_csrf_token(authenticated_client)

        response = authenticated_client.post(
            "/admin/omada-settings/",
            data={
                "csrf_token": csrf_token,
                "controller_url": "",
                "username": "",
                "password": "",
                "password_changed": "false",
                "openapi_mode": "invalid",
                "site_name": "Default",
                "controller_id": "",
            },
            follow_redirects=False,
        )

        expected_error = quote_plus("Backend mode must be auto, openapi, or legacy")
        location = response.headers.get("location", "")
        assert response.status_code == 303
        assert f"error={expected_error}" in location
        assert "," not in location

    def test_runtime_exception_uses_generic_error(
        self,
        authenticated_client: TestClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The matching settings page renders a sanitized, revision-fenced error."""
        csrf_token = self._get_csrf_token(authenticated_client)
        caplog.set_level("ERROR", logger="captive_portal.routes.omada_settings")

        with (
            patch(
                "captive_portal.config.omada_config.build_omada_config",
                new_callable=AsyncMock,
                side_effect=RuntimeError("database password=secret&debug=true"),
            ),
            patch(
                "captive_portal.api.routes.omada_settings_ui.encrypt_credential",
                return_value="test_encrypted_password",
            ),
        ):
            response = authenticated_client.post(
                "/admin/omada-settings/",
                data={
                    "csrf_token": csrf_token,
                    "controller_url": "https://omada.test:8043",
                    "username": "operator",
                    "password": "secret",
                    "password_changed": "true",
                    "site_name": "Default",
                    "controller_id": "",
                },
                follow_redirects=False,
            )

        location = response.headers.get("location", "")
        assert response.status_code == 303
        assert "error=" not in location and "success=" in location
        assert "password" not in location
        assert "debug" not in location
        page = authenticated_client.get(location)
        assert "Settings saved, but Omada configuration could not be applied." in page.text
        assert "Admin connection test:</strong> Failed" in page.text
        assert "password=secret" not in page.text
        assert "debug=true" not in page.text
        assert "password" not in caplog.text
        assert "debug" not in caplog.text

    def test_logs_audit_event(
        self,
        authenticated_client: TestClient,
        db_session: Session,
    ) -> None:
        """POST logs audit event for config update."""
        from captive_portal.models.audit_log import AuditLog

        csrf_token = self._get_csrf_token(authenticated_client)

        with patch(
            "captive_portal.config.omada_config.build_omada_config",
            new_callable=AsyncMock,
            return_value=None,
        ):
            authenticated_client.post(
                "/admin/omada-settings/",
                data={
                    "csrf_token": csrf_token,
                    "controller_url": "",
                    "username": "",
                    "password": "",
                    "password_changed": "false",
                    "site_name": "Default",
                    "controller_id": "",
                },
                follow_redirects=False,
            )

        stmt: Any = select(AuditLog).where(AuditLog.action == "omada_config.update")
        logs = list(db_session.exec(stmt).all())
        assert len(logs) >= 1


class TestOmadaNavLink:
    """Tests for Omada nav link across admin pages."""

    def test_dashboard_has_omada_link(self, authenticated_client: TestClient) -> None:
        """Dashboard page includes Omada nav link."""
        response = authenticated_client.get("/admin/dashboard/")
        if response.status_code == 200:
            assert "omada-settings" in response.text

    def test_settings_has_omada_link(self, authenticated_client: TestClient) -> None:
        """Portal settings page includes Omada nav link."""
        response = authenticated_client.get("/admin/portal-settings/")
        assert response.status_code == 200
        assert "omada-settings" in response.text

    def test_omada_page_has_omada_link(self, authenticated_client: TestClient) -> None:
        """Omada settings page has active Omada nav link."""
        response = authenticated_client.get("/admin/omada-settings/")
        assert response.status_code == 200
        assert 'class="nav-link active">Omada' in response.text
