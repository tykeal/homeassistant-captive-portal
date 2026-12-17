# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Short file-backed transactions for captive reservation and activation."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import bindparam, delete, update
from sqlalchemy.engine import Engine
from sqlmodel import Session, col, select

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.audit_log import AuditLog
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.omada_guest_status import OmadaGuestStatus
from captive_portal.models.voucher import Voucher, VoucherStatus
from captive_portal.persistence.access_grant_repository import AccessGrantRepository
from captive_portal.persistence.captive_revoke_repository import revocation_fence
from captive_portal.persistence.omada_reload_repository import (
    confirm_guest_access,
    guest_display_state,
)
from captive_portal.services.captive_revoke_target import CaptiveRevokeTarget
from captive_portal.services.voucher_service import (
    VoucherDeviceLimitError,
    VoucherRedemptionError,
    account_voucher_use,
    make_voucher_grant,
)

RESERVATION_LIFETIME = timedelta(seconds=20)
CONTROLLER_TIMEOUT_SECONDS = 12

_ADMISSION_STATE = (
    select(OmadaConfig, OmadaGuestStatus, revocation_fence(bindparam("device_mac")))
    .outerjoin(OmadaGuestStatus, col(OmadaConfig.id) == col(OmadaGuestStatus.id))
    .where(
        col(OmadaConfig.id) == 1,
        col(OmadaConfig.settings_revision) == bindparam("revision"),
        col(OmadaConfig.intent) == "enabled",
    )
)
_SCHEDULE_EXPIRY = (
    update(CaptiveRevokeJob)
    .where(col(CaptiveRevokeJob.id) == bindparam("owned_grant"))
    .values(expiry=True, due_utc=bindparam("expiry_due"))
)


class LeaseBusy(Exception):
    """A competing reservation is still pending and the guest can retry."""


class LeaseLost(Exception):
    """The expected reservation no longer owns the authorization slot."""


class StaleAdmission(Exception):
    """The saved settings were superseded before a request could reserve."""


class ActiveBooking(Exception):
    """A matching active grant is a genuine duplicate."""


def _utc(value: datetime) -> datetime:
    """Interpret SQLite's naive datetime values as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _check_revision(
    session: Session, revision: int, generation: str | None, now: datetime, mac: str | None
) -> OmadaConfig:
    """Check committed settings and device ownership in the same indexed read."""
    checked = session.exec(
        _ADMISSION_STATE,
        params={"revision": revision, "device_mac": mac or ""},
    ).first()
    if checked is None:
        raise StaleAdmission
    config, report, is_fenced = checked
    if generation is not None and (
        report is None
        or report.runtime_generation != generation
        or guest_display_state(config, report, now) not in {"applied", "confirmed"}
    ):
        raise StaleAdmission
    if mac is not None and is_fenced:
        raise LeaseBusy
    return config


def _eligible_voucher(voucher: Voucher | None, now: datetime) -> Voucher:
    """Recheck eligibility without updating activation, counts or lifecycle."""
    if voucher is None or voucher.status in {VoucherStatus.REVOKED, VoucherStatus.EXPIRED}:
        raise VoucherRedemptionError("This code is no longer valid.")
    if voucher.is_activated_for_expiry and voucher.expires_utc < now:
        raise VoucherRedemptionError("This code has expired.")
    return voucher


def _available_slot(
    repository: AccessGrantRepository, voucher: Voucher, now: datetime, counted: int, duplicate: int
) -> None:
    """Distinguish a real duplicate or device limit from a temporary lease."""
    if duplicate == 2:
        raise VoucherRedemptionError("Your device is already authorized with this code.")
    if duplicate == 1:
        raise LeaseBusy
    if counted >= voucher.max_devices:
        if (
            repository.count_active_by_voucher_code(voucher.code, now=now, include_leases=False)
            >= voucher.max_devices
        ):
            raise VoucherDeviceLimitError("This code has reached its maximum number of devices.")
        raise LeaseBusy


def _live_reservation(grant: AccessGrant | None, now: datetime) -> AccessGrant:
    """Return only the caller's unexpired, unfinalized captive reservation."""
    if (
        grant is None
        or grant.status != GrantStatus.PENDING
        or grant.reservation_deadline_utc is None
        or _utc(grant.reservation_deadline_utc) <= now
    ):
        raise LeaseLost
    return grant


def _prepare_cleanup(
    session: Session, grant: AccessGrant, target: CaptiveRevokeTarget | None, config: OmadaConfig
) -> None:
    """Persist recovery before I/O, in the same commit as the reservation."""
    if target is None:
        return
    assert grant.reservation_deadline_utc is not None
    session.add(
        CaptiveRevokeJob(
            id=grant.id,
            mac=grant.mac,
            due_utc=_utc(grant.reservation_deadline_utc),
            target_json=target.with_credentials(config).model_dump_json(),
        )
    )


def _finalize_voucher(session: Session, grant_id: UUID, code: str, now: datetime) -> AccessGrant:
    """Read the owned reservation and account the matching eligible voucher."""
    state = AccessGrantRepository(session).voucher_finalization_state(code, grant_id)
    if state is None:
        raise LeaseLost
    candidate, voucher, occupied = state
    grant = _live_reservation(candidate, now)
    if grant.voucher_code != code:
        raise LeaseLost
    voucher = _eligible_voucher(voucher, now)
    if occupied >= voucher.max_devices:
        raise VoucherDeviceLimitError("This code has reached its maximum number of devices.")
    account_voucher_use(voucher, now)
    return grant


