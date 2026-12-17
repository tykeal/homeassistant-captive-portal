# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Voucher service for creation, validation, and redemption logic."""

import asyncio
import secrets
import string
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.voucher import Voucher, VoucherStatus
from captive_portal.persistence.repositories import (
    AccessGrantRepository,
    VoucherRepository,
)
from captive_portal.utils.time_utils import ceil_to_minute, floor_to_minute


class VoucherCollisionError(Exception):
    """Raised when voucher code generation exhausts retry attempts."""


class VoucherRedemptionError(Exception):
    """Raised when voucher cannot be redeemed (expired, revoked, etc.)."""


class VoucherDeviceLimitError(VoucherRedemptionError):
    """Raised when voucher has reached max device limit."""


class VoucherNotFoundError(Exception):
    """Raised when a voucher code cannot be found."""

    def __init__(self, code: str) -> None:
        """Initialize with the missing voucher code."""
        self.code = code
        super().__init__(code)


class VoucherExpiredError(Exception):
    """Raised when an operation targets an expired voucher."""

    def __init__(self, code: str) -> None:
        """Initialize with the expired voucher code."""
        self.code = code
        super().__init__(code)


class VoucherRedeemedError(Exception):
    """Raised when an operation is disallowed because the voucher was redeemed."""

    def __init__(self, code: str) -> None:
        """Initialize with the redeemed voucher code."""
        self.code = code
        super().__init__(code)


def make_voucher_grant(voucher: Voucher, mac: str, now: datetime) -> AccessGrant:
    """Build a voucher grant without consuming a use or starting the expiry clock."""
    start = floor_to_minute(now)
    return AccessGrant(
        voucher_code=voucher.code,
        booking_ref=voucher.booking_ref,
        mac=mac,
        device_id=mac,
        start_utc=start,
        end_utc=ceil_to_minute(start + timedelta(minutes=voucher.duration_minutes)),
        status=GrantStatus.PENDING,
    )


def account_voucher_use(voucher: Voucher, now: datetime) -> None:
    """Apply first-use and redemption accounting without committing."""
    if voucher.status == VoucherStatus.UNUSED:
        if voucher.activated_utc is None:
            voucher.activated_utc = now
        voucher.status = VoucherStatus.ACTIVE
    voucher.redeemed_count += 1
    voucher.last_redeemed_utc = now


