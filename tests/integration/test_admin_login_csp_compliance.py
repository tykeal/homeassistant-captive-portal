# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Integration tests for admin login page CSP compliance.

Verifies that the admin login page contains no inline ``<style>`` blocks
or ``style=`` attributes, so that it works correctly under
``style-src 'self'`` Content-Security-Policy.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def secure_client(db_engine: Any) -> TestClient:
    """Client backed by create_app() with SecurityHeadersMiddleware."""
    from captive_portal.app import create_app
    from captive_portal.config.settings import AppSettings

    app = create_app(AppSettings(db_path=":memory:"))
    return TestClient(app)


@pytest.mark.integration
class TestAdminLoginCSPCompliance:
    """Admin login page must not use inline styles blocked by CSP."""

    def test_no_inline_style_block(self, secure_client: TestClient) -> None:
        """Login page must not contain an inline <style> element."""
        resp = secure_client.get("/admin/login")
        assert resp.status_code == 200
        content = resp.text.lower()
        assert "<style" not in content, "Inline <style> blocks are blocked by style-src 'self'"

    def test_no_inline_style_attributes(self, secure_client: TestClient) -> None:
        """Login page must not contain HTML-declared style= attributes."""
        resp = secure_client.get("/admin/login")
        assert resp.status_code == 200
        matches = re.findall(r'\bstyle\s*=\s*["\']', resp.text, re.IGNORECASE)
        assert matches == [], f"Inline style= attributes are blocked by CSP: {matches}"

    def test_setup_form_hidden_via_css_class(self, secure_client: TestClient) -> None:
        """Setup form must use a CSS class (not inline style) to hide itself."""
        resp = secure_client.get("/admin/login")
        assert resp.status_code == 200
        setup_form_match = re.search(
            r'<(?P<tag>\w+)\b[^>]*\bid=["\']setup-form["\'][^>]*>',
            resp.text,
            re.IGNORECASE,
        )
        assert setup_form_match is not None, "Login page must contain a setup-form element"
        setup_form_tag = setup_form_match.group(0)
        class_match = re.search(
            r'\bclass\s*=\s*["\']([^"\']*)["\']',
            setup_form_tag,
            re.IGNORECASE,
        )
        assert class_match is not None, "Setup form should have a class attribute"
        class_value = class_match.group(1)
        assert re.search(r"(?:^|\s)hidden(?:\s|$)", class_value), (
            "Setup form class list should include 'hidden'"
        )

    def test_admin_css_contains_login_styles(self, secure_client: TestClient) -> None:
        """admin.css must contain the login-specific classes."""
        resp = secure_client.get("/static/themes/default/admin.css")
        assert resp.status_code == 200
        css = resp.text
        assert ".login-wrapper" in css
        assert ".login-card" in css
        assert ".login-error" in css
        assert ".setup-hint" in css
        assert ".hidden" in css

    def test_csp_style_src_self(self, secure_client: TestClient) -> None:
        """Admin login CSP must include style-src 'self' without unsafe-inline."""
        resp = secure_client.get("/admin/login")
        csp = resp.headers.get("Content-Security-Policy", "")
        assert "style-src 'self'" in csp
        assert "'unsafe-inline'" not in csp

    def test_creation_policy_applies_only_to_setup(self, secure_client: TestClient) -> None:
        """Show the shared policy in setup without constraining pasted legacy credentials."""
        reply = secure_client.get("/admin/login")
        login = re.search(r'<form id="login-form"[^>]*>(.*?)</form>', reply.text, re.DOTALL)
        setup = re.search(r'<form id="setup-form"[^>]*>(.*?)</form>', reply.text, re.DOTALL)
        assert login is not None and setup is not None
        assert 'autocomplete="current-password"' in login[1]
        assert "password-policy" not in login[1]
        assert 'aria-describedby="password-policy"' in setup[1]
        assert "15–128" in setup[1] and "512 UTF-8 bytes" in setup[1]
        assert setup[1].count('autocomplete="new-password"') == 2
        assert "maxlength=" not in login[1] + setup[1]
        assert "onpaste=" not in login[1] + setup[1]

    def test_admin_login_js_avoids_inline_styles(self, secure_client: TestClient) -> None:
        """admin-login.js must not write inline styles blocked by CSP."""
        resp = secure_client.get("/static/themes/default/admin-login.js")
        assert resp.status_code == 200
        js = resp.text

        style_property_assignments = re.findall(r"\.style\.[A-Za-z_$][\w$]*\s*=", js)
        style_setproperty_calls = re.findall(r"\.style\.setProperty\s*\(", js)
        style_writes = style_property_assignments + style_setproperty_calls
        assert style_writes == [], (
            f"admin-login.js must not assign inline styles via .style: {style_writes}"
        )

        assert "setAttribute('style'" not in js, (
            "admin-login.js must not set inline styles via setAttribute('style', ...)"
        )
        assert 'setAttribute("style"' not in js, (
            'admin-login.js must not set inline styles via setAttribute("style", ...)'
        )
