# SPDX-FileCopyrightText: 2026 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Timer-driven grant expiry deauthorization worker."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.engine import Engine
from sqlmodel import Session, col, select

from captive_portal.controllers.tp_omada.adapter_factory import OmadaRuntimeConfig
from captive_portal.controllers.tp_omada.adapter_protocol import OmadaControllerAdapter
from captive_portal.controllers.tp_omada.base_client import (
    OmadaClientError,
    OmadaRetryExhaustedError,
)
from captive_portal.controllers.tp_omada.dependencies import build_omada_adapter
from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.persistence.database import run_db_work
from captive_portal.persistence.omada_reload_repository import read_disabled_expiry_settings
from captive_portal.services.captive_revoke_service import (
    queue_retained_expiries,
    reconcile_captive_revocations,
)


@dataclass(frozen=True)
class _DueGrant:
    """Controller revocation fields for an expired grant."""

    id: UUID
    mac: str
    controller_grant_id: str | None
    omada_gateway_mac: str | None
    omada_ap_mac: str | None
    omada_vid: str | None
    omada_ssid_name: str | None
    omada_radio_id: str | None


class GrantExpiryService:
    """Periodic worker that expires grants and deauthorizes controller clients."""

    def __init__(
        self,
        *,
        engine: Engine,
        omada_config: OmadaRuntimeConfig | None,
        interval_seconds: float = 5.0,
        logger: logging.Logger | None = None,
    ) -> None:
        """Initialize the expiry worker.

        Args:
            engine: SQLAlchemy engine for worker sessions.
            omada_config: Selected Omada runtime config, if configured.
            interval_seconds: Poll interval.
            logger: Optional logger.
        """
        self.engine = engine
        self.omada_config = omada_config
        self.interval_seconds = interval_seconds
        self.logger = logger or logging.getLogger("captive_portal.grant_expiry")
        self._stopped = asyncio.Event()

    async def start(self) -> None:
        """Run the expiry loop until stopped."""
        while not self._stopped.is_set():
            try:
                await self.process_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception("Grant expiry worker iteration failed")
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=self.interval_seconds)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                continue

    async def stop(self) -> None:
        """Request worker shutdown."""
        self._stopped.set()

    async def process_once(self) -> int:
        """Process due active grants once.

        Returns:
            Number of grants marked expired.
        """
        due_grants = await run_db_work(self._load_due_grants)
        if not due_grants:
            return await reconcile_captive_revocations(self.engine)
        expired_ids: list[UUID] = []
        adapter = self._build_adapter()
        retained = (
            await run_db_work(read_disabled_expiry_settings, self.engine)
            if adapter is None
            else None
        )
        if retained is not None:
            await queue_retained_expiries(self.engine, retained, [grant.id for grant in due_grants])
            return await reconcile_captive_revocations(self.engine)
        pinned_expired = await reconcile_captive_revocations(self.engine)
        for grant in due_grants:
            if await self._revoke_due_grant(grant, adapter):
                expired_ids.append(grant.id)
        return pinned_expired + await run_db_work(self._mark_grants_expired, expired_ids)

    def _load_due_grants(self) -> list[_DueGrant]:
        """Load due active grant revocation fields in a short DB session."""
        with Session(self.engine) as session:
            now = datetime.now(UTC)
            statement: Any = (
                select(AccessGrant)
                .where(AccessGrant.status == GrantStatus.ACTIVE)
                .where(col(AccessGrant.end_utc) <= now)
                .where(
                    ~select(CaptiveRevokeJob.id)
                    .where(col(CaptiveRevokeJob.id) == col(AccessGrant.id))
                    .exists()
                )
            )
            grants = list(session.exec(statement).all())
            return [
                _DueGrant(
                    id=grant.id,
                    mac=grant.mac,
                    controller_grant_id=grant.controller_grant_id,
                    omada_gateway_mac=grant.omada_gateway_mac,
                    omada_ap_mac=grant.omada_ap_mac,
                    omada_vid=grant.omada_vid,
                    omada_ssid_name=grant.omada_ssid_name,
                    omada_radio_id=grant.omada_radio_id,
                )
                for grant in grants
            ]

    def _mark_grants_expired(self, grant_ids: list[UUID]) -> int:
        """Mark successfully revoked grants expired in a short DB session."""
        if not grant_ids:
            return 0
        with Session(self.engine) as session:
            statement: Any = (
                update(AccessGrant)
                .where(col(AccessGrant.id).in_(grant_ids))
                .where(col(AccessGrant.status) == GrantStatus.ACTIVE)
                .values(
                    status=GrantStatus.EXPIRED,
                    updated_utc=datetime.now(UTC),
                )
            )
            result = session.exec(statement)
            session.commit()
            return int(result.rowcount or 0)

    def _build_adapter(self) -> OmadaControllerAdapter | None:
        """Build a worker-local adapter from runtime config.

        Returns:
            Selected Omada adapter, or ``None`` when not configured.
        """
        if self.omada_config is None:
            return None
        return build_omada_adapter(self.omada_config)

    async def _revoke_due_grant(
        self,
        grant: _DueGrant,
        adapter: OmadaControllerAdapter | None,
    ) -> bool:
        """Attempt controller revocation for one due grant.

        Args:
            grant: Due active grant.
            adapter: Selected controller adapter, if any.

        Returns:
            True when the grant was marked expired.
        """
        if adapter is not None and grant.mac:
            try:
                result = await adapter.revoke(
                    mac=grant.mac,
                    grant_id=grant.controller_grant_id,
                    gateway_mac=grant.omada_gateway_mac,
                    ap_mac=grant.omada_ap_mac,
                    vid=grant.omada_vid,
                    ssid_name=grant.omada_ssid_name,
                    radio_id=grant.omada_radio_id,
                    require_confirmation=True,
                )
            except (OmadaClientError, OmadaRetryExhaustedError) as exc:
                self.logger.warning("Controller expiry revoke failed (%s)", type(exc).__name__)
                return False
            return result.get("success") is True
        return grant.controller_grant_id is None
