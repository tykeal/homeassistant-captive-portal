# SPDX-FileCopyrightText: 2026 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Tests for Omada backend startup selection."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from captive_portal.controllers.tp_omada import adapter_factory
from captive_portal.controllers.tp_omada.adapter_factory import (
    OmadaBackendSelectionError,
    OmadaSelectionInput,
    select_omada_backend,
)
from captive_portal.controllers.tp_omada.openapi_client import OpenApiTokenState


def _input(**overrides: str) -> OmadaSelectionInput:
    """Build default complete selection input."""
    values = {
        "base_url": "https://ctrl.test:8043",
        "controller_id": "0123456789ab",
        "site_name": "Default",
        "verify_ssl": True,
        "openapi_mode": "auto",
        "username": "legacy-user",
        "password": "legacy-pass",
        "client_id": "client-id",
        "client_secret": "client-secret",
    }
    values.update(overrides)
    return OmadaSelectionInput(**values)  # type: ignore[arg-type]


def _token_state(token: str = "probe-token") -> OpenApiTokenState:
    """Build a fresh OpenAPI token state for selection tests."""
    return OpenApiTokenState(
        access_token=token,
        refresh_token="refresh-token",
        expires_at_monotonic=time.monotonic() + 7200,
    )


@pytest.mark.asyncio
async def test_auto_selects_openapi_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Automatic mode selects OpenAPI when the token probe succeeds."""
    probed_state = _token_state()

    async def probe_success(*_args: object) -> OpenApiTokenState:
        """Return successful probe token state."""
        return probed_state

    monkeypatch.setattr(adapter_factory, "_probe_openapi", probe_success)
    runtime = await select_omada_backend(_input(), logging.getLogger(__name__))
    assert runtime.selected_backend == "openapi"
    assert runtime.token_state is probed_state


@pytest.mark.asyncio
async def test_auto_falls_back_to_legacy_on_probe_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Automatic mode falls back to legacy when probe fails and legacy is ready."""

    async def probe_failure(*_args: object) -> None:
        """Return failed probe result."""
        return

    monkeypatch.setattr(adapter_factory, "_probe_openapi", probe_failure)
    runtime = await select_omada_backend(_input(), logging.getLogger(__name__))
    assert runtime.selected_backend == "legacy"


@pytest.mark.asyncio
async def test_auto_probe_failure_without_legacy_reports_no_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Automatic mode reports probe failure when no legacy fallback exists."""

    async def probe_failure(*_args: object) -> None:
        """Return failed probe result."""
        return

    monkeypatch.setattr(adapter_factory, "_probe_openapi", probe_failure)
    with pytest.raises(OmadaBackendSelectionError, match="OpenAPI probe failed"):
        await select_omada_backend(
            _input(username="", password=""),
            logging.getLogger(__name__),
        )


@pytest.mark.asyncio
async def test_auto_partial_openapi_without_legacy_reports_no_backend() -> None:
    """Partial OpenAPI credentials without legacy report the real failure."""
    with pytest.raises(OmadaBackendSelectionError, match="OpenAPI credentials are incomplete"):
        await select_omada_backend(
            _input(client_secret="", username="", password=""),
            logging.getLogger(__name__),
        )


@pytest.mark.asyncio
async def test_auto_partial_openapi_with_legacy_reports_fallback_reason() -> None:
    """Partial OpenAPI credentials with legacy return a precise reason."""
    runtime = await select_omada_backend(
        _input(client_secret=""),
        logging.getLogger(__name__),
    )
    assert runtime.selected_backend == "legacy"
    assert runtime.selection_reason == "OpenAPI credentials incomplete; legacy fallback selected"


@pytest.mark.asyncio
async def test_forced_openapi_does_not_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forced OpenAPI raises on failed probe instead of selecting legacy."""

    async def probe_failure(*_args: object) -> None:
        """Return failed probe result."""
        return

    monkeypatch.setattr(adapter_factory, "_probe_openapi", probe_failure)
    with pytest.raises(OmadaBackendSelectionError):
        await select_omada_backend(_input(openapi_mode="openapi"), logging.getLogger(__name__))


