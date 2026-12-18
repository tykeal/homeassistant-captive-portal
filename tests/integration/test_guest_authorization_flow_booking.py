# SPDX-FileCopyrightText: 2025 Andrew Grimberg <tykeal@bardicgrove.org>
#
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for guest authorization flow with booking code."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from captive_portal.app import create_app
from captive_portal.models.ha_integration_config import HAIntegrationConfig, IdentifierAttr
from captive_portal.models.rental_control_event import RentalControlEvent
from captive_portal.services.vlan_validation_service import (
    VlanValidationResult,
    VlanValidationService,
)

from .conftest import extract_csrf_token


@pytest.mark.asyncio
class TestGuestAuthorizationFlowBooking:
    """Test end-to-end guest flow with booking code (direct + redirect)."""

    async def test_direct_access_booking_auth(self, db_session: Session) -> None:
        """A booking code cannot grant Wi-Fi without checked controller evidence."""
        # Setup integration and event
        config = HAIntegrationConfig(
            integration_id="rental1",
            identifier_attr=IdentifierAttr.SLOT_CODE,
            checkout_grace_minutes=15,
        )
        db_session.add(config)

        now = datetime.now(UTC)
        event = RentalControlEvent(
            integration_id="rental1",
            event_index=0,
            start_utc=now - timedelta(hours=1),
            end_utc=now + timedelta(hours=23),
            slot_code="1234",
            slot_name="Smith",
            last_four="5678",
            raw_attributes="{}",
        )
        db_session.add(event)
        db_session.commit()

        app = create_app()
        client = TestClient(app)

        # Direct GET to auth page
        response = client.get("/guest/authorize")
        assert response.status_code == 200

        # Extract CSRF token from form HTML
        csrf_token = extract_csrf_token(response.text)

        # POST booking code with CSRF token
        response = client.post(
            "/guest/authorize",
            data={"code": "1234", "device_id": "device456", "csrf_token": csrf_token},
            headers={"X-MAC-Address": "AA:BB:CC:DD:EE:FF"},
        )

        assert response.status_code == 503

    async def test_redirect_access_booking_auth(self, db_session: Session) -> None:
        """Redirect from detection URL with booking code."""
        config = HAIntegrationConfig(
            integration_id="rental1",
            identifier_attr=IdentifierAttr.SLOT_CODE,
            checkout_grace_minutes=15,
        )
        db_session.add(config)

        now = datetime.now(UTC)
        event = RentalControlEvent(
            integration_id="rental1",
            event_index=0,
            start_utc=now - timedelta(hours=1),
            end_utc=now + timedelta(hours=23),
            slot_code="5678",
            slot_name="Doe",
            last_four="1234",
            raw_attributes="{}",
        )
        db_session.add(event)
        db_session.commit()

        app = create_app()
        client = TestClient(app)

        # Access via detection URL
        response = client.get("/hotspot-detect.html?continue=http://example.com/page")

        # Should redirect to auth
        assert response.status_code in [200, 302, 307]


@pytest.mark.parametrize(
    ("vid", "unknown", "detail"),
    [
        (
            "3098",
            False,
            (
                "Wi-Fi access isn't available from this connection. "
                "Connect to the Wi-Fi network your host provided, then try again."
            ),
        ),
        (
            None,
            False,
            (
                "Close this page and reopen the portal from your device's Wi-Fi sign-in prompt, "
                "not from a bookmark. If the prompt doesn't appear, ask your host for help."
            ),
        ),
        ("3098", True, "Wi-Fi access couldn't be completed. Ask your host for help."),
    ],
)
def test_network_denial_on_combined_app_keeps_json_shape(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    vid: str | None,
    unknown: bool,
    detail: str,
) -> None:
    """Keep JSON-only detail safe for already-denied network decisions."""
    now = datetime.now(UTC)
    db_session.add(
        HAIntegrationConfig(
            integration_id="fixture-calendar",
            identifier_attr=IdentifierAttr.SLOT_CODE,
            allowed_vlans=[3097],
        )
    )
    db_session.add(
        RentalControlEvent(
            integration_id="fixture-calendar",
            event_index=0,
            start_utc=now - timedelta(hours=1),
            end_utc=now + timedelta(hours=1),
            slot_code="763912",
            raw_attributes="{}",
        )
    )
    db_session.commit()
    if unknown:
        validate = VlanValidationService.validate_booking_vlan

        def unexpected_reason(
            self: VlanValidationService, raw: str | None, integration: HAIntegrationConfig
        ) -> VlanValidationResult:
            """Keep the original denial but supply an unrecognized reason."""
            result = validate(self, raw, integration)
            assert not result.allowed
            return replace(result, reason="unexpected_fixture_reason")

        monkeypatch.setattr(VlanValidationService, "validate_booking_vlan", unexpected_reason)

    client = TestClient(create_app())
    form = client.get("/guest/authorize")
    fields = {
        "code": "763912",
        "csrf_token": extract_csrf_token(form.text),
        "client_mac": "AA-BB-CC-DD-EE-FF",
    }
    if vid is not None:
        fields["vid"] = vid
    response = client.post("/guest/authorize", data=fields, follow_redirects=False)
    assert response.status_code == 403
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"detail": detail}
