# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Integration tests for GET-to-POST MAC passthrough in the guest portal.

Verifies that Omada query parameters (especially clientMac) survive the
GET → hidden-form-field → POST round-trip so the POST handler can
extract the device MAC address without falling back to header sniffing.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Generator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html import unescape

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from captive_portal.api.routes.guest_authorization.captive_request import CaptiveRequest
from captive_portal.config.settings import AppSettings
from captive_portal.guest_app import create_guest_app
from captive_portal.models.access_grant import AccessGrant
from captive_portal.models.audit_log import AuditLog
from captive_portal.models.ha_integration_config import HAIntegrationConfig, IdentifierAttr
from captive_portal.models.rental_control_event import RentalControlEvent
from captive_portal.models.voucher import Voucher, VoucherStatus
from captive_portal.persistence import database
from captive_portal.security.rate_limiter import RateLimiter
from captive_portal.services.vlan_validation_service import (
    VlanValidationResult,
    VlanValidationService,
)

from .conftest import extract_csrf_token


@pytest.fixture
def guest_client() -> Generator[TestClient, None, None]:
    """Create a guest-app TestClient with a file-backed DB.

    A file-backed DB is used instead of ``:memory:`` because
    SQLite in-memory databases are per-connection, causing
    tables created during lifespan ``init_db`` to be invisible
    to subsequent request sessions.

    Yields:
        TestClient wired to a fully initialised guest app.
    """
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app = create_guest_app(settings=AppSettings(db_path=db_path))
    try:
        with TestClient(app) as client:
            yield client
    finally:
        database.dispose_engine()
        try:
            os.unlink(db_path)
        except OSError:
            pass


