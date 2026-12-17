# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Access grant repository implementation."""

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, bindparam, case, func, or_, true
from sqlalchemy.sql.elements import BindParameter, ColumnElement
from sqlmodel import col, select

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.voucher import Voucher
from captive_portal.persistence.repository_base import BaseRepository


def _counted_grant(
    now: datetime | BindParameter[datetime], *, include_leases: bool = True
) -> ColumnElement[bool]:
    """Keep original pending records and only count captive leases while live."""
    deadline = col(AccessGrant.reservation_deadline_utc)
    pending = or_(deadline.is_(None), deadline > now) if include_leases else deadline.is_(None)
    return or_(
        col(AccessGrant.status) == GrantStatus.ACTIVE,
        and_(col(AccessGrant.status) == GrantStatus.PENDING, pending),
    )


_CODE: BindParameter[str] = bindparam("voucher_code")
_MAC: BindParameter[str] = bindparam("device_mac")
_NOW: BindParameter[datetime] = bindparam("lease_now")
_ID: BindParameter[UUID] = bindparam("owned_grant")

_DUPLICATE = case(
    (
        col(AccessGrant.mac) == _MAC,
        case((col(AccessGrant.reservation_deadline_utc).is_(None), 2), else_=1),
    ),
    else_=0,
)
_RESERVATION_OCCUPANCY = (
    select(
        func.count().label("occupied"), func.coalesce(func.max(_DUPLICATE), 0).label("duplicate")
    )
    .select_from(AccessGrant)
    .where(col(AccessGrant.voucher_code) == _CODE, _counted_grant(_NOW))
    .subquery()
)
_VOUCHER_RESERVATION = (
    select(Voucher, _RESERVATION_OCCUPANCY.c.occupied, _RESERVATION_OCCUPANCY.c.duplicate)
    .join_from(Voucher, _RESERVATION_OCCUPANCY, true())
    .where(col(Voucher.code) == _CODE)
)
_FINALIZATION_OCCUPANCY = (
    select(func.count())
    .select_from(AccessGrant)
    .where(
        col(AccessGrant.voucher_code) == _CODE,
        col(AccessGrant.id) != _ID,
        _counted_grant(_NOW, include_leases=False),
    )
    .correlate(None)
    .scalar_subquery()
)
_VOUCHER_FINALIZATION = (
    select(AccessGrant, Voucher, _FINALIZATION_OCCUPANCY)
    .outerjoin(Voucher, col(Voucher.code) == _CODE)
    .where(col(AccessGrant.id) == _ID)
)


class AccessGrantRepository(BaseRepository[AccessGrant]):
    """Repository for AccessGrant entities."""

    def get_model_class(self) -> type[AccessGrant]:
        """Return AccessGrant model class."""
        return AccessGrant

    def get_by_id(self, grant_id: UUID) -> AccessGrant | None:
        """Retrieve grant by ID.

        Args:
            grant_id: Grant UUID.

        Returns:
            AccessGrant instance or None.
        """
        return cast(AccessGrant | None, self.session.get(AccessGrant, grant_id))

    def find_active_by_mac(self, mac: str) -> list[AccessGrant]:
        """Find active grants for MAC address.

        Args:
            mac: Device MAC address.

        Returns:
            List of active grants.
        """
        from captive_portal.models.access_grant import GrantStatus

        statement: Any = (
            select(AccessGrant)
            .where(AccessGrant.mac == mac)
            .where(AccessGrant.status == GrantStatus.ACTIVE)
        )
        results: list[AccessGrant] = list(self.session.exec(statement).all())
        return results

    def find_pending_or_active_by_mac(
        self, mac: str, *, now: datetime | None = None
    ) -> list[AccessGrant]:
        """Find pending or active grants for MAC address.

        Args:
            mac: Device MAC address.
            now: Time to use for evaluating reservation leases.

        Returns:
            List of pending or active grants.
        """
        statement: Any = (
            select(AccessGrant)
            .where(AccessGrant.mac == mac)
            .where(_counted_grant(now or datetime.now(UTC)))
        )
        results: list[AccessGrant] = list(self.session.exec(statement).all())
        return results

    def count_active_by_voucher_code(
        self,
        code: str,
        *,
        now: datetime | None = None,
        include_leases: bool = True,
        exclude: UUID | None = None,
    ) -> int:
        """Count active or pending grants for a voucher code.

        Args:
            code: Voucher code to count grants for.
            now: Time to use for evaluating reservation leases.
            include_leases: Count live captive reservations too.
            exclude: Grant already owned by the caller, if any.

        Returns:
            Number of grants with status pending or active.
        """
        statement: Any = (
            select(func.count())
            .select_from(AccessGrant)
            .where(AccessGrant.voucher_code == code)
            .where(_counted_grant(now or datetime.now(UTC), include_leases=include_leases))
        )
        if exclude is not None:
            statement = statement.where(AccessGrant.id != exclude)
        result: int = self.session.exec(statement).one()
        return result

    def voucher_reservation_state(
        self, code: str, mac: str, now: datetime
    ) -> tuple[Voucher, int, int] | None:
        """Read voucher eligibility, capacity and same-device duplicates together."""
        row = self.session.exec(
            _VOUCHER_RESERVATION, params={"voucher_code": code, "device_mac": mac, "lease_now": now}
        ).first()
        return cast(tuple[Voucher, int, int] | None, row)

    def voucher_finalization_state(
        self, code: str, grant_id: UUID
    ) -> tuple[AccessGrant, Voucher | None, int] | None:
        """Return the owned lease, the voucher if present, and occupied capacity."""
        row = self.session.exec(
            _VOUCHER_FINALIZATION,
            params={"voucher_code": code, "owned_grant": grant_id},
        ).first()
        return cast(tuple[AccessGrant, Voucher | None, int] | None, row)

    def count_active_by_voucher_codes(self, codes: list[str]) -> dict[str, int]:
        """Batch-count active or pending grants per voucher code.

        Args:
            codes: List of voucher codes to count.

        Returns:
            Mapping of code to count (codes with zero are omitted).
        """
        if not codes:
            return {}

        statement: Any = (
            select(AccessGrant.voucher_code, func.count())
            .where(col(AccessGrant.voucher_code).in_(codes))
            .where(_counted_grant(datetime.now(UTC)))
            .group_by(AccessGrant.voucher_code)
        )
        rows = self.session.exec(statement).all()
        return {code: count for code, count in rows}

    def nullify_voucher_references(self, voucher_codes: list[str]) -> int:
        """Set voucher_code to NULL for grants referencing voucher codes.

        Args:
            voucher_codes: List of voucher codes being purged.

        Returns:
            Number of grant records updated.
        """
        if not voucher_codes:
            return 0

        from sqlalchemy import update as sa_update

        stmt = (
            sa_update(AccessGrant)
            .where(col(AccessGrant.voucher_code).in_(voucher_codes))
            .values(voucher_code=None)
        )
        result: Any = self.session.execute(stmt)
        self.session.flush()
        return int(result.rowcount)
