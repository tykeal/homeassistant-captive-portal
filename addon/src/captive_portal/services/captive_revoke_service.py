# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Reconcile abandoned controller writes using pinned, durable device ownership."""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from cryptography.fernet import InvalidToken
from sqlalchemy.engine import Engine
from sqlmodel import Session

from captive_portal.config import omada_config
from captive_portal.controllers.tp_omada.base_client import OmadaClientError
from captive_portal.controllers.tp_omada.dependencies import build_omada_adapter
from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.models.omada_config import OmadaConfig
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
_MAX_PARALLEL_REVOKES = 8


async def run_revocation_db[**P, T](
    call: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """Keep the caller responsible for the worker until its DB connection is returned."""
    task = asyncio.create_task(asyncio.to_thread(call, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.wait((task,))
            except asyncio.CancelledError:
                continue
        if not task.cancelled():
            task.exception()
        raise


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
    """Run one bounded wave; one slow backend must not serialize the entire queue."""
    jobs = await run_revocation_db(
        due_job_ids, engine, datetime.now(UTC), limit=_MAX_PARALLEL_REVOKES
    )
    async with asyncio.TaskGroup() as wave:
        tasks = [wave.create_task(try_captive_revocation(engine, job_id)) for job_id in jobs]
    return sum(task.result()[1] for task in tasks)


async def try_captive_revocation(engine: Engine, job_id: UUID) -> tuple[bool, int]:
    """Run one fenced job and return its confirmed outcome and expired grant count."""
    job = await run_revocation_db(claim_job, engine, job_id, datetime.now(UTC))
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
    expired = await run_revocation_db(
        finish_job, engine, job, confirmed=confirmed, now=datetime.now(UTC)
    )
    return confirmed and expired is not None, expired or 0


async def revoke_retained_grant(engine: Engine, grant_id: UUID) -> tuple[bool | None, int]:
    """Revoke pinned access; use the pre-disable snapshot for grants without a pin."""
    now = datetime.now(UTC)
    status = await run_revocation_db(request_revocation, engine, grant_id, now)
    if status == "missing":
        config = await run_revocation_db(read_disabled_expiry_settings, engine)
        if config is None:
            return None, 0
        target = await _retained_target(config)
        if target is None:
            return False, 0
        grant = await run_revocation_db(_load_grant, engine, grant_id)
        if grant is None:
            return False, 0
        fallback = _fallback_job(grant, target, now)
        if fallback is None:
            return False, 0
        status = await run_revocation_db(
            request_revocation, engine, grant.id, now, fallback=fallback
        )
        if status == "missing":
            return False, 0
    if status == "confirmed":
        return True, 0
    return await try_captive_revocation(engine, grant_id)


async def queue_retained_expiries(engine: Engine, config: OmadaConfig, ids: list[UUID]) -> None:
    """Prepare a bounded batch with one retained-settings check and no revoke I/O."""
    target = await _retained_target(config)
    if target is not None:
        batch = ids[:_MAX_PARALLEL_REVOKES]
        await run_revocation_db(_enqueue_expiries, engine, target, batch, datetime.now(UTC))


async def _retained_target(config: OmadaConfig) -> CaptiveRevokeTarget | None:
    """Resolve the retained backend and site once, within the normal operation budget."""
    try:
        async with asyncio.timeout(REVOKE_SECONDS):
            runtime = await omada_config.build_omada_config(config, logger)
    except (TimeoutError, OmadaClientError, ValueError, OSError, InvalidToken) as exc:
        logger.warning("Retained Omada expiry check did not complete (%s)", type(exc).__name__)
        return None
    if runtime is None:
        return None
    return CaptiveRevokeTarget(
        backend=runtime.selected_backend,
        base_url=runtime.base_url,
        controller_id=runtime.controller_id,
        site_name=runtime.site_name,
        openapi_site_id=runtime.site_cache.site_id if runtime.site_cache is not None else None,
        verify_ssl=runtime.verify_ssl,
    ).with_credentials(config)


def _fallback_job(
    grant: AccessGrant, target: CaptiveRevokeTarget, now: datetime
) -> CaptiveRevokeJob | None:
    """Attach the grant's recorded metadata without guessing a historical target."""
    try:
        mac = validate_mac_address(grant.mac)
    except ValueError:
        return None
    pinned = target.model_copy(
        update={
            "gateway_mac": grant.omada_gateway_mac,
            "ap_mac": grant.omada_ap_mac,
            "vid": grant.omada_vid,
            "ssid_name": grant.omada_ssid_name,
            "radio_id": grant.omada_radio_id,
        }
    )
    return CaptiveRevokeJob(
        id=grant.id, mac=mac, target_json=pinned.model_dump_json(), due_utc=now, expiry=True
    )


def _enqueue_expiries(
    engine: Engine, target: CaptiveRevokeTarget, ids: list[UUID], now: datetime
) -> None:
    """Insert only still-due unpinned grants and commit the batch together."""
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        for grant_id in ids:
            grant = session.get(AccessGrant, grant_id)
            if (
                grant is None
                or grant.status != GrantStatus.ACTIVE
                or grant.end_utc.replace(tzinfo=UTC) > now
                or session.get(CaptiveRevokeJob, grant_id) is not None
            ):
                continue
            job = _fallback_job(grant, target, now)
            if job is not None:
                session.add(job)
        session.commit()


def _load_grant(engine: Engine, grant_id: UUID) -> AccessGrant | None:
    """Return a detached snapshot without sharing the request session across threads."""
    with Session(engine) as session:
        return session.get(AccessGrant, grant_id)
