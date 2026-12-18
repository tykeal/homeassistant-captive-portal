# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Staff password change page backed exclusively by the guarded JSON API."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from captive_portal._version import __version__
from captive_portal.api.routes.admin_redirects import safe_admin_redirect
from captive_portal.security.csrf import CSRFProtection, get_csrf_protection

router = APIRouter(prefix="/admin", tags=["admin-password"])
_TEMPLATES = Path(__file__).resolve().parent.parent.parent / "web" / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES))
templates.env.globals["app_version"] = __version__


@router.get("/password/", response_class=HTMLResponse)
async def password_page(
    request: Request,
    csrf: Annotated[CSRFProtection, Depends(get_csrf_protection)],
) -> Response:
    """Render the CSP-compatible form only for currently active staff."""
    if getattr(request.state, "staff_principal", None) is None:
        return safe_admin_redirect(request.scope.get("root_path", ""), "/admin/login")
    existing = csrf.get_token_from_request(request)
    token = existing if existing is not None else csrf.generate_token()
    response = templates.TemplateResponse(
        request=request,
        name="admin/password.html",
        context={"csrf_token": token},
        headers={"Cache-Control": "no-store"},
    )
    if existing is None:
        csrf.set_csrf_cookie(response, token)
    return response
