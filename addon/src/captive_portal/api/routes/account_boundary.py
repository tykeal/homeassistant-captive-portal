# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Preparse admission and safe response handling for credential and account JSON."""

import logging
from collections.abc import Callable, Coroutine
from typing import Annotated, Any
from uuid import UUID

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AfterValidator, BaseModel, EmailStr, StringConstraints
from sqlalchemy.engine import Engine
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.types import Message

from captive_portal.persistence.database import run_db_work
from captive_portal.security.admin_credential_limits import (
    CredentialThrottled,
    CredentialUnavailable,
)
from captive_portal.security.csrf import get_csrf_protection
from captive_portal.security.password_policy import PasswordPolicyUnavailable
from captive_portal.security.session_middleware import (
    require_current_admin,
    require_staff_principal,
)
from captive_portal.services.account_audit import (
    AccountAction,
    AccountAuthority,
    AccountDenied,
    AccountStorageUnavailable,
    AuditIdentity,
    Reason,
    record_account_denial,
)
from captive_portal.services.admin_account_service import AccountSecurity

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
    Reason.SELF_REMOVE: (403, "You cannot delete your own account."),
    Reason.CURRENT_MISMATCH: (422, "Current password is incorrect."),
    Reason.UNCHANGED: (422, "Choose a password different from your current password."),
}
_CREDENTIAL_ACTIONS: dict[str, AccountAction] = {
    "/api/admin/auth/bootstrap": "admin.bootstrap",
    "/api/admin/auth/login": "admin.login",
    "/api/admin/auth/password": "admin.password.change",
}
_ACCOUNT_ACTIONS: dict[tuple[str, str], AccountAction] = {
    ("GET", "/api/admin/accounts"): "admin.account.list",
    ("POST", "/api/admin/accounts"): "admin.account.create",
    ("PATCH", "/api/admin/accounts/{admin_id}"): "admin.account.update",
    ("DELETE", "/api/admin/accounts/{admin_id}"): "admin.account.delete",
}
_BOUNDED_ACTIONS = {*_CREDENTIAL_ACTIONS.values(), "admin.account.create"}

_API_ERRORS = {
    401: "The session or sign-in credentials are invalid.",
    403: "Administrator access or matching CSRF is required, or the operation is forbidden.",
    404: "The account was not found.",
    409: "The operation conflicts with current account state.",
    413: "Credential JSON exceeds 1,048,576 bytes.",
    422: "The fields or credential values were rejected.",
    429: "The credential attempt budget is exhausted.",
    503: "Account storage or credential workers are temporarily unavailable.",
}


class AccountErrorResponse(BaseModel):
    """Fixed safe detail; validation inputs are never included."""

    detail: str


def account_responses(success: int, *errors: int) -> dict[int | str, dict[str, Any]]:
    """Document scoped no-store responses without FastAPI's default validation payload."""
    cache_header: dict[str, dict[str, Any]] = {
        "Cache-Control": {"schema": {"type": "string", "const": "no-store"}}
    }
    responses: dict[int | str, dict[str, Any]] = {success: {"headers": cache_header}}
    for code in errors:
        headers = dict(cache_header)
        if code == 429:
            headers["Retry-After"] = {"schema": {"type": "integer", "minimum": 1}}
        responses[code] = {
            "model": AccountErrorResponse,
            "description": _API_ERRORS[code],
            "headers": headers,
        }
    return responses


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


def account_authority(request: Request) -> AccountAuthority:
    """Return authority established before parsing an account write."""
    authority: AccountAuthority = request.state.account_authority
    return authority


def clear_account_cookies(request: Request, response: Response) -> None:
    """Clear the initiating session and CSRF cookies after durable revocation."""
    session = request.app.state.session_config
    response.delete_cookie(
        session.cookie_name,
        secure=session.cookie_secure,
        httponly=session.cookie_httponly,
        samesite=session.cookie_samesite,
    )
    csrf = get_csrf_protection().config
    response.delete_cookie(
        csrf.cookie_name,
        secure=csrf.cookie_secure,
        httponly=csrf.cookie_httponly,
        samesite=csrf.cookie_samesite,
    )


def _authorize_account(request: Request, action: AccountAction) -> None:
    """Apply live role and CSRF checks before parsing or target lookup."""
    try:
        principal = (
            require_staff_principal(request)
            if action == "admin.password.change"
            else require_current_admin(request)
        )
    except HTTPException as exc:
        raise AccountDenied(Reason.SESSION if exc.status_code == 401 else Reason.ROLE) from None
    if action == "admin.account.list":
        return
    if not get_csrf_protection().allows_json(request):
        raise AccountDenied(Reason.CSRF)
    request.state.account_authority = AccountAuthority(
        principal,
        request.app.state.session_store,
        request.app.state.session_config,
        request.state.session_id,
    )


def _target_hint(request: Request) -> UUID | None:
    """Accept an audit-only target lookup hint once staff and CSRF checks succeeded."""
    if not hasattr(request.state, "account_authority") or "admin_id" not in request.path_params:
        return None
    try:
        return UUID(request.path_params["admin_id"])
    except ValueError:
        return None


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
        target_id = (
            principal.account_id
            if action == "admin.password.change" and principal is not None
            else _target_hint(request)
        )
        await run_db_work(
            record_account_denial, engine, action, reason, principal, target, target_id
        )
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
        method = next(iter(self.methods or ()), "")
        action = _CREDENTIAL_ACTIONS.get(self.path) or _ACCOUNT_ACTIONS.get((method, self.path))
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
            parsed_request = await self._prepare(request, action)
            response = await handler(parsed_request)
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

    async def _prepare(self, request: Request, action: AccountAction) -> Request:
        """Check permissions and enforce the body rules before FastAPI sees the request."""
        if action.startswith("admin.account.") or action == "admin.password.change":
            _authorize_account(request, action)
        if action in _BOUNDED_ACTIONS:
            return await _admit_json(request)
        if action == "admin.account.delete":
            async for chunk in request.stream():
                if chunk:
                    raise AccountDenied(Reason.VALIDATION)
        return request
