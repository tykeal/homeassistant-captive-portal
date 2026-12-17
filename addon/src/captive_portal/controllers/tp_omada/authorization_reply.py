# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Strict, redacted interpretation of an Omada authorization response."""

from typing import Any

import httpx

from captive_portal.controllers.tp_omada.legacy_client import (
    OmadaAuthenticationError,
    OmadaClientError,
)


class OmadaAuthorizationUnconfirmed(OmadaClientError):
    """The controller did not provide consistent evidence that access was granted."""


class OmadaAuthorizationTransportError(OmadaClientError):
    """The transport failed while checking or dispatching authorization."""


def decode_authorization_reply(response: httpx.Response) -> dict[str, Any]:
    """Decode only successful HTTP responses; never include vendor diagnostics."""
    if response.status_code == 401:
        raise OmadaAuthenticationError("Controller authentication failed", status_code=401)
    if response.status_code >= 500:
        raise OmadaAuthorizationTransportError("Controller did not complete authorization")
    if not response.is_success:
        raise OmadaClientError("Controller refused authorization", status_code=response.status_code)
    try:
        payload = response.json()
    except ValueError as exc:
        raise OmadaAuthorizationUnconfirmed("Controller reply was not valid JSON") from exc
    if not isinstance(payload, dict):
        raise OmadaAuthorizationUnconfirmed("Malformed controller authorization reply")
    return payload


def require_authorization(payload: dict[str, Any]) -> dict[str, Any]:
    """Require integer zero and reject explicit or contradictory denial fields."""
    code = payload.get("errorCode")
    if type(code) is not int:
        raise OmadaAuthorizationUnconfirmed("Missing or invalid authorization code")
    if code == 401:
        raise OmadaAuthenticationError("Controller authentication failed", status_code=401)
    if code != 0:
        raise OmadaClientError("Controller refused authorization")
    result = payload.get("result")
    if result is None:
        result = {}
    if not isinstance(result, dict):
        raise OmadaAuthorizationUnconfirmed("Malformed controller authorization result")
    for fields in (payload, result):
        if fields.get("authorized") is False:
            raise OmadaClientError("Controller refused authorization")
        if "authorized" in fields and fields["authorized"] is not True:
            raise OmadaAuthorizationUnconfirmed("Controller did not confirm authorization")
    return result


def require_revocation(payload: dict[str, Any]) -> None:
    """Require a positive OpenAPI revoke envelope, not merely a successful HTTP status."""
    code = payload.get("errorCode")
    if type(code) is not int or code != 0:
        raise OmadaAuthorizationUnconfirmed("Controller did not confirm revocation")
    result = payload.get("result")
    if result is None:
        result = {}
    if not isinstance(result, dict):
        raise OmadaAuthorizationUnconfirmed("Malformed controller revocation result")
    for fields in (payload, result):
        if ("success" in fields and fields["success"] is not True) or (
            "authorized" in fields and fields["authorized"] is not False
        ):
            raise OmadaAuthorizationUnconfirmed("Controller did not confirm revocation")


def require_legacy_revocation(payload: dict[str, Any]) -> None:
    """Confirm a legacy short reauthorization rather than accepting a contradiction."""
    result = require_authorization(payload)
    if any("success" in fields and fields["success"] is not True for fields in (payload, result)):
        raise OmadaAuthorizationUnconfirmed("Controller did not confirm revocation")
