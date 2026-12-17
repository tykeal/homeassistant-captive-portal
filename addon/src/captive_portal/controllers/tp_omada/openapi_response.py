# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Interpret ordinary OpenAPI read and administrative responses."""

from typing import Any

import httpx

from captive_portal.controllers.tp_omada.base_client import OmadaClientError


def parse_openapi_payload(response: httpx.Response) -> dict[str, Any]:
    """Parse non-token responses without applying the captive write contract."""
    try:
        data = response.json()
    except ValueError as exc:
        raise OmadaClientError("OpenAPI response was not valid JSON") from exc
    if not isinstance(data, dict):
        raise OmadaClientError("Invalid OpenAPI response")
    if data.get("errorCode", 0) != 0:
        code = data.get("errorCode")
        raise OmadaClientError(
            f"OpenAPI errorCode {code}",
            status_code=_status_code_from_error_code(code),
        )
    return data


def _status_code_from_error_code(code: object) -> int:
    """Map an Omada errorCode to a safe HTTP-like status code."""
    if isinstance(code, bool):
        return 400
    if isinstance(code, int):
        status_code = code
    elif isinstance(code, str):
        try:
            status_code = int(code)
        except ValueError:
            return 400
    else:
        return 400
    if 400 <= status_code <= 599:
        return status_code
    return 400