class VoucherService:
    """Service for voucher lifecycle operations."""

    def __init__(
        self,
        session: Session,
        voucher_repo: VoucherRepository | None = None,
        grant_repo: AccessGrantRepository | None = None,
    ):
        """Initialize voucher service.

        Args:
            session: Database session
            voucher_repo: Optional voucher repository (creates if None)
            grant_repo: Optional grant repository (creates if None)
        """
        self.session = session
        self.voucher_repo = voucher_repo or VoucherRepository(session)
        self.grant_repo = grant_repo or AccessGrantRepository(session)

    def expire_stale_vouchers(
        self,
        vouchers: list[Voucher],
        current_time: datetime | None = None,
    ) -> int:
        """Transition ACTIVE vouchers past expiry to EXPIRED.

        Iterates *vouchers* and sets ``status = EXPIRED`` for each
        entry whose expiry timer has started and whose
        ``expires_utc`` is in the past.  Changes are flushed to
        the session so the caller sees updated objects immediately;
        the caller is responsible for committing the transaction.

        Args:
            vouchers: Voucher instances to inspect.
            current_time: Reference "now" (defaults to UTC now).

        Returns:
            Number of vouchers whose status was changed.
        """
        if current_time is None:
            current_time = datetime.now(UTC)

        count = 0
        for voucher in vouchers:
            if voucher.status != VoucherStatus.ACTIVE:
                continue
            if not voucher.is_activated_for_expiry:
                continue
            expires = voucher.expires_utc
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            if current_time > expires:
                voucher.status = VoucherStatus.EXPIRED
                voucher.status_changed_utc = current_time
                count += 1

        if count:
            self.session.flush()

        return count

    def _generate_code(self, length: int = 10) -> str:
        """Generate random voucher code (A-Z0-9).

        Args:
            length: Code length (4-24, default 10)

        Returns:
            Random uppercase alphanumeric code
        """
        if not 4 <= length <= 24:
            raise ValueError("Voucher code length must be 4-24 characters")
        alphabet = string.ascii_uppercase + string.digits
        return "".join(secrets.choice(alphabet) for _ in range(length))

    async def create(
        self,
        duration_minutes: int,
        booking_ref: str | None = None,
        up_kbps: int | None = None,
        down_kbps: int | None = None,
        code_length: int = 10,
        max_retries: int = 5,
        allowed_vlans: list[int] | None = None,
        max_devices: int = 1,
    ) -> Voucher:
        """Create voucher with collision retry logic (D3 decision).

        Implements exponential backoff: 50ms, 100ms, 200ms, 400ms, 800ms per
        phase1.md specification.

        Args:
            duration_minutes: Grant duration (>0)
            booking_ref: Optional booking reference (case-sensitive)
            up_kbps: Optional upload bandwidth limit (>0)
            down_kbps: Optional download bandwidth limit (>0)
            code_length: Code length (4-24, default 10)
            max_retries: Max collision retry attempts (default 5)
            allowed_vlans: Optional VLAN restriction list (1-4094)
            max_devices: Max simultaneous devices (>=1, default 1)

        Returns:
            Created voucher with generated code

        Raises:
            VoucherCollisionError: If max retries exhausted
            ValueError: If invalid parameters
        """
        if duration_minutes <= 0:
            raise ValueError("duration_minutes must be > 0")

        backoff_ms = [50, 100, 200, 400, 800]  # Exponential backoff per spec

        for attempt in range(max_retries):
            try:
                code = self._generate_code(code_length)
                voucher = Voucher(
                    code=code,
                    duration_minutes=duration_minutes,
                    booking_ref=booking_ref,
                    up_kbps=up_kbps,
                    down_kbps=down_kbps,
                    status=VoucherStatus.UNUSED,
                    redeemed_count=0,
                    allowed_vlans=allowed_vlans,
                    max_devices=max_devices,
                )
                self.voucher_repo.add(voucher)
                self.voucher_repo.commit()
                return voucher
            except IntegrityError:
                # PK collision - code already exists
                self.voucher_repo.rollback()
                if attempt < max_retries - 1:
                    # Retry with backoff
                    await asyncio.sleep(backoff_ms[attempt] / 1000.0)
                else:
                    # Exhausted retries
                    raise VoucherCollisionError(
                        f"Failed to generate unique voucher code after {max_retries} attempts"
                    )

        # Unreachable, but satisfy type checker
        raise VoucherCollisionError("Unexpected code path")

    async def redeem(
        self,
        code: str,
        mac: str,
        current_time: datetime | None = None,
    ) -> AccessGrant:
        """Redeem voucher for network access grant.

        Args:
            code: Voucher code (A-Z0-9)
            mac: Device MAC address
            current_time: Optional current time (defaults to now UTC)

        Returns:
            Created access grant

        Raises:
            VoucherRedemptionError: If voucher invalid/expired/revoked
        """
        if current_time is None:
            current_time = datetime.now(UTC)

        # Retrieve voucher
        voucher = self.voucher_repo.get_by_code(code)
        if not voucher:
            raise VoucherRedemptionError(f"Voucher code '{code}' not found")

        if voucher.status == VoucherStatus.REVOKED:
            raise VoucherRedemptionError(f"Voucher '{code}' has been revoked")

        # Check expiration — skip only for truly unactivated vouchers.
        if voucher.is_activated_for_expiry and voucher.expires_utc < current_time:
            voucher.status = VoucherStatus.EXPIRED
            self.voucher_repo.commit()
            raise VoucherRedemptionError(f"Voucher '{code}' expired at {voucher.expires_utc}")

        self._check_voucher_capacity(voucher, mac)
        grant = make_voucher_grant(voucher, mac, current_time)
        account_voucher_use(voucher, current_time)

        # Persist changes
        self.grant_repo.add(grant)
        self.voucher_repo.commit()  # Commits both voucher update and grant insert

        return grant

    def check_captive_eligibility(self, code: str, mac: str) -> None:
        """Check stable denial reasons without consuming a use or counting captive leases."""
        voucher = self.voucher_repo.get_by_code(code)
        if voucher is None:
            raise VoucherRedemptionError("This code was not found.")
        if voucher.status in {VoucherStatus.REVOKED, VoucherStatus.EXPIRED}:
            raise VoucherRedemptionError("This code is no longer valid.")
        if voucher.is_activated_for_expiry and voucher.expires_utc < datetime.now(UTC):
            raise VoucherRedemptionError("This code has expired.")
        if any(
            grant.voucher_code == code and grant.reservation_deadline_utc is None
            for grant in self.grant_repo.find_pending_or_active_by_mac(mac)
        ):
            raise VoucherRedemptionError("Your device is already authorized with this code.")
        if (
            self.grant_repo.count_active_by_voucher_code(code, include_leases=False)
            >= voucher.max_devices
        ):
            raise VoucherDeviceLimitError("This code has reached its maximum number of devices.")

    def _check_voucher_capacity(self, voucher: Voucher, mac: str) -> None:
        """Check duplicate redemptions and the voucher's existing device limit."""
        for grant in self.grant_repo.find_pending_or_active_by_mac(mac):
            if grant.voucher_code == voucher.code:
                raise VoucherRedemptionError("Your device is already authorized with this code.")
        active_count = self.grant_repo.count_active_by_voucher_code(voucher.code)
        if active_count >= voucher.max_devices:
            raise VoucherDeviceLimitError(
                f"Voucher '{voucher.code}' has reached its maximum of {voucher.max_devices} device(s)"
            )

    async def revoke(self, code: str, current_time: datetime | None = None) -> Voucher:
        """Revoke a voucher (idempotent for already-revoked).

        Args:
            code: Voucher code to revoke.
            current_time: Optional current time (defaults to now UTC).

        Returns:
            Updated voucher with REVOKED status.

        Raises:
            VoucherNotFoundError: If voucher code not found.
            VoucherExpiredError: If voucher has expired.
        """
        if current_time is None:
            current_time = datetime.now(UTC)

        voucher = self.voucher_repo.get_by_code(code)
        if not voucher:
            raise VoucherNotFoundError(code)

        if voucher.status == VoucherStatus.REVOKED:
            return voucher

        expires = voucher.expires_utc
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if voucher.is_activated_for_expiry and current_time > expires:
            voucher.status = VoucherStatus.EXPIRED
            voucher.status_changed_utc = current_time
            self.voucher_repo.commit()
            raise VoucherExpiredError(code)

        voucher.status = VoucherStatus.REVOKED
        voucher.status_changed_utc = current_time
        self.voucher_repo.commit()
        return voucher

    async def delete(self, code: str) -> dict[str, str | None]:
        """Hard-delete a voucher that has never been redeemed.

        Args:
            code: Voucher code to delete.

        Returns:
            Metadata dict with 'status_at_delete' and 'booking_ref'
            for audit logging by the caller.

        Raises:
            VoucherNotFoundError: If voucher code not found.
            VoucherRedeemedError: If voucher has been redeemed.
        """
        voucher = self.voucher_repo.get_by_code(code)
        if not voucher:
            raise VoucherNotFoundError(code)

        if voucher.redeemed_count > 0:
            raise VoucherRedeemedError(code)

        meta: dict[str, str | None] = {
            "status_at_delete": voucher.status.value,
            "booking_ref": voucher.booking_ref,
        }

        deleted = self.voucher_repo.delete(code)
        if not deleted:
            # Expire cached state to bypass SQLAlchemy identity map
            self.voucher_repo.session.expire_all()
            still_exists = self.voucher_repo.get_by_code(code)
            if still_exists is None:
                raise VoucherNotFoundError(code)
            else:
                raise VoucherRedeemedError(code)

        self.voucher_repo.commit()
        return meta
