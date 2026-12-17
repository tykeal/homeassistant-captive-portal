# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Guest authorization orchestration helpers shared by GET and POST routes."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import NoReturn, cast

from fastapi import HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from captive_portal.controllers.tp_omada.adapter_protocol import OmadaControllerAdapter
from captive_portal.models.access_grant import AccessGrant
from captive_portal.models.portal_config import PortalConfig
from captive_portal.security.hmac_csrf import HMACCSRFProtection
from captive_portal.security.rate_limiter import RateLimiter
from captive_portal.services.audit_service import AuditService
from captive_portal.services.guest_omada_monitor import GuestOmadaMonitor
from captive_portal.services.redirect_validator import RedirectValidator
from captive_portal.services.unified_code_service import CodeType, UnifiedCodeService

from .bookings import authorize_booking
from .captive_request import CaptiveRequest, CaptiveRequestError
from .context import (
    AuthorizationDecisionResult,
    GuestAuthorizationContext,
    GuestAuthorizationDependencies,
    GuestDecisionContext,
    GuestOmadaParams,
    audit_controller_failure,
    audit_success,
    enforce_rate_limit,
    extract_authorization_mac,
    resolve_client_ip,
    validate_guest_code,
)
from .redirects import build_retry_query, safe_redirect_destination, success_redirect
from .vouchers import authorize_voucher

_logger = logging.getLogger("captive_portal.guest")


@dataclass(frozen=True, slots=True)
class GuestGetSubmissionProviders:
    """Dependency provider callables needed for GET authorization submissions."""

    audit_service_factory: Callable[[Session], AuditService]
    portal_config_factory: Callable[[Session], PortalConfig]
    rate_limiter_factory: Callable[[], RateLimiter]
    code_service_factory: Callable[[], UnifiedCodeService]
    redirect_validator_factory: Callable[[], RedirectValidator]


async def _handle_get_submission(
    *,
    request: Request,
    code: str,
    omada_params: GuestOmadaParams,
    session: Session,
    csrf: HMACCSRFProtection,
    providers: GuestGetSubmissionProviders,
) -> RedirectResponse:
    """Resolve remaining dependencies and process a GET submission."""
    return await _process_authorization(
        request=request,
        code=code,
        omada_params=omada_params,
        dependencies=GuestAuthorizationDependencies(
            rate_limiter=providers.rate_limiter_factory(),
            unified_code_service=providers.code_service_factory(),
            redirect_validator=providers.redirect_validator_factory(),
            session=session,
            audit_service=providers.audit_service_factory(session),
            portal_config=providers.portal_config_factory(session),
        ),
        csrf=csrf,
    )


async def _process_authorization(
    *,
    request: Request,
    code: str,
    omada_params: GuestOmadaParams,
    dependencies: GuestAuthorizationDependencies,
    csrf: HMACCSRFProtection,
) -> RedirectResponse:
    """Execute the shared guest authorization orchestration."""
    flow_context = await _prepare_authorization_flow(
        request=request,
        code=code,
        omada_params=omada_params,
        dependencies=dependencies,
        csrf=csrf,
    )
    monitor: GuestOmadaMonitor | None = getattr(request.app.state, "captive_omada", None)
    attempt = CaptiveRequest(monitor)
    try:
        decision = await _dispatch_authorization_decision(
            request=request,
            omada_params=omada_params,
            dependencies=dependencies,
            flow_context=flow_context,
            attempt=attempt,
        )
        flow_context.vlan_meta = decision.vlan_meta
        flow_context.grant = decision.grant
        dependencies.session.rollback()
        grant = await _finalize_controller_authorization(attempt, decision, omada_params)
    except CaptiveRequestError as exc:
        await _raise_controller_failure(request, dependencies, flow_context, exc)
    return await _complete_success(
        request=request,
        omada_params=omada_params,
        dependencies=dependencies,
        flow_context=flow_context,
        decision=decision,
        grant=grant,
    )


async def _prepare_authorization_flow(
    *,
    request: Request,
    code: str,
    omada_params: GuestOmadaParams,
    dependencies: GuestAuthorizationDependencies,
    csrf: HMACCSRFProtection,
) -> GuestAuthorizationContext:
    """Validate CSRF, rate limit, MAC address, and submitted code."""
    request.state.retry_query = build_retry_query(omada_params)
    _debug(request, "csrf_start")
    await csrf.validate_token(request)
    _debug(request, "csrf_ok")

    client_ip = resolve_client_ip(request, dependencies.portal_config)
    flow_context = GuestAuthorizationContext(
        client_ip=client_ip,
        retry_query=request.state.retry_query,
    )
    request.state.guest_authorization_context = flow_context
    await enforce_rate_limit(
        rate_limiter=dependencies.rate_limiter,
        audit_service=dependencies.audit_service,
        request=request,
        client_ip=client_ip,
    )
    flow_context.mac_address = await extract_authorization_mac(
        request=request,
        form_mac=omada_params.client_mac,
        audit_service=dependencies.audit_service,
        client_ip=client_ip,
    )
    flow_context.validation_result = await validate_guest_code(
        code=code,
        service=dependencies.unified_code_service,
        audit_service=dependencies.audit_service,
        request=request,
        client_ip=client_ip,
        mac_address=flow_context.mac_address,
    )
    _log_code_validated(
        request,
        flow_context.validation_result.code_type.value,
        flow_context.validation_result.normalized_code,
    )
    return flow_context


