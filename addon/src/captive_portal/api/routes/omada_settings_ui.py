# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Admin UI routes for Omada controller settings management.

Provides GET/POST endpoints for the Omada controller configuration
form at ``/admin/omada-settings/``.  Follows the same PRG pattern
as the existing portal-settings page.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Annotated, Any, cast
from urllib.parse import quote_plus
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from captive_portal._version import __version__
from captive_portal.api.routes.admin_redirects import safe_admin_redirect
from captive_portal.api.routes.omada_settings_helpers import (
    AdminOmadaProbe,
    OmadaFormData,
    rebuild_runtime_after_save,
)
from captive_portal.api.routes.omada_settings_helpers import (
    client_secret_changed_for_audit as _client_secret_changed_for_audit,
)
from captive_portal.api.routes.omada_settings_helpers import (
    omada_runtime_error_message as _omada_runtime_error_message,
)
from captive_portal.api.routes.omada_settings_helpers import (
    set_runtime_omada_config as _set_runtime_omada_config,
)
from captive_portal.api.routes.omada_settings_helpers import (
    test_omada_connection as _test_omada_connection,
)
from captive_portal.api.routes.omada_settings_helpers import (
    validate_omada_form as _validate_omada_form,
)
from captive_portal.models.admin_user import AdminUser
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.persistence.database import get_session
from captive_portal.persistence.omada_reload_repository import (
    guest_display_state,
    read_settings,
    save_settings,
)
from captive_portal.security.credential_encryption import (
    encrypt_credential,
)
from captive_portal.security.csrf import CSRFProtection, get_csrf_protection
from captive_portal.security.session_middleware import require_admin
from captive_portal.services.audit_service import AuditService
from captive_portal.services.guest_omada_monitor import GuestOmadaMonitor

__all__ = [
    "_client_secret_changed_for_audit",
    "_omada_runtime_error_message",
    "_set_runtime_omada_config",
    "_test_omada_connection",
    "_validate_omada_form",
    "get_omada_settings",
    "router",
    "update_omada_settings",
]

logger = logging.getLogger("captive_portal.routes.omada_settings")

router = APIRouter(prefix="/admin/omada-settings", tags=["admin-ui-omada-settings"])
_TEMPLATES_DIR = Path(__file__).resolve().parent.parent.parent / "web" / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
templates.env.globals["app_version"] = __version__


def _get_current_admin(request: Request, db: Session = Depends(get_session)) -> AdminUser:
    """Get currently authenticated admin from session.

    Args:
        request: FastAPI request.
        db: Database session.

    Returns:
        Authenticated admin user.

    Raises:
        HTTPException: If not authenticated or session is invalid.
    """
    if not hasattr(request.state, "admin_id") or not request.state.admin_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )

    stmt: Any = select(AdminUser).where(AdminUser.id == request.state.admin_id)
    admin = cast(AdminUser | None, db.exec(stmt).first())

    if not admin:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin session invalid",
        )

    return admin


class _InvalidSettingsForm(ValueError):
    """An invalid form submission that must not advance the revision."""


def _effective_intent(config: OmadaConfig, form: OmadaFormData) -> str:
    """Preserve saved intent when omitted; infer initial setup from connection input."""
    if form.intent in {"enabled", "disabled"}:
        return form.intent
    if form.intent != "unset":
        raise _InvalidSettingsForm("Choose Enable or Disable for Omada.")
    if config.intent != "unset":
        return config.intent
    if any((form.controller_url, form.username, form.client_id, form.controller_id)):
        return "enabled"
    if form.openapi_mode != "auto" or form.site_name != "Default":
        return "enabled"
    return "unset"


def _apply_settings_form(config: OmadaConfig, form: OmadaFormData) -> bool:
    """Validate against the locked settings row and apply submitted changes."""
    form = replace(
        form,
        intent=_effective_intent(config, form),
        client_secret_exists=bool(config.encrypted_client_secret.strip()),
    )
    error = _validate_omada_form(form)
    if error:
        raise _InvalidSettingsForm(error)

    config.intent = form.intent
    config.controller_url = form.controller_url
    config.username = form.username
    config.site_name = form.site_name
    config.controller_id = form.controller_id
    config.verify_ssl = form.verify_ssl
    config.client_id = form.client_id
    config.openapi_mode = form.openapi_mode
    if form.password_changed == "true" and form.password:
        config.encrypted_password = encrypt_credential(form.password)
    if form.client_secret:
        config.encrypted_client_secret = encrypt_credential(form.client_secret)
    return True


