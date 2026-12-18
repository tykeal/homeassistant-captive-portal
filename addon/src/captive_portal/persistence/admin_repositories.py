# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Administrative repository implementations."""

from typing import Any, cast
from uuid import UUID

from sqlmodel import col, select

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from captive_portal.models.ha_integration_config import HAIntegrationConfig
from captive_portal.persistence.repository_base import BaseRepository


class AdminUserRepository(BaseRepository[AdminUser]):
    """Repository for AdminUser entities."""

    def get_model_class(self) -> type[AdminUser]:
        """Return AdminUser model class."""
        return AdminUser

    def get_by_id(self, user_id: UUID) -> AdminUser | None:
        """Retrieve admin user by ID.

        Args:
            user_id: User UUID.

        Returns:
            AdminUser instance or None.
        """
        return cast(AdminUser | None, self.session.get(AdminUser, user_id))

    def get_by_username(self, username: str) -> AdminUser | None:
        """Retrieve admin user by username.

        Args:
            username: Username (case-sensitive).

        Returns:
            AdminUser instance or None.
        """
        statement: Any = select(AdminUser).where(AdminUser.username == username)
        result: AdminUser | None = self.session.exec(statement).first()
        return result

    def email_in_use(self, email: str, *, excluding: UUID | None = None) -> bool:
        """Check exact stored email, optionally excluding the edited account."""
        query = select(AdminUser.id).where(col(AdminUser.email) == email)
        if excluding is not None:
            query = query.where(col(AdminUser.id) != excluding)
        return self.session.exec(query.limit(1)).first() is not None

    def has_other_active_admin(self, account_id: UUID) -> bool:
        """Check whether at least one other account is an active administrator."""
        query = select(AdminUser.id).where(
            col(AdminUser.id) != account_id,
            col(AdminUser.role) == AdminRole.ADMIN,
            col(AdminUser.active).is_(True),
        )
        return self.session.exec(query.limit(1)).first() is not None


class AuditLogRepository(BaseRepository[AuditLog]):
    """Repository for AuditLog entities (append-only)."""

    def append(self, entry: AuditLog) -> None:
        """Stage a row for the existing transaction without committing."""
        self.session.add(entry)

    def get_model_class(self) -> type[AuditLog]:
        """Return AuditLog model class."""
        return AuditLog

    def get_by_id(self, log_id: UUID) -> AuditLog | None:
        """Retrieve audit log by ID.

        Args:
            log_id: Log entry UUID.

        Returns:
            AuditLog instance or None.
        """
        return cast(AuditLog | None, self.session.get(AuditLog, log_id))


class HAIntegrationConfigRepository(BaseRepository[HAIntegrationConfig]):
    """Repository for HAIntegrationConfig entities."""

    def get_model_class(self) -> type[HAIntegrationConfig]:
        """Return HAIntegrationConfig model class."""
        return HAIntegrationConfig

    def get_by_id(self, config_id: UUID) -> HAIntegrationConfig | None:
        """Retrieve config by ID.

        Args:
            config_id: Config UUID.

        Returns:
            HAIntegrationConfig instance or None.
        """
        return cast(HAIntegrationConfig | None, self.session.get(HAIntegrationConfig, config_id))

    def get_by_integration_id(self, integration_id: str) -> HAIntegrationConfig | None:
        """Retrieve config by integration ID.

        Args:
            integration_id: HA integration identifier.

        Returns:
            HAIntegrationConfig instance or None.
        """
        statement: Any = select(HAIntegrationConfig).where(
            HAIntegrationConfig.integration_id == integration_id
        )
        result: HAIntegrationConfig | None = self.session.exec(statement).first()
        return result
