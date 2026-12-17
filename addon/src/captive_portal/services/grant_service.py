# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Grant service for access grant lifecycle management."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlmodel import Session

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.persistence.captive_revoke_repository import has_revocation_fence
from captive_portal.persistence.database import run_db_work
from captive_portal.persistence.repositories import AccessGrantRepository
from captive_portal.utils.time_utils import ceil_to_minute


def calculate_grant_end_with_grace(booking_end: datetime, grace_minutes: int) -> datetime:
    """
    Calculate grant end time with grace period.

    Args:
        booking_end: Booking end time
        grace_minutes: Grace period in minutes (0-30)

    Returns:
        End time with grace period added
    """
    return booking_end + timedelta(minutes=grace_minutes)


class GrantNotFoundError(Exception):
    """Raised when grant ID not found."""


class GrantOperationError(Exception):
    """Raised when grant operation fails (e.g., revoke on revoked grant)."""


class GrantService:
    """Service for access grant lifecycle operations."""

    def __init__(
        self,
        session: Session,
        grant_repo: AccessGrantRepository | None = None,
    ):
        """Initialize grant service.

        Args:
            session: Database session
            grant_repo: Optional grant repository (creates if None)
        """
        self.session = session
        self.grant_repo = grant_repo or AccessGrantRepository(session)

    async def create(
        self,
        mac: str,
        start_utc: datetime,
        end_utc: datetime,
        voucher_code: str | None = None,
        booking_ref: str | None = None,
        session_token: str | None = None,
    ) -> AccessGrant:
        """Create access grant with timestamp rounding.

        Args:
            mac: Device MAC address (required)
            start_utc: Grant start time (will be floored to minute)
            end_utc: Grant end time (will be ceiled to minute)
            voucher_code: Optional voucher code FK
            booking_ref: Optional booking reference (case-sensitive)
            session_token: Optional session token (when voucher_code is None)

        Returns:
            Created access grant with PENDING status

        Raises:
            ValueError: If MAC is empty or times are invalid
        """
        if not mac or not mac.strip():
            raise ValueError("MAC address is required")

        if end_utc <= start_utc:
            raise ValueError("end_utc must be after start_utc")

        # AccessGrant __init__ handles timestamp rounding automatically
        grant = AccessGrant(
            voucher_code=voucher_code,
            booking_ref=booking_ref,
            device_id=mac,
            mac=mac,
            session_token=session_token,
            start_utc=start_utc,
            end_utc=end_utc,
            status=GrantStatus.PENDING,
        )

        self.grant_repo.add(grant)
        self.grant_repo.commit()
        return grant

    async def extend(
        self,
        grant_id: UUID,
        additional_minutes: int,
        current_time: datetime | None = None,
    ) -> AccessGrant:
        """Extend grant duration by adding minutes to end_utc.

        Args:
            grant_id: Grant UUID
            additional_minutes: Minutes to add to end_utc (>0)
            current_time: Optional current time (defaults to now UTC)

        Returns:
            Updated grant with extended end_utc (ceiled to minute)

        Raises:
            GrantNotFoundError: If grant_id not found
            GrantOperationError: If grant is revoked, unconfirmed, or fenced by revocation
            ValueError: If additional_minutes <= 0
        """
        if additional_minutes <= 0:
            raise ValueError("additional_minutes must be > 0")

        if current_time is None:
            current_time = datetime.now(UTC)

        return await run_db_work(self._extend, grant_id, additional_minutes, current_time)

    def _extend(
        self, grant_id: UUID, additional_minutes: int, current_time: datetime
    ) -> AccessGrant:
        """Check eligibility and persist the extension in the worker thread."""
        # Serialize eligibility and extension with the device revoke claimant.
        self.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        grant = self.session.get(AccessGrant, grant_id, populate_existing=True)
        if not grant:
            self.session.rollback()
            raise GrantNotFoundError(f"Grant {grant_id} not found")

        if grant.status == GrantStatus.REVOKED:
            self.session.rollback()
            raise GrantOperationError(f"Cannot extend revoked grant {grant_id}")
        if grant.reservation_deadline_utc is not None:
            self.session.rollback()
            raise GrantOperationError("Cannot extend an unconfirmed captive authorization")
        job = self.session.get(CaptiveRevokeJob, grant_id)
        if (job is not None and job.confirmed_utc is not None) or has_revocation_fence(
            self.session, grant.mac.upper()
        ):
            self.session.rollback()
            raise GrantOperationError("Cannot extend a grant during or after controller revocation")

        # Extend end_utc and ceil to next minute
        new_end = grant.end_utc + timedelta(minutes=additional_minutes)
        grant.end_utc = ceil_to_minute(new_end)
        grant.updated_utc = current_time
        if job is not None and job.expiry:
            job.due_utc = grant.end_utc

        # Reactivate expired grant if being extended
        if grant.status == GrantStatus.EXPIRED:
            grant.status = GrantStatus.ACTIVE

        self.grant_repo.commit()
        self.session.refresh(grant)
        return grant

    async def revoke(
        self,
        grant_id: UUID,
        current_time: datetime | None = None,
    ) -> AccessGrant:
        """Revoke access grant (idempotent).

        Args:
            grant_id: Grant UUID
            current_time: Optional current time (defaults to now UTC)

        Returns:
            Updated grant with REVOKED status and end_utc set to current time

        Raises:
            GrantNotFoundError: If grant_id not found
            GrantOperationError: If a captive reservation still owns the grant
        """
        if current_time is None:
            current_time = datetime.now(UTC)

        return await run_db_work(self._revoke, grant_id, current_time)

    def _revoke(self, grant_id: UUID, current_time: datetime) -> AccessGrant:
        """Persist the local revoke and make its pinned job due in one transaction."""
        self.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        grant = self.session.get(AccessGrant, grant_id, populate_existing=True)
        if not grant:
            self.session.rollback()
            raise GrantNotFoundError(f"Grant {grant_id} not found")

        # Idempotent - revoke already-revoked grant is no-op
        if grant.status == GrantStatus.REVOKED:
            self.session.expunge(grant)
            self.session.rollback()
            return grant
        if grant.reservation_deadline_utc is not None:
            self.session.rollback()
            raise GrantOperationError("Cannot revoke an in-flight captive authorization")

        # Revoke grant: set status and end time to current time
        grant.status = GrantStatus.REVOKED
        grant.end_utc = current_time
        grant.updated_utc = current_time
        job = self.session.get(CaptiveRevokeJob, grant_id)
        if job is not None and job.expiry and job.confirmed_utc is None:
            job.due_utc = min(current_time, job.due_utc.replace(tzinfo=UTC))

        # Return a loaded snapshot, not an expired ORM object whose first access
        # would check out a connection while the controller worker needs one.
        self.session.flush()
        self.session.expunge(grant)
        self.grant_repo.commit()
        return grant