@pytest.mark.asyncio
async def test_forced_legacy_skips_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forced legacy selects legacy without probing OpenAPI."""
    called = False

    async def probe(*_args: object) -> OpenApiTokenState:
        """Track unexpected probe calls."""
        nonlocal called
        called = True
        return _token_state()

    monkeypatch.setattr(adapter_factory, "_probe_openapi", probe)
    runtime = await select_omada_backend(_input(openapi_mode="legacy"), logging.getLogger(__name__))
    assert runtime.selected_backend == "legacy"
    assert called is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "site_available", "expected", "operations"),
    [
        ("auto", True, "openapi", ["token", "site"]),
        ("auto", False, "legacy", ["token", "site", "login"]),
        ("legacy", True, "legacy", ["login"]),
        ("openapi", False, None, ["token", "site"]),
    ],
)
async def test_checked_selection_validates_only_permitted_backends(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    site_available: bool,
    expected: str | None,
    operations: list[str],
) -> None:
    """Guest selection requires backend-specific checks, not just a token."""
    from captive_portal.controllers.tp_omada.adapter_factory import select_checked_omada_backend
    from captive_portal.controllers.tp_omada.base_client import OmadaClientError
    from captive_portal.controllers.tp_omada.legacy_client import OmadaLegacyClient
    from captive_portal.controllers.tp_omada.openapi_adapter import OmadaOpenApiAdapter
    from captive_portal.controllers.tp_omada.openapi_client import OpenApiClient

    calls: list[str] = []

    async def token(_self: OpenApiClient) -> str:
        """Record fresh token acquisition."""
        calls.append("token")
        return "test-token"

    async def site(_self: OmadaOpenApiAdapter) -> str:
        """Look up a configured site or model an unusable OpenAPI backend."""
        calls.append("site")
        if not site_available:
            raise OmadaClientError("test site unavailable")
        return "test-site"

    async def login(_self: OmadaLegacyClient) -> None:
        """Record the hotspot session and CSRF check."""
        calls.append("login")

    monkeypatch.setattr(OpenApiClient, "get_access_token", token)
    monkeypatch.setattr(OmadaOpenApiAdapter, "get_site_id", site)
    monkeypatch.setattr(OmadaLegacyClient, "_authenticate", login)

    runtime = await select_checked_omada_backend(_input(openapi_mode=mode))
    assert (runtime.selected_backend if runtime else None) == expected
    assert calls == operations


@pytest.mark.asyncio
async def test_checked_openapi_timeout_still_allows_checked_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spend the preferred slice without taking away legacy's own timeout."""
    from captive_portal.controllers.tp_omada.adapter_factory import select_checked_omada_backend
    from captive_portal.controllers.tp_omada.legacy_client import OmadaLegacyClient
    from captive_portal.controllers.tp_omada.openapi_client import OpenApiClient

    timeout = asyncio.timeout
    slices: list[float | None] = []

    def clock(delay: float | None) -> asyncio.Timeout:
        """Expire only the first slice on the next loop turn, not after wall time."""
        slices.append(delay)
        return timeout(0 if len(slices) == 1 else delay)

    async def hang(_client: OpenApiClient) -> str:
        """Block OpenAPI authentication until it is cancelled."""
        await asyncio.Event().wait()
        raise AssertionError("OpenAPI token wait was not cancelled")

    async def login(_client: OmadaLegacyClient) -> None:
        """Allow the fallback login."""

    monkeypatch.setattr(asyncio, "timeout", clock)
    monkeypatch.setattr(OpenApiClient, "get_access_token", hang)
    monkeypatch.setattr(OmadaLegacyClient, "_authenticate", login)

    chosen = await select_checked_omada_backend(_input())
    assert chosen is not None and chosen.selected_backend == "legacy"
    assert slices == [3, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_checked_builder_discovers_with_saved_tls(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Checked selection uses its own discovery, decrypted credentials and TLS choice."""
    from captive_portal.config import omada_config
    from captive_portal.controllers.tp_omada import base_client
    from captive_portal.controllers.tp_omada.legacy_client import OmadaLegacyClient
    from captive_portal.models.omada_config import OmadaConfig

    calls: list[tuple[str, bool]] = []

    async def discover(*, base_url: str, verify_ssl: bool) -> str:
        """Record discovery on the configured transport."""
        calls.append((base_url, verify_ssl))
        return "123456789abc"

    async def authenticate(client: OmadaLegacyClient) -> None:
        """Inspect the checked login client before accepting or rejecting it."""
        assert client.password == "decrypted-test-password"
        assert client.controller_id == "123456789abc"
        assert client._client is not None
        calls.append((client.base_url, client.verify_ssl))
        if fails:
            raise base_client.OmadaAuthenticationError("test refusal")

    monkeypatch.setattr(OmadaLegacyClient, "_authenticate", authenticate)
    monkeypatch.setattr(base_client, "discover_controller_id", discover)
    monkeypatch.setattr(omada_config, "decrypt_credential", lambda _: "decrypted-test-password")
    config = OmadaConfig(
        intent="enabled",
        openapi_mode="legacy",
        controller_url="https://example.test",
        username="operator",
        encrypted_password="test-ciphertext",
        verify_ssl=False,
    )
    runtime = await omada_config.build_checked_omada_config(config)
    assert (runtime is None) is fails
    assert calls == [("https://example.test", False)] * 2
    config.intent = "disabled"
    assert await omada_config.build_checked_omada_config(config) is None
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_checked_builder_does_not_log_unusable_credentials(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Unusable stored credentials and invalid backend mode are safe failures."""
    from cryptography.fernet import InvalidToken

    from captive_portal.config import omada_config
    from captive_portal.models.omada_config import OmadaConfig

    def reject_ciphertext(_value: str) -> str:
        """Raise an error carrying fake sensitive text."""
        raise InvalidToken("fake sensitive text")

    monkeypatch.setattr(omada_config, "decrypt_credential", reject_ciphertext)
    settings = OmadaConfig(
        intent="enabled",
        controller_url="https://example.test",
        controller_id="123456789abc",
        username="operator",
        encrypted_password="fake-ciphertext",
    )
    assert await omada_config.build_checked_omada_config(settings) is None

    async def reject_mode(_input: OmadaSelectionInput) -> None:
        """Model an unsupported mode read from older storage."""
        raise OmadaBackendSelectionError("invalid test mode")

    monkeypatch.setattr(omada_config, "select_checked_omada_backend", reject_mode)
    assert await omada_config.build_checked_omada_config(settings) is None
    assert "Failed to decrypt Omada password" in caplog.text
    assert "fake sensitive text" not in caplog.text
