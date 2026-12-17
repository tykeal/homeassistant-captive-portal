# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Preparse admission and safe response handling for credential and account JSON."""

import logging
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AfterValidator, EmailStr, StringConstraints
from sqlalchemy.engine import Engine
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.types import Message

from captive_portal.persistence.database import run_db_work
from captive_portal.security.admin_credential_limits import (
    CredentialThrottled,
    CredentialUnavailable,
)
from captive_portal.security.password_policy import PasswordPolicyUnavailable
from captive_portal.services.admin_account_service import (
    AccountAction,
    AccountDenied,
    AccountSecurity,
    AccountStorageUnavailable,
    AuditIdentity,
    Reason,
    record_account_denial,
)

logger = logging.getLogger(__name__)

_LIMIT = 1_048_576
_DETAILS: dict[Reason, tuple[int, str]] = {
    Reason.INVALID_CREDENTIALS: (401, "Invalid username or password"),
    Reason.SETUP_COMPLETE: (409, "Admin account already exists. Sign in instead."),
    Reason.POLICY: (422, "Choose a password that meets the new-password requirements."),
    Reason.VALIDATION: (422, "Invalid account request. Check the submitted fields."),
    Reason.TOO_LARGE: (413, "Credential request is too large."),
    Reason.ATTEMPTS: (429, "Too many credential attempts. Try again later."),
    Reason.UNAVAILABLE: (503, "Account operation temporarily unavailable. Try again."),
    Reason.STALE: (409, "Account state changed. Reload and try again."),
    Reason.SESSION: (401, "Authentication required"),
    Reason.ROLE: (403, "Administrator access required"),
    Reason.CSRF: (403, "Invalid CSRF token. Reload and try again."),
    Reason.NOT_FOUND: (404, "Account not found."),
    Reason.DUPLICATE: (409, "Username or email is already in use."),
    Reason.LAST_ADMIN: (409, "At least one active administrator must remain."),
    Reason.SELF_REMOVE: (403, "You cannot remove your own account."),
    Reason.CURRENT_MISMATCH: (422, "Current password is incorrect."),
    Reason.UNCHANGED: (422, "Choose a password different from your current password."),
}
_CREDENTIAL_ACTIONS: dict[str, AccountAction] = {
    "/api/admin/auth/bootstrap": "admin.bootstrap",
    "/api/admin/auth/login": "admin.login",
}


def _check_username(username: str) -> str:
    """Reject blank and unencodable new names without altering exact identity."""
    if not username.strip():
        raise ValueError("Blank username")
    username.encode("utf-8")
    return username


def _check_email(email: str) -> str:
    """Enforce the maximum length after address validation and normalization."""
    if len(email) > 255:
        raise ValueError("Address too long")
    return email


type AccountUsername = Annotated[
    str, StringConstraints(min_length=1, max_length=64), AfterValidator(_check_username)
]
type AccountEmail = Annotated[EmailStr, AfterValidator(_check_email)]


def account_engine(request: Request) -> Engine:
    """Use only the engine owned by the admin listener."""
    engine: Engine | None = getattr(request.app.state, "db_engine", None)
    if engine is None:
        raise AccountStorageUnavailable("Account storage unavailable")
    return engine


def account_security(request: Request) -> AccountSecurity:
    """Return the listener's shared credential-admission state."""
    security: AccountSecurity = request.app.state.account_security
    return security


def _oversized_length(request: Request) -> bool:
    """Recognize an excessive declared length without accepting it as authoritative."""
    for raw in request.headers.getlist("content-length"):
        stripped = raw.strip()
        if stripped.isascii() and stripped.isdecimal():
            digits = stripped.lstrip("0") or "0"
            if len(digits) > len(str(_LIMIT)) or int(digits) > _LIMIT:
                return True
    return False


async def _admit_json(request: Request) -> Request:
    """Bound the stream before JSON parsing, then replay admitted bytes once."""
    if _oversized_length(request):
        raise AccountDenied(Reason.TOO_LARGE)
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > _LIMIT - len(body):
            raise AccountDenied(Reason.TOO_LARGE)
        body.extend(chunk)
    pending: bytes | None = bytes(body)

    async def receive() -> Message:
        """Return the admitted request body, then delegate disconnect events."""
        nonlocal pending
        if pending is None:
            return await request.receive()
        message: Message = {"type": "http.request", "body": pending}
        pending = None
        return message

    return Request(request.scope, receive)


async def _denial(
    request: Request,
    action: AccountAction,
    reason: Reason,
    target: AuditIdentity | None = None,
    *,
    retry_after: int | None = None,
) -> JSONResponse:
    """Audit the fixed reason and return a non-cacheable response without inputs."""
    engine = getattr(request.app.state, "db_engine", None)
    if engine is None:
        logger.error("Account denial audit unavailable")
    else:
        principal = (
            getattr(request.state, "staff_principal", None)
            if action
            not in (
                "admin.login",
                "admin.bootstrap",
            )
            else None
        )
        await run_db_work(record_account_denial, engine, action, reason, principal, target)
    status, detail = _DETAILS[reason]
    headers = {"Cache-Control": "no-store"}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


class AccountRoute(APIRoute):
    """Wrap only account-related routes, leaving unrelated validators unchanged."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Dispatch bounded and sanitized account requests."""
        handler = super().get_route_handler()
        action = _CREDENTIAL_ACTIONS.get(self.path)
        if action is None:
            return handler

        async def route(request: Request) -> Response:
            """Run the scoped admission and map project-owned account errors."""
            return await self._dispatch(request, handler, action)

        return route

    async def _dispatch(
        self,
        request: Request,
        handler: Callable[[Request], Coroutine[Any, Any, Response]],
        action: AccountAction,
    ) -> Response:
        """Apply the envelope and safe denial boundary around the normal handler."""
        try:
            response = await handler(await _admit_json(request))
        except AccountDenied as exc:
            return await _denial(request, action, exc.reason, exc.target)
        except CredentialThrottled as exc:
            return await _denial(request, action, Reason.ATTEMPTS, retry_after=exc.retry_after)
        except (
            AccountStorageUnavailable,
            CredentialUnavailable,
            PasswordPolicyUnavailable,
        ):
            return await _denial(request, action, Reason.UNAVAILABLE)
        except (RequestValidationError, HTTPException, ClientDisconnect):
            return await _denial(request, action, Reason.VALIDATION)
        except Exception:  # noqa: BLE001 - Exception messages at this boundary may contain secrets.
            logger.error("Account request could not be completed")
            return await _denial(request, action, Reason.UNAVAILABLE)
        response.headers["Cache-Control"] = "no-store"
        return response