def _debug(request: Request, step: str) -> None:
    """Emit a guest authorization debug step when debugging is enabled."""
    if getattr(request.app.state, "debug_guest_portal", False):
        _logger.debug("%s /authorize step=%s", request.method, step)


def _log_code_validated(request: Request, code_type: str, normalized_code: str) -> None:
    """Emit the current debug log for code validation success."""
    if getattr(request.app.state, "debug_guest_portal", False):
        _logger.debug(
            "%s /authorize step=code_validated  type=%s  code=%r",
            request.method,
            code_type,
            normalized_code,
        )


async def _dispatch_authorization_decision(
    *,
    request: Request,
    omada_params: GuestOmadaParams,
    dependencies: GuestAuthorizationDependencies,
    flow_context: GuestAuthorizationContext,
    attempt: CaptiveRequest | None = None,
) -> AuthorizationDecisionResult:
    """Dispatch to the voucher or booking decision helper."""
    validation_result = flow_context.validation_result
    if validation_result is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid code type")
    decision_context = GuestDecisionContext(
        request=request,
        audit_service=dependencies.audit_service,
        client_ip=flow_context.client_ip,
        mac_address=cast(str, flow_context.mac_address),
        vid=omada_params.vid,
        captive_attempt=attempt,
    )
    if validation_result.code_type == CodeType.VOUCHER:
        return await authorize_voucher(
            validation_result=validation_result,
            session=dependencies.session,
            decision_context=decision_context,
        )
    if validation_result.code_type == CodeType.BOOKING:
        return await authorize_booking(
            validation_result=validation_result,
            session=dependencies.session,
            decision_context=decision_context,
        )
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid code type")


async def _finalize_controller_authorization(
    attempt: CaptiveRequest,
    decision: AuthorizationDecisionResult,
    omada_params: GuestOmadaParams,
) -> AccessGrant:
    """Finalize a positively confirmed lease before any success response or audit."""
    grant = await attempt.complete(decision.grant, omada_params)
    decision.grant = grant
    return grant


def _log_controller_start(
    request: Request,
    adapter: OmadaControllerAdapter | None,
) -> None:
    """Emit the current debug log before controller authorization."""
    if getattr(request.app.state, "debug_guest_portal", False):
        _logger.debug(
            "%s /authorize step=controller_auth_start  adapter=%s",
            request.method,
            type(adapter).__name__ if adapter else "None",
        )


async def _raise_controller_failure(
    request: Request,
    dependencies: GuestAuthorizationDependencies,
    flow_context: GuestAuthorizationContext,
    failure: CaptiveRequestError,
) -> NoReturn:
    """Audit a stable reason and surface a themed controller or reservation error."""
    try:
        dependencies.session.rollback()
        await audit_controller_failure(
            audit_service=dependencies.audit_service,
            request=request,
            client_ip=flow_context.client_ip,
            mac_address=cast(str, flow_context.mac_address),
            grant=flow_context.grant,
            reason=failure.reason,
        )
    except SQLAlchemyError:
        _logger.warning("Could not audit captive failure: %s", failure.reason)
    raise HTTPException(status_code=failure.status_code, detail=str(failure)) from failure


async def _complete_success(
    *,
    request: Request,
    omada_params: GuestOmadaParams,
    dependencies: GuestAuthorizationDependencies,
    flow_context: GuestAuthorizationContext,
    decision: AuthorizationDecisionResult,
    grant: AccessGrant,
) -> RedirectResponse:
    """Audit successful authorization and build the success redirect."""
    dependencies.rate_limiter.clear(flow_context.client_ip)
    try:
        await audit_success(
            audit_service=dependencies.audit_service,
            request=request,
            client_ip=flow_context.client_ip,
            mac_address=cast(str, flow_context.mac_address),
            decision=decision,
        )
    except SQLAlchemyError:
        _logger.warning("Could not audit committed captive authorization")
    redirect_dest = safe_redirect_destination(
        request,
        omada_params.continue_url,
        dependencies.redirect_validator,
    )
    return success_redirect(redirect_dest, grant.id)