class CaptiveAttemptService:
    """Coordinate attempts shared by both listeners without holding locks during I/O."""

    def __init__(
        self, engine: Engine, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        """Bind an independent database engine and optional controlled UTC clock."""
        self.engine = engine
        self.clock = clock

    @contextmanager
    def _writer(self, cancelled: Callable[[], bool] | None = None) -> Iterator[Session]:
        """Open a fresh SQLite write transaction and roll back failed operations."""
        with Session(self.engine, expire_on_commit=False) as session:
            connection = session.connection()
            # Wait for existing readers before the cancellation check, not at COMMIT.
            connection.exec_driver_sql(
                "BEGIN EXCLUSIVE" if cancelled is not None else "BEGIN IMMEDIATE"
            )
            yield session
            if cancelled is not None:
                session.flush()
                if cancelled():
                    raise LeaseLost
            try:
                session.commit()
            except Exception:
                # A commit failure can deactivate SQLAlchemy's transaction before the
                # driver's transaction ends. Never return that connection to the pool.
                connection.invalidate()
                raise

    def reserve_booking(
        self,
        grant: AccessGrant,
        *,
        revision: int,
        generation: str | None = None,
        revoke_target: CaptiveRevokeTarget | None = None,
    ) -> AccessGrant:
        """Reserve an eligible booking or reject its duplicate under the writer lock."""
        with self._writer() as session:
            now = self.clock()
            config = _check_revision(
                session, revision, generation, now, grant.mac if revoke_target is not None else None
            )
            existing = AccessGrantRepository(session).find_pending_or_active_by_mac(
                grant.mac, now=now
            )
            for entry in existing:
                if entry.voucher_code is not None or not _same_booking(entry, grant):
                    continue
                if entry.status == GrantStatus.ACTIVE:
                    raise ActiveBooking
                if entry.reservation_deadline_utc is not None:
                    raise LeaseBusy
            grant.reservation_deadline_utc = now + RESERVATION_LIFETIME
            _prepare_cleanup(session, grant, revoke_target, config)
            session.add(grant)
        return grant

    def reserve_voucher(
        self,
        code: str,
        mac: str,
        *,
        revision: int,
        generation: str | None = None,
        revoke_target: CaptiveRevokeTarget | None = None,
    ) -> AccessGrant:
        """Reserve a voucher slot without consuming it."""
        with self._writer() as session:
            now = self.clock()
            repository = AccessGrantRepository(session)
            candidate, counted, duplicate = repository.voucher_reservation_state(
                code, mac, now
            ) or (None, 0, 0)
            voucher = _eligible_voucher(candidate, now)
            _available_slot(repository, voucher, now, counted, duplicate)
            config = _check_revision(
                session, revision, generation, now, mac if revoke_target is not None else None
            )
            grant = make_voucher_grant(voucher, mac, now)
            grant.reservation_deadline_utc = now + RESERVATION_LIFETIME
            _prepare_cleanup(session, grant, revoke_target, config)
            session.add(grant)
        return grant

    def finalize(
        self,
        attempt: AccessGrant,
        *,
        controller_grant_id: str | None,
        success_audit: AuditLog | None = None,
        guest_evidence: tuple[int, str] | None = None,
        can_confirm: Callable[[], bool] | None = None,
        on_confirmation: Callable[[], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> AccessGrant:
        """Commit activation, voucher use and success audit after confirmed controller I/O."""
        published = False
        with self._writer(cancelled) as session:
            now = self.clock()
            if attempt.voucher_code is not None:
                grant = _finalize_voucher(session, attempt.id, attempt.voucher_code, now)
            else:
                grant = _live_reservation(session.get(AccessGrant, attempt.id), now)
            grant.status = GrantStatus.ACTIVE
            grant.reservation_deadline_utc = None
            grant.controller_grant_id = controller_grant_id
            grant.omada_gateway_mac = attempt.omada_gateway_mac
            grant.omada_ap_mac = attempt.omada_ap_mac
            grant.omada_vid = attempt.omada_vid
            grant.omada_ssid_name = attempt.omada_ssid_name
            grant.omada_radio_id = attempt.omada_radio_id
            grant.updated_utc = now
            if guest_evidence is not None and can_confirm is not None and can_confirm():
                revision, generation = guest_evidence
                published = confirm_guest_access(
                    session, revision=revision, generation=generation, now=now
                )
            if success_audit is not None:
                session.add(success_audit)
            # The journal row is not loaded in this session. Use the same writer
            # connection directly rather than running ORM synchronization/autoflush.
            session.connection().execute(
                _SCHEDULE_EXPIRY, {"owned_grant": grant.id, "expiry_due": _utc(grant.end_utc)}
            )
        if published and on_confirmation is not None:
            on_confirmation()
        return grant

    def release(
        self, grant_id: UUID, *, acknowledged: bool = False, interrupted: bool = False
    ) -> None:
        """Remove only the unfinalized reservation owned by this attempt."""
        with self._writer() as session:
            statement = select(AccessGrant).where(
                AccessGrant.id == grant_id,
                AccessGrant.status == GrantStatus.PENDING,
                col(AccessGrant.reservation_deadline_utc).is_not(None),
            )
            grant = session.exec(statement).first()
            if grant is not None:
                session.delete(grant)
                unclaimed = (
                    col(CaptiveRevokeJob.id) == grant_id,
                    col(CaptiveRevokeJob.claim).is_(None),
                )
                if acknowledged:
                    session.exec(
                        update(CaptiveRevokeJob).where(*unclaimed).values(due_utc=self.clock())
                    )
                elif not interrupted:
                    session.exec(delete(CaptiveRevokeJob).where(*unclaimed))


def _same_booking(first: AccessGrant, second: AccessGrant) -> bool:
    """Compare the normalized booking identity without using raw submitted codes."""
    return bool(
        first.booking_ref
        and second.booking_ref
        and first.booking_ref.casefold() == second.booking_ref.casefold()
    )
