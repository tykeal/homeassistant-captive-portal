# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Voucher model for captive portal access codes."""

from datetime import UTC, datetime, timedelta
from enum import Enum

from pydantic import computed_field, field_validator
from sqlalchemy import Column
from sqlmodel import JSON as SA_JSON
from sqlmodel import Field, SQLModel


class VoucherStatus(str, Enum):
    """Voucher lifecycle status."""

    UNUSED = "unused"
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"


class Voucher(SQLModel, table=True):
    """Voucher represents a redeemable access code.

    Attributes:
        code: Unique voucher code (A-Z0-9, 4-24 chars) - Primary Key
        created_utc: Creation timestamp (UTC)
        duration_minutes: Grant duration in minutes
        up_kbps: Upload bandwidth limit (nullable, >0 when set)
        down_kbps: Download bandwidth limit (nullable, >0 when set)
        status: Current voucher status
        booking_ref: Optional case-sensitive booking reference
        redeemed_count: Number of times redeemed
        last_redeemed_utc: Timestamp of last redemption (nullable)
        activated_utc: Timestamp when expiry timer started (nullable).
            For pre-existing vouchers upgraded via migration, this
            may be an approximation derived from ``created_utc``
            rather than the actual first redemption time.
        allowed_vlans: Optional list of VLAN IDs (1-4094) authorized for
            this voucher. None or empty means unrestricted.
        max_devices: Maximum number of devices that may simultaneously
            use this voucher (default 1).
        status_changed_utc: Timestamp when voucher entered its current
            terminal status (EXPIRED or REVOKED).  ``None`` for
            UNUSED/ACTIVE vouchers.  Used as the age reference for
            purge eligibility calculations.
    """

    code: str = Field(primary_key=True, max_length=24, min_length=4)
    created_utc: datetime = Field(default_factory=lambda: datetime.now(UTC))
    duration_minutes: int = Field(gt=0)
    up_kbps: int | None = Field(default=None, gt=0)
    down_kbps: int | None = Field(default=None, gt=0)
    status: VoucherStatus = Field(default=VoucherStatus.UNUSED)
    booking_ref: str | None = Field(default=None, max_length=128)
    redeemed_count: int = Field(default=0, ge=0)
    last_redeemed_utc: datetime | None = Field(default=None)
    activated_utc: datetime | None = Field(default=None)
    allowed_vlans: list[int] | None = Field(
        default=None,
        sa_column=Column(SA_JSON, nullable=True),
    )
    max_devices: int = Field(default=1, ge=1)
    status_changed_utc: datetime | None = Field(default=None)

    @field_validator("code")
    @classmethod
    def validate_code_charset(cls, v: str) -> str:
        """Validate voucher code contains only A-Z and 0-9."""
        if not v.isupper() or not v.isalnum():
            raise ValueError("Voucher code must contain only A-Z and 0-9")
        return v

    @field_validator("booking_ref")
    @classmethod
    def validate_booking_ref(cls, v: str | None) -> str | None:
        """Trim whitespace from booking reference while preserving case."""
        return v.strip() if v else None

    @field_validator("allowed_vlans", mode="before")
    @classmethod
    def validate_vlans(cls, v: list[int] | None) -> list[int] | None:
        """Validate VLAN IDs are integers in the 1-4094 range."""
        if v is None:
            return None
        if not isinstance(v, list):
            # Pydantic only converts ValueError into a ValidationError.
            raise ValueError("allowed_vlans must be a list")  # noqa: TRY004
        for vid in v:
            if isinstance(vid, bool) or not isinstance(vid, int) or vid < 1 or vid > 4094:
                raise ValueError(f"Invalid VLAN ID: {vid} (must be 1-4094)")
        return sorted(set(v))

    @computed_field  # type: ignore[prop-decorator]
    @property
    def expires_utc(self) -> datetime:
        """Computed expiration timestamp (activation or creation + duration).

        When the voucher has been activated, expiration is calculated from
        ``activated_utc``; otherwise it falls back to ``created_utc`` as
        an estimate for display before first use.  The result is floored
        to minute precision.

        Note: Ensures timezone awareness even if stored timestamps are
        naive (from DB).
        """
        base = self.activated_utc if self.activated_utc is not None else self.created_utc
        if base.tzinfo is None:
            base = base.replace(tzinfo=UTC)

        expiry = base + timedelta(minutes=self.duration_minutes)
        # Floor to minute precision
        return expiry.replace(second=0, microsecond=0)

    @property
    def is_activated_for_expiry(self) -> bool:
        """Whether the voucher's expiry timer has started.

        Returns True when the voucher has been activated (via
        ``activated_utc``), has been redeemed at least once, or
        has moved beyond UNUSED status.  Legacy upgraded rows may
        lack ``activated_utc`` even after redemption, so the
        fallback checks ensure correct expiration enforcement.
        """
        return (
            self.activated_utc is not None
            or self.redeemed_count > 0
            or self.status != VoucherStatus.UNUSED
        )
