# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Reconcile abandoned controller writes using pinned, durable device ownership."""

import asyncio
import logging
from datetime import UTC, datetime
from uuid import UUID

from cryptography.fernet import InvalidToken
from sqlalchemy.engine import Engine
from sqlmodel import Session

from captive_portal.config import omada_config
from captive_portal.controllers.tp_omada.base_client import OmadaClientError
from captive_portal.controllers.tp_omada.dependencies import build_omada_adapter
from captive_portal.models.access_grant import AccessGrant
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.persistence.captive_revoke_repository import (
    REVOKE_SECONDS,
    claim_job,
    due_job_ids,
    finish_job,
    request_revocation,
)
from captive_portal.persistence.omada_reload_repository import read_disabled_expiry_settings
from captive_portal.services.captive_revoke_target import CaptiveRevokeTarget
from captive_portal.utils.network_utils import validate_mac_address

logger = logging.getLogger("captive_portal.grant_expiry")


async def _revoke(job: CaptiveRevokeJob) -> bool:
    """Wait for a positive reply from the original controller and backend."""
    target = CaptiveRevokeTarget.model_validate_json(job.target_json)
    adapter = build_omada_adapter(target.runtime())
    assert adapter is not None
    assert job.claim_until is not None
    remaining = (job.claim_until.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds()
    if remaining <= 0:
        raise TimeoutError
    async with asyncio.timeout(min(REVOKE_SECONDS, remaining)):
        response = await adapter.revoke(
            mac=job.mac,
            gateway_mac=target.gateway_mac,
            ap_mac=target.ap_mac,
            vid=target.vid,
            ssid_name=target.ssid_name,
            radio_id=target.radio_id,
            require_confirmation=True,
        )
    return response.get("success") is True


async def reconcile_captive_revocations(engine: Engine) -> int:
    """Retry due work without keeping a SQLite transaction open during network I/O."""
    expired = 0
    for job_id in due_job_ids(engine, datetime.now(UTC)):
        _, count = await try_captive_revocation(engine, job_id)
        expired += count
    return expired


async def try_captive_revocation(engine: Engine, job_id: UUID) -> tuple[bool, int]:
    """Run one fenced job and return its confirmed outcome and expired grant count."""
    job = claim_job(engine, job_id, datetime.now(UTC))
    if job is None:
        return False, 0
    try:
        confirmed = await _revoke(job)
    except TimeoutError:
        # Retain this claim until its operation lease has elapsed.
        return False, 0
    except (OmadaClientError, ValueError, OSError, InvalidToken) as exc:
        logger.warning("Captive cleanup revoke did not complete (%s)", type(exc).__name__)
        confirmed = False
    expired = finish_job(engine, job, confirmed=confirmed, now=datetime.now(UTC))
    return confirmed and expired is not None, expired or 0


async def revoke_retained_grant(engine: Engine, grant_id: UUID) -> tuple[bool | None, int]:
    """Revoke pinned access; use the pre-disable snapshot for grants without a pin."""
    now = datetime.now(UTC)
    status = request_revocation(engine, grant_id, now)
    if status == "missing":
        config = read_disabled_expiry_settings(engine)
        if config is None:
            return None, 0
        runtime = await omada_config.build_omada_config(config, logger)
        if runtime is None:
            return False, 0
        with Session(engine) as session:
            grant = session.get(AccessGrant, grant_id)
        if grant is None:
            return False, 0
        try:
            mac = validate_mac_address(grant.mac)
        except ValueError:
            return False, 0
        target = CaptiveRevokeTarget(
            backend=runtime.selected_backend,
            base_url=runtime.base_url,
            controller_id=runtime.controller_id,
            site_name=runtime.site_name,
            openapi_site_id=runtime.site_cache.site_id if runtime.site_cache is not None else None,
            verify_ssl=runtime.verify_ssl,
            gateway_mac=grant.omada_gateway_mac,
            ap_mac=grant.omada_ap_mac,
            vid=grant.omada_vid,
            ssid_name=grant.omada_ssid_name,
            radio_id=grant.omada_radio_id,
        ).with_credentials(config)
        fallback = CaptiveRevokeJob(
            id=grant.id,
            mac=mac,
            target_json=target.model_dump_json(),
            due_utc=now,
            expiry=True,
        )
        status = request_revocation(engine, grant.id, now, fallback=fallback)
        if status == "missing":
            return False, 0
    if status == "confirmed":
        return True, 0
    return await try_captive_revocation(engine, grant_id)
