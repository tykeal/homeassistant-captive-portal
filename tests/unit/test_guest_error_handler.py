# SPDX-FileCopyrightText: 2026 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for guest app custom HTTPException handler.

Verifies that guest portal errors return friendly HTML error pages
instead of raw JSON responses, and that the retry URL preserves
original Omada query parameters.
"""

from __future__ import annotations

from collections.abc import Generator

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

from captive_portal import guest_errors
from captive_portal.config.settings import AppSettings
from captive_portal.guest_app import create_guest_app


@pytest.fixture
def guest_app() -> FastAPI:
    """Create guest app for error handler testing."""
    app = create_guest_app(settings=AppSettings(db_path=":memory:"))

    @app.get("/test-forbidden")
    async def forbidden(request: Request, suppress_retry: bool = False) -> None:
        """Raise an HTML error with an explicitly optional retry action."""
        request.state.retry_query = "site=fixture-site"
        if suppress_retry:
            request.state.suppress_guest_retry = True
        raise HTTPException(status_code=403, detail="<restricted>")

    return app


@pytest.fixture
def guest_client(guest_app: FastAPI) -> Generator[TestClient, None, None]:
    """Test client for the guest app."""
    with TestClient(guest_app, raise_server_exceptions=False) as client:
        yield client


class TestGuestHTTPExceptionHandler:
    """Custom exception handler returns HTML, not JSON."""

    def test_404_returns_html(self, guest_client: TestClient) -> None:
        """A 404 error should render HTML, not JSON."""
        response = guest_client.get("/nonexistent-path")
        assert response.status_code == 404
        assert "text/html" in response.headers["content-type"]
        assert b"<html" in response.content

    def test_404_contains_friendly_title(self, guest_client: TestClient) -> None:
        """The 404 page should show a friendly title."""
        response = guest_client.get("/nonexistent-path")
        assert b"The requested resource was not found." in response.content

    def test_404_contains_try_again_link(self, guest_client: TestClient) -> None:
        """The error page should have a Try Again link."""
        response = guest_client.get("/nonexistent-path")
        content = response.content.decode()
        assert "Try Again" in content
        assert "/guest/authorize" in content

    def test_error_page_not_json(self, guest_client: TestClient) -> None:
        """Error responses must not be JSON."""
        response = guest_client.get("/nonexistent-path")
        assert "application/json" not in response.headers.get("content-type", "")

    def test_error_page_retry_url_defaults_to_authorize(self, guest_client: TestClient) -> None:
        """Without retry_query state the retry URL is /guest/authorize."""
        response = guest_client.get("/nonexistent-path")
        content = response.content.decode()
        assert 'href="/guest/authorize"' in content

    def test_error_page_has_no_go_back_button(self, guest_client: TestClient) -> None:
        """The Go Back button with history.back() is removed."""
        response = guest_client.get("/nonexistent-path")
        content = response.content.decode()
        assert "history.back()" not in content
        assert "Go Back" not in content

    def test_retry_suppression_is_request_local(self, guest_client: TestClient) -> None:
        """Only the flagged page omits all retry data, including the default link."""
        response = guest_client.get("/test-forbidden?suppress_retry=true")
        assert response.status_code == 403
        assert response.headers["content-type"].startswith("text/html")
        assert "<h1>Access is not available at this time.</h1>" in response.text
        assert "linear-gradient" in response.text
        assert "&lt;restricted&gt;" in response.text
        assert "retry_url" not in response.context
        assert '<div class="actions">' not in response.text
        assert 'href="/guest/authorize' not in response.text
        assert "Try Again" not in response.text
        assert "fixture-site" not in response.text

        unrelated = guest_client.get("/test-forbidden")
        assert unrelated.status_code == 403
        assert 'href="/guest/authorize?site=fixture-site"' in unrelated.text
        assert "Try Again" in unrelated.text

    def test_validation_error_uses_template_default_link(self, guest_client: TestClient) -> None:
        """Unflagged validation errors still get the template's default action."""
        response = guest_client.get("/test-forbidden?suppress_retry=invalid")
        assert response.status_code == 422
        assert "retry_url" not in response.context
        assert 'href="/guest/authorize"' in response.text


@pytest.mark.parametrize(
    ("reason", "detail"),
    [
        (
            "vlan_mismatch",
            (
                "Wi-Fi access isn't available from this connection. "
                "Connect to the Wi-Fi network your host provided, then try again."
            ),
        ),
        (
            "missing_vid",
            (
                "Close this page and reopen the portal from your device's Wi-Fi sign-in prompt, "
                "not from a bookmark. If the prompt doesn't appear, ask your host for help."
            ),
        ),
        (
            "unexpected_fixture_reason",
            "Wi-Fi access couldn't be completed. Ask your host for help.",
        ),
        (None, "Wi-Fi access couldn't be completed. Ask your host for help."),
    ],
)
def test_network_denial_selects_fixed_detail(reason: str | None, detail: str) -> None:
    """Map only approved reasons to fixed detail and suppress retry."""
    request = Request({"type": "http"})
    error = guest_errors.network_denial_error(request, reason)
    assert error.status_code == 403
    assert error.detail == detail
    assert error.headers is None
    assert request.state.suppress_guest_retry is True
