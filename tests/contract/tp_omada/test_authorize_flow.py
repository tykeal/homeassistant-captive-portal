# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Contract test for TP-Omada authorize flow (fixture-driven)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from captive_portal.controllers.tp_omada.adapter import OmadaAdapter
from captive_portal.controllers.tp_omada.base_client import (
    OmadaClient,
    OmadaClientError,
)


@pytest.mark.contract
@pytest.mark.asyncio
async def test_omada_authorize_request_structure() -> None:
    """Authorize request must include device MAC, expires_at, site_id."""
    client = OmadaClient(
        base_url="https://ctrl.test:8043",
        controller_id="test-ctrl",
        username="user",
        password="pass",
        verify_ssl=False,
    )
    adapter = OmadaAdapter(client=client, site_id="TestSite")
    client._client = object()  # type: ignore[assignment]

    # Capture the one-shot authorization payload.
    captured_payloads: list[dict[str, Any]] = []
    captured_endpoints: list[str] = []

    async def mock_post(endpoint: str, payload: dict[str, Any], **kwargs: object) -> dict[str, Any]:
        """Capture and validate payload."""
        captured_endpoints.append(endpoint)
        captured_payloads.append(payload)
        return {"errorCode": 0, "result": {"clientId": "test-id", "authorized": True}}

    client.post_authorization = AsyncMock(side_effect=mock_post)  # type: ignore[method-assign]

    fixed_now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    expires = datetime(2026, 6, 15, 12, 15, 0, tzinfo=UTC)

    with patch(
        "captive_portal.controllers.tp_omada.legacy_adapter.datetime",
    ) as mock_dt:
        mock_dt.now.return_value = fixed_now
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        await adapter.authorize(mac="AA:BB:CC:DD:EE:FF", expires_at=expires)

    assert len(captured_payloads) == 1
    payload = captured_payloads[0]
    assert payload["clientMac"] == "AA:BB:CC:DD:EE:FF"
    assert payload["site"] == "TestSite"
    assert isinstance(payload["time"], int)
    assert payload["time"] == 900_000
    assert payload["authType"] == 4
    # upKbps/downKbps omitted when zero (not in TP-Link spec)
    assert "upKbps" not in payload
    assert "downKbps" not in payload

    # Verify correct API endpoint path
    assert captured_endpoints[0] == "/test-ctrl/api/v2/hotspot/extPortal/auth"


@pytest.mark.contract
@pytest.mark.asyncio
async def test_omada_authorize_response_success() -> None:
    """Successful authorize returns grant_id and status=active."""
    client = OmadaClient(
        base_url="https://ctrl.test:8043",
        controller_id="test-ctrl",
        username="user",
        password="pass",
    )
    adapter = OmadaAdapter(client=client, site_id="Default")
    client._client = object()  # type: ignore[assignment]

    post_authorization = AsyncMock(
        return_value={"errorCode": 0, "result": {"clientId": "grant-xyz", "authorized": True}}
    )
    client.post_authorization = post_authorization  # type: ignore[method-assign]

    result = await adapter.authorize(
        mac="AA:BB:CC:DD:EE:FF",
        expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        ap_mac="AA:BB:CC:DD:EE:FE",
    )

    _, payload = post_authorization.call_args.args
    assert payload["apMac"] == "AA:BB:CC:DD:EE:FE"
    assert "ssidName" not in payload and "radioId" not in payload
    assert result["grant_id"] == "grant-xyz"
    assert result["status"] == "active"
    assert result["mac"] == "AA:BB:CC:DD:EE:FF"


@pytest.mark.contract
@pytest.mark.asyncio
async def test_omada_authorize_response_error() -> None:
    """Failed authorize with 4xx raises OmadaClientError."""
    client = OmadaClient(
        base_url="https://ctrl.test:8043",
        controller_id="test-ctrl",
        username="user",
        password="pass",
    )
    adapter = OmadaAdapter(client=client, site_id="Default")
    client._client = object()  # type: ignore[assignment]

    client.post_authorization = AsyncMock(  # type: ignore[method-assign]
        side_effect=OmadaClientError("Client error 400: Invalid MAC", status_code=400)
    )

    with pytest.raises(OmadaClientError):
        await adapter.authorize(
            mac="INVALID",
            expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        )


