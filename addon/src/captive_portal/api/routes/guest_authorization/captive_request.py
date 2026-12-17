# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Per-request checked evidence and captive grant transaction coordination."""

import asyncio
import logging
from datetime import UTC, datetime
from threading import Event

from sqlalchemy.exc import SQLAlchemyError

from captive_portal.controllers.tp_omada.authorization_reply import (
    OmadaAuthorizationTransportError,
    OmadaAuthorizationUnconfirmed,
)
from captive_portal.controllers.tp_omada.base_client import (
    OmadaAuthenticationError,
    OmadaClientError,
    OmadaRetryExhaustedError,
)
from captive_portal.controllers.tp_omada.dependencies import build_omada_adapter
from captive_portal.models.access_grant import AccessGrant
from captive_portal.models.audit_log import AuditLog
from captive_portal.services.captive_attempt_service import (
    CONTROLLER_TIMEOUT_SECONDS,
    ActiveBooking,
    CaptiveAttemptService,
    LeaseBusy,
    LeaseLost,
    StaleAdmission,
)
from captive_portal.services.guest_omada_monitor import CheckedRuntime, GuestOmadaMonitor
from captive_portal.services.voucher_service import VoucherRedemptionError

from .context import GuestOmadaParams
from .controller import apply_legacy_site_override, apply_omada_metadata, confirmed_controller_id

logger = logging.getLogger("captive_portal.guest")
_RETRY = "Wi-Fi access could not be granted. Please try again or contact your host."


class CaptiveRequestError(Exception):
    """Fixed public message and machine-readable audit reason."""

    def __init__(self, reason: str, message: str = _RETRY, status_code: int = 502) -> None:
        """Store only sanitized diagnostics."""
        self.reason = reason
        self.status_code = status_code
        super().__init__(message)


def _not_ready(state: str) -> CaptiveRequestError:
    """Distinguish operator intent and setup delay from an unavailable runtime."""
    if state == "pending":
        return CaptiveRequestError(
            "omada_pending", "Wi-Fi setup is in progress. Try again shortly.", 503
        )
    if state in {"disabled", "not_configured"}:
        return CaptiveRequestError(
            f"omada_{state}", "Wi-Fi cannot be granted. Please contact your host.", 503
        )
    return CaptiveRequestError("omada_unavailable", _RETRY, 503)


