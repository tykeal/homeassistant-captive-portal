# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Exercise separate admin and guest status on the actual settings routes."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from captive_portal.api.routes import omada_settings_ui
from captive_portal.api.routes.omada_settings_helpers import (
    OMADA_CONNECTION_ERROR,
    AdminOmadaProbe,
    rebuild_runtime_after_save,
)
from captive_portal.config import omada_config
from captive_portal.controllers.tp_omada.adapter_factory import OmadaRuntimeConfig
from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.omada_guest_status import OmadaGuestStatus
from captive_portal.security.password_hashing import hash_password
from captive_portal.services import captive_revoke_service, captive_revoke_target
from captive_portal.services import grant_expiry_service as expiry
from captive_portal.services.guest_omada_monitor import GuestOmadaMonitor

from .conftest import extract_csrf_token
from .omada_reload_harness import Listener, listeners

_SETTINGS = "/admin/omada-settings/"
_PASSWORD = "Test-password123"


def _enabled_form(csrf: str, url: str) -> dict[str, str]:
    """Provide one complete settings form without test-specific field defaults."""
    return {
        "csrf_token": csrf,
        "intent": "enabled",
        "controller_url": url,
        "username": "operator",
        "password": _PASSWORD,
        "password_changed": "true",
    }


async def _login(listener: Listener) -> str:
    """Create and sign in an administrator through the ingress app."""
    with Session(listener.app.state.db_engine) as session:
        session.add(
            AdminUser(
                username="statusadmin",
                password_hash=hash_password(_PASSWORD),
                email="status@example.test",
                role=AdminRole.ADMIN,
            )
        )
        session.commit()
    result = await listener.client.post(
        "/api/admin/auth/login", json={"username": "statusadmin", "password": _PASSWORD}
    )
    assert result.status_code == 200
    token = result.json()["csrf_token"]
    assert isinstance(token, str)
    return token


