# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Access grant model for active network authorizations."""

from datetime import UTC, datetime
from enum import Enum
from typing import Any
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel

from captive_portal.utils.time_utils import ceil_to_minute, floor_to_minute


class GrantStatus(str, Enum):
    """Access grant lifecycle status."""

    PENDING = "pending"
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"
    FAILED = "failed"


class AccessGrant(SQLModel, table=True):
    """AccessGrant represents an active or historical network authorization.

    Attributes:
        id: Primary key (UUID)
        voucher_code: Optional FK to voucher (nullable)
        booking_ref: Optional case-sensitive booking identifier (nullable)
        user_input_code: Original user input code for audit trail (nullable)
        booking_identifier: Alias for booking_ref for Phase 5 compatibility
        device_id: Device identifier (required)
        mac: Device MAC address (required)
        integration_id: HA integration identifier for booking-based grants
        session_token: Temporary session token fallback (nullable)
        start_utc: Grant start timestamp (UTC, minute precision)
        end_utc: Grant expiration timestamp (UTC, minute precision)
        controller_grant_id: External controller grant ID (nullable)
        status: Current grant status
        reservation_deadline_utc: Exclusive deadline for a new captive attempt, if leased
        created_utc: Creation timestamp (UTC)
        updated_utc: Last update timestamp (UTC)
        omada_gateway_mac: Omada gateway MAC for revocation (nullable)
        omada_ap_mac: Omada access-point MAC for revocation (nullable)
        omada_vid: Omada VLAN ID for revocation (nullable)
        omada_ssid_name: Omada SSID name for revocation (nullable)
        omada_radio_id: Omada radio identifier for revocation (nullable)
    """

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    voucher_code: str | None = Field(default=None, max_length=24, foreign_key="voucher.code")
    booking_ref: str | None = Field(default=None, max_length=128)
    user_input_code: str | None = Field(default=None, max_length=128)
    device_id: str = Field(max_length=128, index=True)  # Phase 5: device identifier
    mac: str = Field(max_length=17, index=True)  # AA:BB:CC:DD:EE:FF format
    integration_id: str | None = Field(default=None, max_length=128)  # Phase 5: HA integration
    session_token: str | None = Field(default=None, max_length=64)
    start_utc: datetime = Field(index=True)
    end_utc: datetime = Field(index=True)
    controller_grant_id: str | None = Field(default=None, max_length=128)
    # Omada controller connection params (for revocation)
    omada_gateway_mac: str | None = Field(default=None, max_length=17)
    omada_ap_mac: str | None = Field(default=None, max_length=17)
    omada_vid: str | None = Field(default=None, max_length=8)
    omada_ssid_name: str | None = Field(default=None, max_length=64)
    omada_radio_id: str | None = Field(default=None, max_length=2)
    status: GrantStatus = Field(default=GrantStatus.PENDING)
    reservation_deadline_utc: datetime | None = Field(default=None)
    created_utc: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_utc: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def booking_identifier(self) -> str | None:
        """Alias for booking_ref for Phase 5 compatibility."""
        return self.booking_ref

    def __init__(self, **data: Any) -> None:
        """Initialize AccessGrant with minute-precision timestamp rounding.

        Truncation strategy:
            - start_utc: floor to minute (grant starts at or after requested time)
            - end_utc: ceil to minute (grant expires at or after requested time)
            - Ensures grants are never shorter than requested duration
        """
        # Round start_utc down to minute
        if "start_utc" in data:
            data["start_utc"] = floor_to_minute(data["start_utc"])
        # Round end_utc up to next minute (ceil)
        if "end_utc" in data:
            data["end_utc"] = ceil_to_minute(data["end_utc"])
        super().__init__(**data)