class TestGuestPortalFormFlow:
    """GET → POST MAC passthrough integration tests."""

    def test_get_authorize_renders_client_mac(
        self,
        guest_client: TestClient,
    ) -> None:
        """GET with clientMac embeds clientMac hidden field."""
        resp = guest_client.get(
            "/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF",
        )
        assert resp.status_code == 200
        text = resp.text
        assert 'name="clientMac"' in text
        assert 'value="AA-BB-CC-DD-EE-FF"' in text

    def test_post_authorize_receives_mac_from_form(
        self,
        guest_client: TestClient,
    ) -> None:
        """POST with client_mac form field passes MAC extraction.

        The handler should reach voucher look-up and return 410
        (voucher not found) rather than 400 (MAC extraction
        failure), proving the form field was read correctly.
        """
        # Step 1: GET to obtain CSRF token from form
        get_resp = guest_client.get(
            "/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF",
        )
        csrf_token = extract_csrf_token(get_resp.text)

        # Step 2: POST with form data including client_mac
        post_resp = guest_client.post(
            "/guest/authorize",
            data={
                "client_mac": "AA-BB-CC-DD-EE-FF",
                "code": "TEST123",
                "csrf_token": csrf_token,
                "continue_url": "/guest/welcome",
            },
        )

        # Handler must pass MAC extraction (no 400) and
        # reach code validation (410 = voucher not found).
        assert post_resp.status_code == 410
        body = post_resp.text.lower()
        assert "unable to determine device mac" not in body
        assert "not found" in body

    def test_error_page_retry_url_preserves_omada_params(
        self,
        guest_client: TestClient,
    ) -> None:
        """Error pages after POST include Omada params in retry URL.

        When a POST /authorize fails the rendered error page must link
        back to /guest/authorize with the original Omada query
        parameters so the guest can try again without losing context.
        """
        # Step 1: GET to obtain CSRF token from form
        get_resp = guest_client.get(
            "/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF"
            "&site=abc123&gatewayMac=11-22-33-44-55-66&vid=100",
        )
        csrf_token = extract_csrf_token(get_resp.text)

        # Step 2: POST with form data – code is invalid → error
        post_resp = guest_client.post(
            "/guest/authorize",
            data={
                "client_mac": "AA-BB-CC-DD-EE-FF",
                "site": "abc123",
                "gateway_mac": "11-22-33-44-55-66",
                "vid": "100",
                "code": "BADCODE",
                "csrf_token": csrf_token,
            },
        )

        body = post_resp.text
        # The retry URL must contain the original Omada params
        assert "clientMac=AA-BB-CC-DD-EE-FF" in body
        assert "site=abc123" in body
        assert "gatewayMac=11-22-33-44-55-66" in body
        assert "vid=100" in body
        assert "Try Again" in body

    def test_error_page_retry_url_without_optional_params(
        self,
        guest_client: TestClient,
    ) -> None:
        """Only non-empty Omada params appear in the retry URL."""
        get_resp = guest_client.get(
            "/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF",
        )
        csrf_token = extract_csrf_token(get_resp.text)

        post_resp = guest_client.post(
            "/guest/authorize",
            data={
                "client_mac": "AA-BB-CC-DD-EE-FF",
                "code": "BADCODE",
                "csrf_token": csrf_token,
            },
        )

        body = post_resp.text
        assert "clientMac=AA-BB-CC-DD-EE-FF" in body
        # Params that were not provided should be absent
        assert "gatewayMac=" not in body
        assert "vid=" not in body

    def test_get_form_submits_via_get(
        self,
        guest_client: TestClient,
    ) -> None:
        """Form uses GET method so the template renders method=get."""
        resp = guest_client.get(
            "/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF",
        )
        assert resp.status_code == 200
        assert 'method="get"' in resp.text

    def test_get_submission_continue_param_alias(
        self,
        guest_client: TestClient,
    ) -> None:
        """Hidden continue field uses 'continue' alias."""
        resp = guest_client.get(
            "/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF",
        )
        assert 'name="continue"' in resp.text

    def test_get_submission_reaches_code_validation(
        self,
        guest_client: TestClient,
    ) -> None:
        """GET with code and csrf_token triggers authorization.

        The handler should detect form submission, reach code
        validation (410 = voucher not found), proving the GET
        submission path works end-to-end.
        """
        get_resp = guest_client.get(
            "/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF",
        )
        csrf_token = extract_csrf_token(get_resp.text)

        submit_resp = guest_client.get(
            "/guest/authorize"
            f"?clientMac=AA-BB-CC-DD-EE-FF"
            f"&code=TEST123"
            f"&csrf_token={csrf_token}"
            f"&continue=/guest/welcome",
        )

        assert submit_resp.status_code == 410
        body = submit_resp.text.lower()
        assert "unable to determine device mac" not in body
        assert "not found" in body

    def test_get_authorize_characterizes_all_omada_fields(
        self,
        guest_client: TestClient,
    ) -> None:
        """GET form preserves Omada fields, CSRF, continue, and headers."""
        resp = guest_client.get(
            "/guest/authorize"
            "?clientMac=AA-BB-CC-DD-EE-FF"
            "&clientIp=192.0.2.25"
            "&site=686982d482171c5562624ad1"
            "&apMac=11-22-33-44-55-66"
            "&gatewayMac=22-33-44-55-66-77"
            "&radioId=1"
            "&ssidName=GuestWiFi"
            "&vid=100"
            "&t=123456789"
            "&redirectUrl=https://example.test/original"
            "&continue=/guest/welcome",
        )

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/html")
        assert resp.headers.get("X-Frame-Options") == "SAMEORIGIN"
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("Referrer-Policy") == "strict-origin"
        assert resp.headers.get("Cache-Control") == "no-store"

        from tests.utils.guest_portal_characterization import normalize_guest_html

        text = normalize_guest_html(resp.text)
        assert 'method="get"' in text
        assert 'name="csrf_token" value="<csrf-token>"' in text
        for name, value in {
            "continue": "/guest/welcome",
            "clientMac": "AA-BB-CC-DD-EE-FF",
            "clientIp": "192.0.2.25",
            "site": "686982d482171c5562624ad1",
            "apMac": "11-22-33-44-55-66",
            "gatewayMac": "22-33-44-55-66-77",
            "radioId": "1",
            "ssidName": "GuestWiFi",
            "vid": "100",
            "t": "123456789",
            "redirectUrl": "https://example.test/original",
        }.items():
            assert f'name="{name}" value="{value}"' in text


