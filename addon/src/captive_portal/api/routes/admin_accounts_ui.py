# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Server-gated shell for the Accounts JSON API."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from captive_portal._version import __version__
from captive_portal.api.routes.admin_redirects import safe_admin_redirect
from captive_portal.models.admin_user import AdminRole
from captive_portal.security.csrf import CSRFProtection, get_csrf_protection
from captive_portal.security.session_middleware import StaffPrincipal

router = APIRouter(prefix="/admin", tags=["admin-accounts"])
_TEMPLATES = Path(__file__).resolve().parent.parent.parent / "web" / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES))
templates.env.globals["app_version"] = __version__


@router.get("/accounts/", response_class=HTMLResponse)
async def accounts_page(
    request: Request,
    csrf: Annotated[CSRFProtection, Depends(get_csrf_protection)],
) -> Response:
    """Render the account shell only for current administrators."""
    principal: StaffPrincipal | None = getattr(request.state, "staff_principal", None)
    if principal is None:
        return safe_admin_redirect(request.scope.get("root_path", ""), "/admin/login")
    allowed = principal.role == AdminRole.ADMIN
    existing = csrf.get_token_from_request(request) if allowed else None
    token = (existing or csrf.generate_token()) if allowed else None
    response = templates.TemplateResponse(
        request=request,
        name="admin/accounts.html",
        context={
            "allowed": allowed,
            "account_actor": principal.account_id if allowed else None,
            "account_roles": list(AdminRole) if allowed else (),
            "csrf_token": token,
        },
        status_code=200 if allowed else 403,
        headers={"Cache-Control": "no-store"},
    )
    if token is not None and existing is None:
        csrf.set_csrf_cookie(response, token)
    return response
