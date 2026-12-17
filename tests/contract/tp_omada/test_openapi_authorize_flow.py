# SPDX-FileCopyrightText: 2026 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Contract tests for Omada OpenAPI authorization flow."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from captive_portal.controllers.tp_omada.authorization_reply import require_authorization
from captive_portal.controllers.tp_omada.base_client import (
    OmadaAuthenticationError,
    OmadaClientError,
)
from captive_portal.controllers.tp_omada.openapi_adapter import OmadaOpenApiAdapter
from captive_portal.controllers.tp_omada.openapi_client import OpenApiClient


@pytest.mark.contract
@pytest.mark.asyncio
async def test_openapi_authorize_posts_documented_path_without_body() -> None:
    """OpenAPI authorize uses the documented auth endpoint without duration body."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Return token, site, and authorize responses."""
        requests.append(request)
        if request.url.path == "/openapi/authorize/token":
            return httpx.Response(
                200,
                json={"errorCode": 0, "result": {"accessToken": "token", "expiresIn": 7200}},
            )
        if request.url.path.endswith("/sites"):
            return httpx.Response(
                200,
                json={
                    "errorCode": 0,
                    "result": {
                        "data": [
                            {"siteId": "other", "name": "Not Default"},
                            {"name": "Default", "siteId": ""},
                            {"siteId": "site-1", "name": "Default"},
                        ]
                    },
                },
            )
        return httpx.Response(200, json={"errorCode": 0, "msg": ""})

    adapter = OmadaOpenApiAdapter(
        client=OpenApiClient(
            base_url="https://ctrl.test:8043",
            controller_id="0123456789ab",
            client_id="client-id",
            client_secret="client-secret",
            transport=httpx.MockTransport(handler),
        ),
        site_name="Default",
    )

    result = await adapter.authorize(
        mac="aa:bb:cc:dd:ee:ff",
        expires_at=datetime.now(UTC),
        gateway_mac="ignored",
        ap_mac="ignored",
    )

    auth_request = next(request for request in requests if request.url.path.endswith("/auth"))
    assert auth_request.url.path == (
        "/openapi/v1/0123456789ab/sites/site-1/hotspot/clients/AA-BB-CC-DD-EE-FF/auth"
    )
    assert auth_request.content == b""
    assert auth_request.headers["Authorization"] == "AccessToken=token"
    assert result == {
        "grant_id": "AA:BB:CC:DD:EE:FF",
        "status": "active",
        "mac": "AA:BB:CC:DD:EE:FF",
    }


@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wire",
    [
        {},
        {"errorCode": False},
        {"errorCode": 0, "result": {"authorized": False}},
        {"errorCode": 0, "result": {"authorized": "yes"}},
        {"errorCode": 0, "success": False},
        {"errorCode": 0, "result": {"success": False}},
        {"errorCode": 403},
        {"errorCode": 503},
        ["bad-shape"],
        "bad-json",
        "lost-reply",
        "server-error",
    ],
)
async def test_openapi_rejects_nonconfirmation_without_replay(wire: Any) -> None:
    """Reject malformed or negative responses, never reissuing an ambiguous write."""
    writes = 0

    def controller(request: httpx.Request) -> httpx.Response:
        """Keep token and site checks healthy while testing the write response."""
        nonlocal writes
        if request.url.path == "/openapi/authorize/token":
            return httpx.Response(
                200, json={"errorCode": 0, "result": {"accessToken": "token", "expiresIn": 7200}}
            )
        if request.url.path.endswith("/sites"):
            return httpx.Response(
                200, json={"errorCode": 0, "result": {"data": [{"name": "Default", "id": "site"}]}}
            )
        writes += 1
        assert writes == 1
        if wire == "lost-reply":
            raise httpx.ReadTimeout("lost authorization reply", request=request)
        if wire == "server-error":
            return httpx.Response(503)
        if wire == "bad-json":
            return httpx.Response(200, content=b"not JSON")
        return httpx.Response(200, json=wire)

    adapter = OmadaOpenApiAdapter(
        client=OpenApiClient(
            base_url="https://controller.example.test",
            controller_id="0123456789ab",
            client_id="id",
            client_secret="secret",
            transport=httpx.MockTransport(controller),
        ),
        site_name="Default",
    )
    with pytest.raises(OmadaClientError):
        await adapter.authorize(mac="AA:BB:CC:DD:EE:FF", expires_at=datetime.now(UTC))
    assert writes == 1


@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize("enveloped", [False, True])
async def test_openapi_forbidden_write_discards_token_only_for_next_attempt(
    enveloped: bool,
) -> None:
    """Do not replay a rejected write, but do not strand the next explicit attempt."""
    writes: list[str] = []
    tokens = 0

    def controller(request: httpx.Request) -> httpx.Response:
        """Reject the initial token and accept authorization only with a fresh one."""
        nonlocal tokens
        if request.url.path == "/openapi/authorize/token":
            tokens += 1
            result = {"accessToken": f"token-{tokens}", "expiresIn": 7200}
            return httpx.Response(200, json={"errorCode": 0, "result": result})
        writes.append(request.headers["Authorization"])
        if writes[-1] == "AccessToken=token-1":
            return (
                httpx.Response(200, json={"errorCode": 403}) if enveloped else httpx.Response(403)
            )
        return httpx.Response(200, json={"errorCode": 0})

    client = OpenApiClient(
        base_url="https://controller.example.test",
        controller_id="0123456789ab",
        client_id="id",
        client_secret="secret",
        transport=httpx.MockTransport(controller),
    )
    with pytest.raises(OmadaClientError):
        require_authorization(await client.post_authorization("/authorize"))
    assert writes == ["AccessToken=token-1"]
    assert tokens == 1
    assert await client.post_authorization("/authorize") == {"errorCode": 0}
    assert writes == ["AccessToken=token-1", "AccessToken=token-2"]


@pytest.mark.contract
@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [None, {"errorCode": 0, "result": None}])
async def test_openapi_bad_token_envelope_allows_later_recovery(malformed: object) -> None:
    """Classify malformed token replies without corrupting the cache."""
    replies = iter((malformed, {"errorCode": 0, "result": {"accessToken": "ready"}}))
    client = OpenApiClient(
        base_url="https://controller.example.test",
        controller_id="0123456789ab",
        client_id="id",
        client_secret="secret",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=json.dumps(next(replies)))
        ),
    )
    with pytest.raises(OmadaAuthenticationError):
        await client.get_access_token()
    assert await client.get_access_token() == "ready"
