# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Access grant repository implementation."""

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, case, func, or_, true
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.voucher import Voucher
from captive_portal.persistence.repository_base import BaseRepository


def _counted_grant(now: datetime, *, include_leases: bool = True) -> ColumnElement[bool]:
    """Keep original pending records and only count captive leases while live."""
    deadline = col(AccessGrant.reservation_deadline_utc)
    pending = or_(deadline.is_(None), deadline > now) if include_leases else deadline.is_(None)
    return or_(
        col(AccessGrant.status) == GrantStatus.ACTIVE,
        and_(col(AccessGrant.status) == GrantStatus.PENDING, pending),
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
        duplicate = case(
            (
                col(AccessGrant.mac) == mac,
                case((col(AccessGrant.reservation_deadline_utc).is_(None), 2), else_=1),
            ),
            else_=0,
        )
        occupancy = (
            select(
                func.count().label("occupied"),
                func.coalesce(func.max(duplicate), 0).label("duplicate"),
            )
            .select_from(AccessGrant)
            .where(col(AccessGrant.voucher_code) == code, _counted_grant(now))
            .subquery()
        )
        statement = (
            select(Voucher, occupancy.c.occupied, occupancy.c.duplicate)
            .join_from(Voucher, occupancy, true())
            .where(col(Voucher.code) == code)
        )
        return cast(tuple[Voucher, int, int] | None, self.session.exec(statement).first())

    def voucher_finalization_state(
        self, code: str, now: datetime, exclude: UUID
    ) -> tuple[Voucher, int] | None:
        """Return the voucher and occupied capacity in one finalization read."""
        capacity = (
            select(func.count())
            .select_from(AccessGrant)
            .where(
                col(AccessGrant.voucher_code) == code,
                col(AccessGrant.id) != exclude,
                _counted_grant(now, include_leases=False),
            )
            .scalar_subquery()
        )
        return self.session.exec(select(Voucher, capacity).where(col(Voucher.code) == code)).first()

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