@pytest.mark.parametrize(
    "case", ["unknown_booking", "invalid_code", "unknown_voucher", "early", "limit"]
)
def test_non_network_denial_keeps_detail_and_retry(guest_client: TestClient, case: str) -> None:
    """Keep non-network decisions, retry context and audit behavior unchanged."""
    app = guest_client.app
    assert isinstance(app, FastAPI)
    start = datetime.now(UTC) + timedelta(days=1)
    if case in {"unknown_booking", "early", "limit"}:
        with Session(app.state.db_engine) as session:
            session.add(
                HAIntegrationConfig(
                    integration_id="fixture", identifier_attr=IdentifierAttr.SLOT_CODE
                )
            )
            if case == "early":
                session.add(
                    RentalControlEvent(
                        integration_id="fixture",
                        event_index=0,
                        start_utc=start,
                        end_utc=start + timedelta(days=1),
                        slot_code="9012",
                        raw_attributes="{}",
                    )
                )
            session.commit()
    if case == "limit":
        limiter = RateLimiter(max_attempts=1)
        app.dependency_overrides[RateLimiter] = lambda: limiter

    code, status, detail, errors = {
        "unknown_booking": ("9012", 404, "Booking not found", ["booking_not_found"]),
        "invalid_code": ("X", 400, "Invalid authorization code", ["invalid_code_format"]),
        "unknown_voucher": (
            "FIXTURE01",
            410,
            "This code was not found.",
            ["voucher_redemption_failed"],
        ),
        "early": (
            "9012",
            403,
            (
                f"Your booking begins on {start:%Y-%m-%d at %H:%M} UTC. "
                "Early check-in is available 60 minutes before this time."
            ),
            ["booking_outside_window"],
        ),
        "limit": (
            "9012",
            429,
            "Too many authorization attempts. Please try again later.",
            ["booking_not_found", None],
        ),
    }[case]
    form = guest_client.get("/guest/authorize")
    data = {
        "code": code,
        "csrf_token": extract_csrf_token(form.text),
        "client_mac": "AA-BB-CC-DD-EE-FF",
        "site": "fixture-site",
        "vid": "100",
    }
    if case == "limit":
        first = guest_client.post("/guest/authorize", data=data)
        assert first.status_code == 404
    response = guest_client.post("/guest/authorize", data=data, follow_redirects=False)
    assert response.status_code == status
    assert response.headers["content-type"].startswith("text/html")
    assert "location" not in response.headers
    assert f"<p>{detail}</p>" in unescape(response.text)
    if case == "early":
        assert "<h1>Access is not available at this time.</h1>" in response.text
    assert 'href="/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF' in response.text
    assert "site=fixture-site" in response.text
    assert "vid=100" in response.text
    assert "Try Again" in response.text
    with Session(app.state.db_engine) as session:
        assert not session.exec(select(AccessGrant)).all()
        entries = session.exec(select(AuditLog).where(AuditLog.action == "guest.authorize")).all()
        assert [(entry.meta or {}).get("error") for entry in entries] == errors
        assert [entry.outcome for entry in entries] == (
            ["denied", "rate_limited"] if case == "limit" else ["denied"]
        )
        if case == "limit":
            assert (entries[-1].meta or {})["retry_after"] > 0


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("credential", ["booking", "voucher"])
@pytest.mark.parametrize(
    ("vid", "reason", "detail"),
    [
        (
            "3098",
            "vlan_mismatch",
            (
                "Wi-Fi access isn't available from this connection. "
                "Connect to the Wi-Fi network your host provided, then try again."
            ),
        ),
        (
            None,
            "missing_vid",
            (
                "Close this page and reopen the portal from your device's Wi-Fi sign-in prompt, "
                "not from a bookmark. If the prompt doesn't appear, ask your host for help."
            ),
        ),
        (
            "3098",
            "unexpected_fixture_reason",
            "Wi-Fi access couldn't be completed. Ask your host for help.",
        ),
    ],
)
def test_network_denial_only_shows_safe_guidance(
    guest_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    credential: str,
    vid: str | None,
    reason: str,
    detail: str,
) -> None:
    """Exercise existing denial exits with synthetic records and verify private audit/state."""
    app = guest_client.app
    assert isinstance(app, FastAPI)
    engine = app.state.db_engine
    code = "763912" if credential == "booking" else "FIXTUREVOUCHER"
    with Session(engine) as session:
        if credential == "booking":
            now = datetime.now(UTC)
            session.add(
                HAIntegrationConfig(
                    integration_id="fixture-calendar",
                    identifier_attr=IdentifierAttr.SLOT_CODE,
                    allowed_vlans=[3097],
                )
            )
            session.add(
                RentalControlEvent(
                    integration_id="fixture-calendar",
                    event_index=0,
                    start_utc=now - timedelta(hours=1),
                    end_utc=now + timedelta(hours=1),
                    slot_code=code,
                    raw_attributes="{}",
                )
            )
        else:
            session.add(Voucher(code=code, duration_minutes=60, allowed_vlans=[3097]))
        session.commit()

    async def unexpected_access(*_args: object, **_kwargs: object) -> None:
        """Fail if a denied submission reaches reservation or controller completion."""
        pytest.fail("A network denial must not reserve or complete authorization")

    for boundary in ("reserve_booking", "reserve_voucher", "complete"):
        monkeypatch.setattr(CaptiveRequest, boundary, unexpected_access)
    if reason == "unexpected_fixture_reason":
        validate = VlanValidationService._validate_vlan

        def unexpected_reason(
            self: VlanValidationService, raw: str | None, vlans: list[int] | None
        ) -> VlanValidationResult:
            """Replace only the diagnostic on an already denied result."""
            result = validate(self, raw, vlans)
            assert not result.allowed
            return replace(result, reason=reason)

        monkeypatch.setattr(VlanValidationService, "_validate_vlan", unexpected_reason)

    form = guest_client.get("/guest/authorize")
    csrf = extract_csrf_token(form.text)
    device_mac = "AA-BB-CC-DD-EE-FF"
    gateway_mac = "11-22-33-44-55-66"
    site = "fixture-site"
    ssid = "FixtureWiFi"
    destination = "https://example.test/fixture-continuation"
    fields = {"code": code, "csrf_token": csrf, "site": site}
    if vid is not None:
        fields["vid"] = vid
    if method == "GET":
        response = guest_client.get(
            "/guest/authorize",
            params={
                **fields,
                "clientMac": device_mac,
                "gatewayMac": gateway_mac,
                "ssidName": ssid,
                "continue": destination,
            },
            follow_redirects=False,
        )
    else:
        response = guest_client.post(
            "/guest/authorize",
            data={
                **fields,
                "client_mac": device_mac,
                "gateway_mac": gateway_mac,
                "ssid_name": ssid,
                "continue_url": destination,
            },
            follow_redirects=False,
        )

    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    assert "location" not in response.headers and "grant_id" not in response.cookies
    with Session(engine) as session:
        assert not session.exec(select(AccessGrant)).all()
        if credential == "voucher":
            voucher = session.get(Voucher, code)
            assert voucher is not None
            assert voucher.status == VoucherStatus.UNUSED and voucher.redeemed_count == 0
            assert voucher.activated_utc is None and voucher.last_redeemed_utc is None
        (entry,) = session.exec(select(AuditLog).where(AuditLog.action == "guest.authorize")).all()
        assert entry.outcome == "denied"
        assert (entry.target_type, entry.target_id) == (credential, code)
        assert entry.meta is not None
        assert entry.meta == {
            "client_ip": entry.actor.removeprefix("guest@"),
            "mac": device_mac.replace("-", ":"),
            "error": "vlan_check_failed",
            "vlan_allowed": False,
            "vlan_reason": reason,
            "vlan_device_vid": int(vid) if vid else None,
            "vlan_allowed_vlans": [3097],
        }

    body = unescape(response.text)
    assert "<h1>Access is not available at this time.</h1>" in body
    assert '<p class="status-code">Error 403</p>' in body
    assert "linear-gradient" in body
    rendered_detail = re.search(r'<div class="error-details">\s*<p>(.*?)</p>', body)
    assert rendered_detail is not None
    assert rendered_detail.group(1) == detail
    assert "retry_url" not in response.context
    assert ">Try Again</a>" not in body
    for private in (
        code,
        csrf,
        site,
        ssid,
        gateway_mac,
        device_mac,
        device_mac.replace("-", ":"),
        destination,
        "fixture-continuation",
        "fixture-calendar",
        "3097",
        "3098",
        reason,
        "vlan_check_failed",
        "vlan_allowed_vlans",
        "clientMac=",
        "gatewayMac=",
        "vid=",
        "continue=",
        "booking",
        "voucher",
        "code is",
        '<div class="actions">',
        'href="/guest/authorize',
        "<input",
        "<form",
    ):
        assert private.casefold() not in body.casefold()