class CaptiveRequest:
    """Pin one local runtime and own the new reservation until commit or release."""

    def __init__(self, monitor: GuestOmadaMonitor | None) -> None:
        """Capture the owning listener, never an administrative or expiry adapter."""
        self.monitor = monitor
        self.snapshot: CheckedRuntime | None = None

    def has_local_runtime(self) -> bool:
        """Allow stable eligibility errors before showing unavailable settings."""
        return self.monitor is not None and self.monitor.local_runtime() is not None

    async def _admit(self) -> tuple[GuestOmadaMonitor, CheckedRuntime]:
        """Resolve fresh committed evidence and remember exactly that generation."""
        monitor = self.monitor
        if monitor is None:
            raise _not_ready("unavailable")
        runtime = monitor.local_runtime()
        if runtime is None:
            runtime, state = await monitor.admission()
            if runtime is None:
                raise _not_ready(state)
        self.snapshot = runtime
        return monitor, runtime

    async def reserve_booking(self, grant: AccessGrant) -> AccessGrant:
        """Reserve an eligible booking using the admitted revision."""
        monitor, runtime = await self._admit()
        try:
            return await monitor.write_attempt(
                None,
                CaptiveAttemptService(monitor.engine).reserve_booking,
                grant,
                revision=runtime.revision,
                generation=runtime.generation if monitor.publish else None,
            )
        except ActiveBooking as exc:
            raise CaptiveRequestError(
                "duplicate_grant", "You already have an active access grant for this booking.", 409
            ) from exc
        except StaleAdmission as exc:
            _, state = await monitor.admission()
            raise _not_ready(state) from exc
        except (LeaseBusy, SQLAlchemyError, TimeoutError) as exc:
            raise _reservation_error(exc) from exc

    async def reserve_voucher(self, code: str, mac: str) -> AccessGrant:
        """Reserve an eligible voucher slot without redeeming it."""
        monitor, runtime = await self._admit()
        try:
            return await monitor.write_attempt(
                None,
                CaptiveAttemptService(monitor.engine).reserve_voucher,
                code,
                mac,
                revision=runtime.revision,
                generation=runtime.generation if monitor.publish else None,
            )
        except StaleAdmission as exc:
            _, state = await monitor.admission()
            raise _not_ready(state) from exc
        except (LeaseBusy, SQLAlchemyError, TimeoutError) as exc:
            raise _reservation_error(exc) from exc

    async def complete(
        self, grant: AccessGrant, params: GuestOmadaParams, *, success_audit: AuditLog
    ) -> AccessGrant:
        """Dispatch once outside SQLite and commit only a positively confirmed result."""
        monitor, runtime = self.monitor, self.snapshot
        assert monitor is not None and runtime is not None
        service = CaptiveAttemptService(monitor.engine)
        committed = False
        try:
            if not monitor.is_current(runtime):
                raise _not_ready("unavailable")
            apply_omada_metadata(grant, params)
            controller_id = await self._dispatch(grant, params, monitor, runtime)
            cancelled = Event()
            result = await monitor.write_attempt(
                cancelled.set,
                service.finalize,
                grant,
                controller_grant_id=controller_id,
                success_audit=success_audit,
                guest_evidence=(runtime.revision, runtime.generation) if monitor.publish else None,
                can_confirm=lambda: monitor.is_current(runtime),
                cancelled=cancelled.is_set,
            )
            committed = True
            return result
        except (LeaseLost, VoucherRedemptionError, SQLAlchemyError, TimeoutError) as exc:
            raise CaptiveRequestError("captive_finalize_failed") from exc
        finally:
            if not committed:
                try:
                    await monitor.write_attempt(None, service.release, grant.id)
                except (SQLAlchemyError, TimeoutError) as exc:
                    logger.warning(
                        "Could not release captive reservation; it will expire (%s)",
                        type(exc).__name__,
                    )

    async def _dispatch(
        self,
        grant: AccessGrant,
        params: GuestOmadaParams,
        monitor: GuestOmadaMonitor,
        runtime: CheckedRuntime,
    ) -> str | None:
        """Classify a single write without using raw response details in the portal."""
        adapter = build_omada_adapter(runtime.runtime)
        apply_legacy_site_override(adapter, params.site)
        expires = grant.reservation_deadline_utc
        assert expires is not None
        remaining = (expires.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            raise CaptiveRequestError("captive_lease_expired", _RETRY, 503)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(remaining, CONTROLLER_TIMEOUT_SECONDS)
        try:
            async with asyncio.timeout_at(deadline) as budget:
                controller_id = await confirmed_controller_id(adapter, grant)
            if budget.expired() or loop.time() >= deadline:
                raise TimeoutError
            return controller_id
        except (
            OmadaAuthenticationError,
            OmadaAuthorizationTransportError,
            OmadaRetryExhaustedError,
            TimeoutError,
        ) as exc:
            await monitor.invalidate(runtime)
            raise CaptiveRequestError("omada_systemic_failure") from exc
        except OmadaAuthorizationUnconfirmed as exc:
            raise CaptiveRequestError("omada_unconfirmed") from exc
        except OmadaClientError as exc:
            raise CaptiveRequestError("omada_refused") from exc


def _reservation_error(error: Exception) -> CaptiveRequestError:
    """Keep transient conflicts retryable and avoid disclosing SQL errors."""
    if isinstance(error, LeaseBusy):
        return CaptiveRequestError(
            "captive_retry_busy", "A Wi-Fi authorization is in progress. Try again shortly.", 503
        )
    return CaptiveRequestError("captive_reserve_failed", _RETRY, 503)
