# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Strict, redacted interpretation of an Omada authorization response."""

from collections.abc import Callable
from contextvars import ContextVar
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


before_authorization_post: ContextVar[Callable[[], None] | None] = ContextVar(
    "before_authorization_post", default=None
)


def mark_authorization_post() -> None:
    """Notify the owning captive request immediately before the one-shot write."""
    callback = before_authorization_post.get()
    if callback is not None:
        callback()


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
    if 500 <= code < 600:
        raise OmadaAuthorizationTransportError("Controller did not complete authorization")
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
        if ("authorized" in fields and fields["authorized"] is not True) or (
            "success" in fields and fields["success"] is not True
        ):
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