@pytest.mark.contract
@pytest.mark.asyncio
async def test_omada_authorize_succeeds_via_one_shot_post() -> None:
    """Authorize delegates to the transport that cannot replay the write."""
    client = OmadaClient(
        base_url="https://ctrl.test:8043",
        controller_id="test-ctrl",
        username="user",
        password="pass",
    )
    adapter = OmadaAdapter(client=client, site_id="Default")
    client._client = object()  # type: ignore[assignment]

    client.post_authorization = AsyncMock(  # type: ignore[method-assign]
        return_value={"errorCode": 0, "result": {"clientId": "retry-ok", "authorized": True}}
    )

    result = await adapter.authorize(
        mac="AA:BB:CC:DD:EE:FF",
        expires_at=datetime(2026, 12, 31, tzinfo=UTC),
    )
    assert result["grant_id"] == "retry-ok"


@pytest.mark.contract
@pytest.mark.asyncio
async def test_omada_authorize_idempotent() -> None:
    """Repeated authorize calls with same MAC should be idempotent."""
    client = OmadaClient(
        base_url="https://ctrl.test:8043",
        controller_id="test-ctrl",
        username="user",
        password="pass",
    )
    adapter = OmadaAdapter(client=client, site_id="Default")
    client._client = object()  # type: ignore[assignment]

    client.post_authorization = AsyncMock(  # type: ignore[method-assign]
        return_value={"errorCode": 0, "result": {"clientId": "grant-1", "authorized": True}}
    )

    expires = datetime(2026, 12, 31, tzinfo=UTC)
    result1 = await adapter.authorize(mac="AA:BB:CC:DD:EE:FF", expires_at=expires)
    result2 = await adapter.authorize(mac="AA:BB:CC:DD:EE:FF", expires_at=expires)

    assert result1["grant_id"] == result2["grant_id"]
    assert client.post_authorization.call_count == 2


@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wire", "accepted"),
    [
        ({"errorCode": 0}, True),
        ({"errorCode": 0, "result": {"authorized": True}}, True),
        ({"errorCode": 0, "result": {"authorized": False}}, False),
        ({"errorCode": 0, "result": {"authorized": "true"}}, False),
        ({"errorCode": 0, "success": False}, False),
        ({"errorCode": 0, "result": {"success": False}}, False),
        ({"errorCode": False}, False),
        ({"errorCode": 4001}, False),
        ({"errorCode": 401}, False),
        ({"errorCode": 503}, False),
        ({"errorCode": 0, "result": []}, False),
        ({}, False),
        ([], False),
        ("bad-json", False),
        ("lost-reply", False),
        ("server-error", False),
        ("http-401", False),
        ("http-403", False),
    ],
)
async def test_legacy_requires_positive_wire_ack_without_replay(wire: Any, accepted: bool) -> None:
    """A missing or ambiguous legacy reply cannot activate access or repeat the POST."""
    writes = 0

    def controller(request: httpx.Request) -> httpx.Response:
        """Return the chosen wire reply once."""
        nonlocal writes
        writes += 1
        assert writes == 1
        if wire == "lost-reply":
            raise httpx.ReadTimeout("lost authorization reply", request=request)
        if wire == "server-error":
            return httpx.Response(503)
        if wire == "http-401":
            return httpx.Response(401)
        if wire == "http-403":
            return httpx.Response(403)
        if wire == "bad-json":
            return httpx.Response(200, content=b"not JSON")
        return httpx.Response(200, json=wire)

    client = OmadaClient("https://controller.example.test", "0123456789ab", "guest", "secret")
    adapter = OmadaAdapter(client)
    mac = "AA:BB:CC:DD:EE:FF"
    async with httpx.AsyncClient(transport=httpx.MockTransport(controller)) as transport:
        client._client = transport
        if accepted:
            result = await adapter.authorize(mac=mac, expires_at=datetime.now(UTC))
            assert result["status"] == "active"
            assert result["grant_id"] == mac
        else:
            with pytest.raises(OmadaClientError):
                await adapter.authorize(mac=mac, expires_at=datetime.now(UTC))
    assert writes == 1