@pytest.fixture(autouse=True)
def stop_background_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold both listeners at the handoff so the test controls evidence timing."""

    async def hold(_monitor: GuestOmadaMonitor) -> None:
        """Do not publish while the test sets up each state."""
        await asyncio.Event().wait()

    monkeypatch.setattr(GuestOmadaMonitor, "run", hold)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("intent", "age", "state", "checked_age", "confirmed", "label"),
    [
        ("enabled", 2, None, 0, False, "Pending"),
        ("enabled", 25, None, 0, False, "Unavailable"),
        ("unset", 0, "not_configured", 0, False, "Not Configured"),
        ("disabled", 0, "disabled", 0, False, "Disabled"),
        ("enabled", 0, "unavailable", 0, False, "Unavailable"),
        ("enabled", 0, "applied", 0, False, "Settings applied; guest access not yet verified"),
        ("enabled", 0, "applied", 0, True, "Guest access confirmed"),
        ("enabled", 0, "applied", 15, True, "Unavailable"),
    ],
)
async def test_guest_status_is_independent_of_admin_test(
    tmp_path: Path,
    intent: str,
    age: int,
    state: str | None,
    checked_age: int,
    confirmed: bool,
    label: str,
) -> None:
    """Render only coherent fresh evidence, with the cap independent of the worker."""
    async with listeners(tmp_path / "status.sqlite") as (ingress, guest):
        await _login(ingress)
        now = datetime.now(UTC)
        with Session(guest.app.state.db_engine) as session:
            session.add(
                OmadaConfig(
                    intent=intent, settings_revision=1, accepted_utc=now - timedelta(seconds=age)
                )
            )
            if state is not None:
                session.add(
                    OmadaGuestStatus(
                        settings_revision=1,
                        runtime_generation="private-generation",
                        state=state,
                        last_checked_utc=now - timedelta(seconds=checked_age),
                        access_confirmed=confirmed,
                    )
                )
            session.commit()
        response = await ingress.client.get(_SETTINGS)
        assert response.status_code == 200
        assert "Admin connection test:</strong> Not run" in response.text
        assert f"Guest status:</strong> {label}" in response.text
        assert "private-generation" not in response.text


@pytest.mark.asyncio
async def test_slow_admin_probe_cannot_publish_after_newer_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hold a failed probe while a second save passes and publishes independently."""
    started, release = asyncio.Event(), asyncio.Event()

    async def build(config: OmadaConfig, _logger: Any) -> OmadaRuntimeConfig:
        """Construct independent test runtimes from the persisted input."""
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake",
            base_url=config.controller_url,
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    async def probe(state: Any) -> str:
        """Return the obsolete result only after the current probe has passed."""
        if state.omada_config.base_url == "https://old.example.test":
            started.set()
            await release.wait()
            raise RuntimeError("private-probe-error")
        return "connected"

    monkeypatch.setattr(omada_config, "build_omada_config", build)
    monkeypatch.setattr(omada_settings_ui, "_test_omada_connection", probe)
    monkeypatch.setattr(omada_settings_ui, "encrypt_credential", lambda _value: "ciphertext")
    async with listeners(tmp_path / "admin-race.sqlite") as (ingress, _guest):
        csrf = await _login(ingress)

        async def submit(url: str) -> str:
            """Submit the complete enabled form on the real ingress listener."""
            result = await ingress.client.post(
                _SETTINGS,
                data=_enabled_form(csrf, url),
            )
            assert result.status_code == 303
            return result.headers["location"]

        old = asyncio.create_task(submit("https://old.example.test"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert ingress.app.state.omada_config is None
            assert "success=" in await submit("https://current.example.test")
            page = await ingress.client.get(_SETTINGS)
            assert "Admin connection test:</strong> Passed" in page.text
            assert "Guest status:</strong> Pending" in page.text
        finally:
            release.set()
            old_location = await old
        assert "error=" not in old_location
        current = getattr(ingress.app.state, "omada_config", None)
        assert isinstance(current, OmadaRuntimeConfig)
        assert current.base_url == "https://current.example.test"
        assert ingress.app.state.grant_expiry_service.omada_config is current
        page = await ingress.client.get(_SETTINGS)
        assert "Admin connection test:</strong> Passed" in page.text
        assert "private-probe-error" not in page.text


@pytest.mark.asyncio
async def test_old_redirect_cannot_display_failed_probe_for_current_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Display a probe error only while the matching settings are current."""

    async def build(config: OmadaConfig, _logger: Any) -> OmadaRuntimeConfig:
        """Return a distinct candidate for each accepted settings revision."""
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake",
            base_url=config.controller_url,
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    async def probe(state: Any) -> str:
        """Only the newer controller succeeds."""
        return "error" if state.omada_config.base_url == "https://old.example.test" else "connected"

    monkeypatch.setattr(omada_config, "build_omada_config", build)
    monkeypatch.setattr(omada_settings_ui, "_test_omada_connection", probe)
    monkeypatch.setattr(omada_settings_ui, "encrypt_credential", lambda _value: "ciphertext")
    async with listeners(tmp_path / "admin-redirect.sqlite") as (ingress, _guest):
        csrf = await _login(ingress)
        old = await ingress.client.post(
            _SETTINGS, data=_enabled_form(csrf, "https://old.example.test")
        )
        current = await ingress.client.get(old.headers["location"])
        assert OMADA_CONNECTION_ERROR in current.text
        assert "Admin connection test:</strong> Failed" in current.text
        csrf = extract_csrf_token(current.text)
        newest = await ingress.client.post(
            _SETTINGS, data=_enabled_form(csrf, "https://new.example.test")
        )
        assert newest.status_code == 303
        late = await ingress.client.get(old.headers["location"])
        assert OMADA_CONNECTION_ERROR not in late.text
        assert "Admin connection test:</strong> Passed" in late.text


@pytest.mark.asyncio
async def test_admin_settings_read_failure_never_renders_applied_or_defaults_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed without exposing driver information or replacing unknown settings."""

    async def broken() -> None:
        """Fail the coherent configuration and report read."""
        raise OperationalError("SELECT secret", {}, RuntimeError("private-database-message"))

    async with listeners(tmp_path / "unavailable.sqlite") as (ingress, _guest):
        monkeypatch.setattr(ingress.app.state.captive_omada, "read_current_settings", broken)
        await _login(ingress)
        response = await ingress.client.get(_SETTINGS)
        assert response.status_code == 200
        assert "Guest status:</strong> Unavailable" in response.text
        assert "Admin connection test:</strong> Not run" in response.text
        assert "Save Settings" not in response.text
        assert "private-database-message" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["legacy", "openapi"])
@pytest.mark.parametrize("manual", [False, True])
async def test_disable_and_restart_keep_expiry_on_the_previous_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str, manual: bool
) -> None:
    """Disable new access while retaining the last enabled expiry credentials."""
    controller = "https://previous.example.test"
    calls: list[tuple[str, str, str]] = []
    confirmed = False

    async def hold(_worker: expiry.GrantExpiryService) -> None:
        """Only explicit passes may change persisted grant state."""
        await asyncio.Event().wait()

    async def build(config: OmadaConfig, *_: object) -> OmadaRuntimeConfig:
        """Build from the durable previous settings, not the disabled form."""
        assert config.controller_url == controller
        assert config.openapi_mode == backend
        assert config.site_name == "Original"
        assert config.encrypted_password == "encrypted-legacy"
        assert config.encrypted_client_secret == "encrypted-openapi"
        return OmadaRuntimeConfig(
            selected_backend="legacy" if backend == "legacy" else "openapi",
            selection_reason="fake",
            base_url=controller,
            controller_id="0123456789ab",
            site_name=config.site_name,
            verify_ssl=True,
        )

    class Adapter:
        """Record the pinned expiry target and return an explicit outcome."""

        def __init__(self, runtime: OmadaRuntimeConfig) -> None:
            """Capture the relevant controller selection."""
            self.runtime = runtime

        async def revoke(self, **_: object) -> dict[str, bool]:
            """Do not acknowledge the first expiry attempt."""
            calls.append(
                (self.runtime.base_url, self.runtime.selected_backend, self.runtime.site_name)
            )
            return {"success": confirmed}

    monkeypatch.setattr(expiry.GrantExpiryService, "start", hold)
    monkeypatch.setattr(omada_config, "build_omada_config", build)
    monkeypatch.setattr(captive_revoke_target, "decrypt_credential", lambda _: "fake-secret")
    monkeypatch.setattr(captive_revoke_service, "build_omada_adapter", Adapter)
    path = tmp_path / "disable-expiry.sqlite"
    async with listeners(path) as (ingress, _guest):
        await _login(ingress)
        now = datetime.now(UTC)
        with Session(ingress.app.state.db_engine) as session:
            session.add(
                OmadaConfig(
                    intent="enabled",
                    controller_url=controller,
                    username="operator",
                    client_id="client",
                    site_name="Original",
                    openapi_mode=backend,
                    encrypted_password="encrypted-legacy",
                    encrypted_client_secret="encrypted-openapi",
                )
            )
            grant = AccessGrant(
                device_id="AA:BB:CC:DD:EE:FF",
                mac="AA:BB:CC:DD:EE:FF",
                controller_grant_id="known",
                start_utc=now - timedelta(hours=1),
                end_utc=now + timedelta(minutes=5 if manual else -5),
                status=GrantStatus.ACTIVE,
            )
            session.add(grant)
            session.commit()
            grant_id = grant.id
        page = await ingress.client.get(_SETTINGS)
        assert (
            await ingress.client.post(
                _SETTINGS, data={"csrf_token": extract_csrf_token(page.text), "intent": "disabled"}
            )
        ).status_code == 303
        assert ingress.app.state.omada_config is None

    async with listeners(path) as (ingress, guest):
        assert ingress.app.state.omada_config is None
        await guest.app.state.captive_omada.poll()
        assert await guest.app.state.captive_omada.admit() is None
        worker = ingress.app.state.grant_expiry_service
        if manual:
            login = await ingress.client.post(
                "/api/admin/auth/login", json={"username": "statusadmin", "password": _PASSWORD}
            )
            response = await ingress.client.post(
                f"/api/grants/{grant_id}/revoke",
                headers={"X-CSRF-Token": login.json()["csrf_token"]},
            )
            assert response.status_code == 200 and response.json()["controller_error"]
        else:
            assert await worker.process_once() == 0
        confirmed = True
        assert await worker.process_once() == (0 if manual else 1)
        if manual:
            response = await ingress.client.post(
                f"/api/grants/{grant_id}/revoke",
                headers={"X-CSRF-Token": login.json()["csrf_token"]},
            )
            assert response.status_code == 200 and response.json()["controller_error"] is None
        with Session(ingress.app.state.db_engine) as session:
            stored = session.get(AccessGrant, grant_id)
            expected = GrantStatus.REVOKED if manual else GrantStatus.EXPIRED
            assert stored is not None and stored.status == expected
    assert calls == [(controller, backend, "Original")] * 2