def _save_form(session: Session, form: OmadaFormData) -> OmadaConfig:
    """End the authentication read and save settings in a short fresh transaction."""
    session.rollback()
    config = save_settings(session, lambda config: _apply_settings_form(config, form))
    assert config is not None
    return config


def _settings_error_redirect(root: str, message: str) -> RedirectResponse:
    """Build a settings redirect with a URL-encoded error message.

    Args:
        root: ASGI root path prefix.
        message: User-facing error message to include in the query string.

    Returns:
        Redirect response to the settings page.
    """
    return safe_admin_redirect(root, f"/admin/omada-settings/?error={quote_plus(message)}")


def _publish_admin_probe(
    session: Session,
    app_state: Any,
    revision: int,
    probe: AdminOmadaProbe,
    can_publish: Callable[[], bool],
) -> bool:
    """Install a tested candidate only while the saved revision is still current."""
    try:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        statement = select(OmadaConfig.settings_revision).where(OmadaConfig.id == 1)
        if session.exec(statement).first() != revision or not can_publish():
            return False
        _set_runtime_omada_config(app_state, probe.runtime)
        app_state.omada_admin_probe = (revision, probe.status, probe.error)
        return True
    except SQLAlchemyError:
        logger.warning("Could not verify the saved settings for the admin connection test")
        return False
    finally:
        session.rollback()


async def _rebuild_runtime_after_save(
    config: OmadaConfig, app_state: Any, session: Session
) -> None:
    """Probe outside SQLite, then fence publication against settings commits."""
    probe = await rebuild_runtime_after_save(config, _test_omada_connection)
    cancelled = Event()
    monitor: GuestOmadaMonitor | None = getattr(app_state, "captive_omada", None)
    engine = cast(Engine, session.get_bind())

    def can_publish() -> bool:
        """Reject probe results abandoned while waiting for the writer lock."""
        return not cancelled.is_set() and (monitor is None or not monitor.stopping)

    def publish() -> None:
        """Own the whole transaction independently of the request session."""
        with Session(engine) as worker:
            _publish_admin_probe(worker, app_state, config.settings_revision, probe, can_publish)

    if monitor is None:
        publish()
    else:
        try:
            await monitor.write_attempt(cancelled.set, publish)
        except TimeoutError as exc:
            logger.warning("Admin probe publication did not complete (%s)", type(exc).__name__)


async def _save_settings_form(session: Session, app_state: Any, form: OmadaFormData) -> OmadaConfig:
    """Keep accepted saves independent of request cancellation and engine teardown."""
    engine = cast(Engine, session.get_bind())
    session.rollback()

    def save() -> OmadaConfig:
        """The worker, not the request, owns this database session."""
        with Session(engine) as worker:
            return _save_form(worker, form)

    monitor: GuestOmadaMonitor | None = getattr(app_state, "captive_omada", None)
    return save() if monitor is None else await monitor.write_attempt(None, save)


async def _settings_page_state(session: Session, app_state: Any) -> dict[str, Any]:
    """Read settings and guest evidence together and label matching admin evidence."""
    try:
        engine = cast(Engine, session.get_bind())
        monitor: GuestOmadaMonitor | None = getattr(app_state, "captive_omada", None)
        if monitor is None:
            config, report = read_settings(engine)
        else:
            config, report = await monitor.read_current_settings()
        guest_status = guest_display_state(config, report, datetime.now(UTC))
    except (SQLAlchemyError, TimeoutError, ValueError):
        logger.warning("Could not read Omada settings and guest status")
        return {"config": OmadaConfig(), "guest_status": "unavailable", "admin_status": "Not run"}

    revision, result, probe_error = getattr(app_state, "omada_admin_probe", (None, "Not run", None))
    matching = config.settings_revision == revision
    return {
        "config": config,
        "has_password": bool(config.encrypted_password),
        "settings_available": True,
        "guest_status": guest_status,
        "admin_status": result if matching else "Not run",
        "admin_probe_error": probe_error if matching else None,
    }


