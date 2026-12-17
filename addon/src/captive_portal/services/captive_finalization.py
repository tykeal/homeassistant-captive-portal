# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Commit controller-confirmed captive access and keep the cancellation fence."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import bindparam, update
from sqlmodel import Session, col

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.audit_log import AuditLog
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.models.voucher import Voucher, VoucherStatus
from captive_portal.persistence.access_grant_repository import AccessGrantRepository
from captive_portal.persistence.omada_reload_repository import confirm_guest_access
from captive_portal.services.voucher_service import (
    VoucherDeviceLimitError,
    VoucherRedemptionError,
    account_voucher_use,
)

_SCHEDULE_EXPIRY = (
    update(CaptiveRevokeJob)
    .where(col(CaptiveRevokeJob.id) == bindparam("owned_grant"))
    .values(expiry=True, due_utc=bindparam("expiry_due"))
)
type _Writer = Callable[[Callable[[], bool]], AbstractContextManager[Session]]


class LeaseLost(Exception):
    """The expected reservation no longer owns the authorization slot."""


class _CancelledBatch(Exception):
    """Roll back all staged activations and identify the cancelled requests."""

    def __init__(self, indices: set[int]) -> None:
        """Capture the owners lost at the final commit fence."""
        self.indices = indices
        super().__init__()


@dataclass(frozen=True, slots=True)
class AttemptFinalization:
    """Keep a confirmed controller result and its request's commit fence together."""

    attempt: AccessGrant
    controller_grant_id: str | None
    success_audit: AuditLog | None = None
    guest_evidence: tuple[int, str] | None = None
    can_confirm: Callable[[], bool] | None = None
    on_confirmation: Callable[[], None] | None = None
    cancelled: Callable[[], bool] | None = None

    def is_cancelled(self) -> bool:
        """Report whether activation is no longer owned by the request."""
        return self.cancelled is not None and self.cancelled()


def sqlite_utc(value: datetime) -> datetime:
    """Interpret SQLite's naive datetime values as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def eligible_voucher(voucher: Voucher | None, now: datetime) -> Voucher:
    """Recheck eligibility without updating activation, counts or lifecycle."""
    if voucher is None or voucher.status in {VoucherStatus.REVOKED, VoucherStatus.EXPIRED}:
        raise VoucherRedemptionError("This code is no longer valid.")
    if voucher.is_activated_for_expiry and voucher.expires_utc < now:
        raise VoucherRedemptionError("This code has expired.")
    return voucher


def _live_reservation(grant: AccessGrant | None, now: datetime) -> AccessGrant:
    """Return only the caller's unexpired, unfinalized captive reservation."""
    if (
        grant is None
        or grant.status != GrantStatus.PENDING
        or grant.reservation_deadline_utc is None
        or sqlite_utc(grant.reservation_deadline_utc) <= now
    ):
        raise LeaseLost
    return grant


def finalization_grant(
    session: Session, request: AttemptFinalization, now: datetime
) -> AccessGrant:
    """Revalidate the owned lease and voucher capacity under the writer lock."""
    attempt = request.attempt
    if attempt.voucher_code is None:
        return _live_reservation(session.get(AccessGrant, attempt.id), now)
    state = AccessGrantRepository(session).voucher_finalization_state(
        attempt.voucher_code, attempt.id
    )
    if state is None:
        raise LeaseLost
    candidate, voucher, occupied = state
    grant = _live_reservation(candidate, now)
    if grant.voucher_code != attempt.voucher_code:
        raise LeaseLost
    voucher = eligible_voucher(voucher, now)
    if occupied >= voucher.max_devices:
        raise VoucherDeviceLimitError("This code has reached its maximum number of devices.")
    account_voucher_use(voucher, now)
    return grant


def activate_attempt(
    session: Session,
    request: AttemptFinalization,
    grant: AccessGrant,
    now: datetime,
    *,
    publish: bool = True,
) -> bool:
    """Stage grant activation, its audit and expiry, and eligible guest confirmation."""
    attempt = request.attempt
    grant.status = GrantStatus.ACTIVE
    grant.reservation_deadline_utc = None
    grant.controller_grant_id = request.controller_grant_id
    grant.omada_gateway_mac = attempt.omada_gateway_mac
    grant.omada_ap_mac = attempt.omada_ap_mac
    grant.omada_vid = attempt.omada_vid
    grant.omada_ssid_name = attempt.omada_ssid_name
    grant.omada_radio_id = attempt.omada_radio_id
    grant.updated_utc = now
    published = False
    if publish and request.guest_evidence and request.can_confirm and request.can_confirm():
        revision, generation = request.guest_evidence
        published = confirm_guest_access(session, revision=revision, generation=generation, now=now)
    if request.success_audit is not None:
        session.add(request.success_audit)
    # Keep the expiry update on the same connection without ORM synchronization.
    session.connection().execute(
        _SCHEDULE_EXPIRY, {"owned_grant": grant.id, "expiry_due": sqlite_utc(grant.end_utc)}
    )
    return published


def finalize_confirmed_vouchers(
    requests: list[AttemptFinalization], writer: _Writer, clock: Callable[[], datetime]
) -> list[AccessGrant | Exception]:
    """Commit confirmed vouchers together, rolling back if any live member cancels late."""
    pending = dict(enumerate(requests))
    results: dict[int, AccessGrant | Exception] = {}
    while pending:
        for index in [index for index, request in pending.items() if request.is_cancelled()]:
            results[index] = LeaseLost()
            del pending[index]
        if not pending:
            break
        try:
            results.update(_finalize_batch(pending, writer, clock))
        except _CancelledBatch as exc:
            # Re-evaluate the live members of the rolled-back transaction.
            # Never repeat controller I/O or retry a database failure.
            for index in exc.indices:
                results[index] = LeaseLost()
                del pending[index]
            continue
        break
    return [results[index] for index in range(len(requests))]


def _finalize_batch(
    requests: dict[int, AttemptFinalization], writer: _Writer, clock: Callable[[], datetime]
) -> dict[int, AccessGrant | Exception]:
    """Return individual policy denials and publish confirmation only after commit."""
    results: dict[int, AccessGrant | Exception] = {}
    applied: dict[int, AttemptFinalization] = {}
    published: dict[tuple[int, str], Callable[[], None] | None] = {}
    staged_codes: set[str | None] = set()

    def cancellation_fence() -> bool:
        """Abort the whole SQLite transaction if any staged owner cancels."""
        if cancelled := {index for index, request in applied.items() if request.is_cancelled()}:
            session.rollback()
            raise _CancelledBatch(cancelled)
        return False

    with writer(cancellation_fence) as session, session.no_autoflush:
        for index, request in requests.items():
            code = request.attempt.voucher_code
            if code in staged_codes:
                session.flush()
                staged_codes.clear()
            now = clock()
            try:
                grant = finalization_grant(session, request, now)
            except (LeaseLost, VoucherRedemptionError) as exc:
                results[index] = exc
                continue
            evidence = request.guest_evidence
            if activate_attempt(session, request, grant, now, publish=evidence not in published):
                assert evidence is not None
                published[evidence] = request.on_confirmation
                # A subsequent evidence lookup can reload this same status row.
                session.flush()
                staged_codes.clear()
            else:
                staged_codes.add(code)
            applied[index] = request
            results[index] = grant
    for callback in published.values():
        if callback is not None:
            callback()
    return results
