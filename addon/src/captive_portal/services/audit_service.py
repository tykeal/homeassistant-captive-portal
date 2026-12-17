# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Audit logging service for tracking admin and system events."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlmodel import Session

from captive_portal.models.audit_log import AuditLog
from captive_portal.persistence.database import run_db_work
from captive_portal.persistence.repositories import AuditLogRepository


class AuditService:
    """Service for creating immutable audit log entries."""

    def __init__(
        self,
        session: Session,
        audit_repo: AuditLogRepository | None = None,
    ):
        """Initialize audit service.

        Args:
            session: Database session
            audit_repo: Optional audit repository (creates if None)
        """
        self.session = session
        self.audit_repo = audit_repo or AuditLogRepository(session)

    async def log(
        self,
        actor: str,
        action: str,
        outcome: str,
        role_snapshot: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> AuditLog:
        """Create an audit entry without waiting for SQLite on the request loop.

        Args:
            actor: Username or system identifier performing action
            action: Action identifier (e.g., 'voucher.create', 'grant.revoke')
            outcome: Outcome code (e.g., 'success', 'denied', 'error')
            role_snapshot: Optional role at time of action (for RBAC auditing)
            target_type: Optional target entity type (e.g., 'voucher', 'grant')
            target_id: Optional target entity ID (UUID or code)
            meta: Optional JSON metadata (e.g., reason, IP, error details)

        Returns:
            Created audit log entry (immutable)
        """
        entry = AuditLog(
            actor=actor,
            role_snapshot=role_snapshot,
            action=action,
            target_type=target_type,
            target_id=target_id,
            outcome=outcome,
            meta=meta or {},
        )

        return await run_db_work(self._persist, entry)

    def _persist(self, entry: AuditLog) -> AuditLog:
        """Persist the constructed audit record using the caller's session."""
        self.audit_repo.add(entry)
        self.audit_repo.commit()
        return entry

    def stage(self, entry: AuditLog) -> None:
        """Append a prebuilt audit event without taking ownership of the transaction."""
        self.audit_repo.append(entry)

    async def log_voucher_created(
        self,
        actor: str,
        role: str,
        voucher_code: str,
        duration_minutes: int,
        booking_ref: str | None = None,
    ) -> AuditLog:
        """Log voucher creation event.

        Args:
            actor: Admin username
            role: Admin role at time of creation
            voucher_code: Generated voucher code
            duration_minutes: Grant duration
            booking_ref: Optional booking reference

        Returns:
            Audit log entry
        """
        return await self.log(
            actor=actor,
            role_snapshot=role,
            action="voucher.create",
            outcome="success",
            target_type="voucher",
            target_id=voucher_code,
            meta={
                "duration_minutes": duration_minutes,
                "booking_ref": booking_ref,
            },
        )

    async def log_voucher_redeemed(
        self,
        voucher_code: str,
        mac: str,
        grant_id: UUID,
        outcome: str = "success",
        error: str | None = None,
    ) -> AuditLog:
        """Log voucher redemption attempt.

        Args:
            voucher_code: Voucher code being redeemed
            mac: Device MAC address
            grant_id: Created grant UUID (if successful)
            outcome: 'success', 'denied', or 'error'
            error: Optional error message (if outcome != success)

        Returns:
            Audit log entry
        """
        return await self.log(
            actor=f"guest:{mac}",
            action="voucher.redeem",
            outcome=outcome,
            target_type="voucher",
            target_id=voucher_code,
            meta={
                "mac": mac,
                "grant_id": str(grant_id) if grant_id else None,
                "error": error,
            },
        )

    async def log_grant_extended(
        self,
        actor: str,
        role: str,
        grant_id: UUID,
        additional_minutes: int,
        new_end_utc: datetime,
    ) -> AuditLog:
        """Log grant extension event.

        Args:
            actor: Admin username
            role: Admin role
            grant_id: Grant UUID
            additional_minutes: Minutes added
            new_end_utc: New end timestamp

        Returns:
            Audit log entry
        """
        return await self.log(
            actor=actor,
            role_snapshot=role,
            action="grant.extend",
            outcome="success",
            target_type="grant",
            target_id=str(grant_id),
            meta={
                "additional_minutes": additional_minutes,
                "new_end_utc": new_end_utc.isoformat(),
            },
        )

    async def log_grant_revoked(
        self,
        actor: str,
        role: str,
        grant_id: UUID,
        reason: str | None = None,
    ) -> AuditLog:
        """Log grant revocation event.

        Args:
            actor: Admin username
            role: Admin role
            grant_id: Grant UUID
            reason: Optional revocation reason

        Returns:
            Audit log entry
        """
        return await self.log(
            actor=actor,
            role_snapshot=role,
            action="grant.revoke",
            outcome="success",
            target_type="grant",
            target_id=str(grant_id),
            meta={"reason": reason},
        )

    async def log_rbac_denied(
        self,
        actor: str,
        role: str,
        action: str,
        target_type: str | None = None,
        target_id: str | None = None,
    ) -> AuditLog:
        """Log RBAC permission denied event.

        Args:
            actor: Username attempting action
            role: User role
            action: Action attempted (e.g., 'grants.extend')
            target_type: Optional target entity type
            target_id: Optional target entity ID

        Returns:
            Audit log entry
        """
        return await self.log(
            actor=actor,
            role_snapshot=role,
            action=action,
            outcome="denied",
            target_type=target_type,
            target_id=target_id,
            meta={"rbac_denial": True},
        )

    async def log_admin_action(
        self,
        admin_id: UUID,
        action: str,
        target_type: str | None = None,
        target_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AuditLog:
        """Log general admin action.

        Args:
            admin_id: Admin user ID performing action
            action: Action identifier (e.g., 'list_grants', 'extend_grant')
            target_type: Optional target entity type
            target_id: Optional target entity ID
            metadata: Optional additional metadata

        Returns:
            Audit log entry
        """
        return await self.log(
            actor=str(admin_id),
            action=action,
            outcome="success",
            target_type=target_type,
            target_id=target_id,
            meta=metadata,
        )
