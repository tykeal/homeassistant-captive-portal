# SPDX-FileCopyrightText: 2025 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""
Admin authentication routes (login, logout, bootstrap, status).

Implements:
- Auth status check (first-run detection)
- Admin login with session creation
- Admin logout with session destruction
- Bootstrap initial admin account (first-run only)
"""

from typing import Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session, select

from captive_portal.api.routes.account_boundary import (
    AccountEmail,
    AccountRoute,
    AccountUsername,
    account_authority,
    account_engine,
    account_responses,
    account_security,
    clear_account_cookies,
)
from captive_portal.models.admin_user import AdminUser
from captive_portal.persistence.database import get_session
from captive_portal.security.csrf import CSRFProtection, get_csrf_protection
from captive_portal.services.admin_account_service import bootstrap_account, sign_in
from captive_portal.services.admin_password_service import rotate_password

router = APIRouter(prefix="/api/admin/auth", tags=["admin-auth"], route_class=AccountRoute)


class AuthStatusResponse(BaseModel):
    """Auth status response indicating whether initial setup is needed."""

    needs_setup: bool


@router.get("/status", response_model=AuthStatusResponse)
async def auth_status(
    db: Session = Depends(get_session),
) -> AuthStatusResponse:
    """
    Check whether initial admin setup is needed.

    Returns ``needs_setup: true`` when no admin accounts exist, signalling
    that the login page should present the first-run setup form instead.
    This endpoint is public (no authentication required).
    """
    stmt: Any = select(AdminUser)
    existing_admin = cast(AdminUser | None, db.exec(stmt).first())
    return AuthStatusResponse(needs_setup=existing_admin is None)


class LoginRequest(BaseModel):
    """Login request payload."""

    username: str
    password: str


class LoginResponse(BaseModel):
    """Login response payload."""

    success: bool
    admin_id: UUID  # Changed from int to UUID
    username: str
    email: str
    csrf_token: str


class PasswordChangeRequest(BaseModel):
    """Exact current value and one new password; never include target details."""

    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(repr=False)
    new_password: str = Field(repr=False)


class BootstrapRequest(BaseModel):
    """Bootstrap initial admin request."""

    username: AccountUsername
    password: str
    email: AccountEmail


class BootstrapResponse(BaseModel):
    """Bootstrap response."""

    success: bool
    message: str
    username: str
    email: str
    role: str


@router.post(
    "/login",
    response_model=LoginResponse,
    responses=account_responses(200, 401, 413, 422, 429, 503),
)
async def login(
    request: Request,
    response: Response,
    login_data: LoginRequest,
    csrf: CSRFProtection = Depends(get_csrf_protection),
) -> LoginResponse:
    """
    Admin login endpoint.

    Validates credentials and creates session cookie.
    """
    session_config = request.app.state.session_config
    csrf_token = csrf.generate_token()
    csrf.set_csrf_cookie(response, csrf_token)
    admin, session_id = await sign_in(
        account_engine(request),
        account_security(request),
        request.app.state.session_store,
        session_config,
        login_data.username,
        login_data.password,
    )
    response.set_cookie(
        key=session_config.cookie_name,
        value=session_id,
        httponly=session_config.cookie_httponly,
        secure=session_config.cookie_secure,
        samesite=session_config.cookie_samesite,
        max_age=session_config.max_hours * 3600,
    )

    return LoginResponse(
        success=True,
        admin_id=admin.id,
        username=admin.username,
        email=admin.email,
        csrf_token=csrf_token,
    )


@router.post(
    "/password",
    status_code=204,
    responses=account_responses(204, 401, 403, 409, 413, 422, 429, 503),
)
async def change_password(request: Request, data: PasswordChangeRequest) -> Response:
    """Rotate the active staff member's credential with matching CSRF and clear both cookies."""
    await rotate_password(
        account_engine(request),
        account_authority(request),
        account_security(request),
        data.current_password,
        data.new_password,
    )
    response = Response(status_code=204)
    clear_account_cookies(request, response)
    return response


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
) -> dict[str, str]:
    """
    Admin logout endpoint.

    Destroys session and clears cookies.
    Requires valid session. Returns 401 if no session exists.
    Note: CSRF-exempt as logout is inherently safe to allow without CSRF.
    """
    session_id = getattr(request.state, "session_id", None)

    if not session_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No active session to logout",
        )

    session_store = request.app.state.session_store
    session_config = request.app.state.session_config
    response.delete_cookie(key=session_config.cookie_name)
    await session_store.discard(session_id)

    return {"message": "Logged out successfully"}


@router.post(
    "/bootstrap",
    response_model=BootstrapResponse,
    status_code=status.HTTP_201_CREATED,
    responses=account_responses(201, 409, 413, 422, 503),
)
async def bootstrap_admin(
    request: Request,
    bootstrap_req: BootstrapRequest,
) -> BootstrapResponse:
    """
    Bootstrap initial admin account (first-run only).

    Creates the first admin user if no admins exist.
    Subsequent calls will be rejected.
    """
    admin = await bootstrap_account(
        account_engine(request),
        account_security(request),
        bootstrap_req.username,
        bootstrap_req.email,
        bootstrap_req.password,
    )

    return BootstrapResponse(
        success=True,
        message=f"Admin user '{admin.username}' created successfully",
        username=admin.username,
        email=admin.email,
        role=admin.role,
    )


@router.get("/csrf-token")
async def get_csrf_token(
    request: Request,
    response: Response,
    csrf: CSRFProtection = Depends(get_csrf_protection),
) -> dict[str, str]:
    """
    Get or generate CSRF token for forms.

    Returns existing token from cookie or generates a new one.
    """
    existing_token = csrf.get_token_from_request(request)
    if existing_token:
        return {"csrf_token": existing_token}

    new_token = csrf.generate_token()
    csrf.set_csrf_cookie(response, new_token)
    return {"csrf_token": new_token}