@router.get("/", response_class=HTMLResponse)
async def get_omada_settings(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    admin_id: Annotated[UUID, Depends(require_admin)],
    csrf: Annotated[CSRFProtection, Depends(get_csrf_protection)],
) -> HTMLResponse:
    """Display Omada controller settings form (admin only).

    Args:
        request: FastAPI request.
        session: Database session.
        admin_id: Authenticated admin user ID.
        csrf: CSRF protection.

    Returns:
        HTML response with Omada settings template.
    """
    csrf_token = csrf.generate_token()
    page_state = await _settings_page_state(session, request.app.state)
    response = templates.TemplateResponse(
        request=request,
        name="admin/omada_settings.html",
        context={
            **page_state,
            "csrf_token": csrf_token,
            "success_message": request.query_params.get("success"),
            "error_message": request.query_params.get("error")
            or page_state.get("admin_probe_error"),
        },
    )
    csrf.set_csrf_cookie(response, csrf_token)
    return response


@router.post("/", response_class=HTMLResponse)
async def update_omada_settings(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    current_user: Annotated[AdminUser, Depends(_get_current_admin)],
    csrf: Annotated[CSRFProtection, Depends(get_csrf_protection)],
    csrf_token: Annotated[str, Form()],
    controller_url: Annotated[str, Form()] = "",
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    password_changed: Annotated[str, Form()] = "false",
    client_id: Annotated[str, Form()] = "",
    client_secret: Annotated[str, Form()] = "",
    client_secret_changed: Annotated[str, Form()] = "false",
    openapi_mode: Annotated[str, Form()] = "auto",
    site_name: Annotated[str, Form()] = "Default",
    controller_id: Annotated[str, Form()] = "",
    verify_ssl: Annotated[str | None, Form()] = None,
    intent: Annotated[str, Form()] = "unset",
) -> RedirectResponse:
    """Save Omada controller settings and trigger reconnection.

    Args:
        request: FastAPI request.
        session: Database session.
        current_user: Authenticated admin user.
        csrf: CSRF protection.
        csrf_token: CSRF token from form.
        controller_url: Omada controller URL.
        username: Omada hotspot operator username.
        password: Omada password (only when changed).
        password_changed: Whether the password field was modified.
        client_id: OpenAPI client ID.
        client_secret: OpenAPI client secret (only when changed).
        client_secret_changed: Whether the OpenAPI secret field was modified.
        openapi_mode: Backend selection mode.
        site_name: Omada site name.
        controller_id: Omada controller ID (hex).
        verify_ssl: SSL verification checkbox.
        intent: Explicit enable/disable instruction, or omitted to preserve it.

    Returns:
        Redirect to settings page with success/error message.
    """
    root = request.scope.get("root_path", "")

    # Only admins can update configuration
    if current_user.role != "admin":
        return _settings_error_redirect(
            root,
            "Only administrators can modify Omada configuration",
        )

    try:
        await csrf.validate_token(request)
    except HTTPException:
        return _settings_error_redirect(root, "Invalid CSRF token")

    admin_id = current_user.id
    form = OmadaFormData(
        controller_url=controller_url.strip(),
        username=username.strip(),
        client_id=client_id.strip(),
        controller_id=controller_id.strip(),
        password=password,
        password_changed=password_changed,
        openapi_mode=openapi_mode.strip().lower() or "auto",
        client_secret=client_secret,
        client_secret_changed=client_secret_changed,
        intent=intent.strip().lower(),
        site_name=site_name.strip() or "Default",
        verify_ssl=verify_ssl == "true",
    )
    try:
        config = await _save_settings_form(session, request.app.state, form)
    except _InvalidSettingsForm as exc:
        return _settings_error_redirect(root, str(exc))
    except TimeoutError:
        return _settings_error_redirect(root, "Omada settings could not be saved. Try again.")

    await _rebuild_runtime_after_save(config, request.app.state, session)

    audit_service = AuditService(session)
    await audit_service.log_admin_action(
        admin_id=admin_id,
        action="omada_config.update",
        target_type="omada_config",
        target_id="1",
        metadata={
            "controller_url": config.controller_url,
            "username": config.username,
            "password_changed": password_changed == "true",
            "client_id_set": bool(config.client_id),
            # aislop-ignore-next-line ai-slop/hardcoded-id -- audit metadata key
            "client_secret_changed": _client_secret_changed_for_audit(
                client_secret,
                client_secret_changed,
            ),
            "openapi_mode": config.openapi_mode,
            "site_name": config.site_name,
            "controller_id": config.controller_id or "auto-discover",
            "verify_ssl": config.verify_ssl,
            "intent": config.intent,
        },
    )

    location = "/admin/omada-settings/?success=Omada+controller+settings+saved+successfully"
    return safe_admin_redirect(root, location)