@pytest.mark.asyncio
async def test_admin_probe_publication_failure_keeps_save_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the separate admin fence is blocked, do not report a tested admin runtime."""
    prohibit_publication = False

    def reject_lock(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        """Break only SQLite's post-save admin publication lock."""
        if prohibit_publication and sql == "BEGIN IMMEDIATE":
            raise OperationalError(sql, {}, RuntimeError("private-database-message"))

    async def probe(
        config: OmadaConfig, test_connection: Callable[[Any], Awaitable[str | None]]
    ) -> AdminOmadaProbe:
        """A not-configured result must still win the publication fence."""
        nonlocal prohibit_publication
        result = await rebuild_runtime_after_save(config, test_connection)
        prohibit_publication = True
        return result

    monkeypatch.setattr(omada_settings_ui, "rebuild_runtime_after_save", probe)
    async with listeners(tmp_path / "admin-publish-error.sqlite") as (ingress, _guest):
        csrf = await _login(ingress)
        engine = ingress.app.state.db_engine
        event.listen(engine, "before_cursor_execute", reject_lock)
        try:
            response = await ingress.client.post(
                _SETTINGS, data={"csrf_token": csrf, "intent": "disabled"}
            )
        finally:
            event.remove(engine, "before_cursor_execute", reject_lock)
        assert prohibit_publication
        assert response.status_code == 303 and "success=" in response.headers["location"]
        with Session(engine) as session:
            config = session.get(OmadaConfig, 1)
            assert config is not None and config.intent == "disabled"
        page = await ingress.client.get(_SETTINGS)
        assert "Admin connection test:</strong> Not run" in page.text
        assert "private-database-message" not in page.text
