# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify that expiry shutdown drains in-flight offloaded SQLite operations."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import UUID, uuid4

import pytest
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from captive_portal.config import omada_config
from captive_portal.controllers.tp_omada.adapter_factory import OmadaRuntimeConfig
from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.services import captive_revoke_service
from captive_portal.services.captive_revoke_service import run_revocation_db


@pytest.mark.asyncio
async def test_cancellation_drains_revocation_worker_before_returning() -> None:
    """Cancellation of the async operation cannot abandon its blocking thread."""
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()
    finished = Event()

    def blocked_write() -> None:
        """Represent a transaction still waiting for the other listener's writer."""
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        finished.set()

    task = asyncio.create_task(run_revocation_db(blocked_write))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert finished.is_set()


@pytest.mark.asyncio
async def test_slow_target_does_not_block_the_other_jobs_in_one_bounded_wave(
    db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A healthy revoke starts while the first operation waits on its I/O budget."""
    jobs = [uuid4() for _ in range(50)]
    pending = asyncio.Event()
    healthy = asyncio.Event()
    release = asyncio.Event()
    seen: set[UUID] = set()

    def due_jobs(_engine: Engine, _now: datetime, *, limit: int = 50) -> list[UUID]:
        """Return at most the selected wave from the available backlog."""
        return jobs[:limit]

    async def revoke(_engine: Engine, job_id: UUID) -> tuple[bool, int]:
        """Hold the oldest job until the other backend confirms."""
        seen.add(job_id)
        if job_id == jobs[0]:
            pending.set()
            await release.wait()
            return False, 0
        healthy.set()
        return True, 1

    monkeypatch.setattr(captive_revoke_service, "due_job_ids", due_jobs)
    monkeypatch.setattr(captive_revoke_service, "try_captive_revocation", revoke)
    task = asyncio.create_task(captive_revoke_service.reconcile_captive_revocations(db_engine))
    try:
        await asyncio.wait_for(pending.wait(), 2)
        await asyncio.wait_for(healthy.wait(), 2)
        assert not task.done()
    finally:
        release.set()
        assert await task == 7
    assert seen == set(jobs[:8])


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False])
async def test_retained_expiry_prepares_one_bounded_wave_without_revoking(
    db_engine: Engine, monkeypatch: pytest.MonkeyPatch, available: bool
) -> None:
    """Resolve the retained backend once and let the normal worker send every revoke."""
    now = datetime.now(UTC)
    grants = [
        AccessGrant(
            id=uuid4(),
            device_id=f"device-{index}",
            mac=f"AA:BB:CC:DD:EE:{index:02X}",
            start_utc=now - timedelta(hours=2),
            end_utc=now - timedelta(hours=1),
            status=GrantStatus.ACTIVE,
        )
        for index in range(10)
    ]
    ids = [grant.id for grant in grants]
    with Session(db_engine) as session:
        session.add_all(grants)
        session.commit()
    checks = 0

    async def check(_config: OmadaConfig, _logger: logging.Logger) -> OmadaRuntimeConfig:
        """A stalled retained target cannot trigger repeated preparation checks."""
        nonlocal checks
        checks += 1
        if not available:
            raise TimeoutError
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake",
            base_url="https://controller.example.test",
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    monkeypatch.setattr(omada_config, "build_omada_config", check)
    await captive_revoke_service.queue_retained_expiries(db_engine, OmadaConfig(), ids)
    assert checks == 1
    with Session(db_engine) as session:
        jobs = session.exec(select(CaptiveRevokeJob)).all()
        assert {job.id for job in jobs} == (set(ids[:8]) if available else set())
        assert all(job.claim is None for job in jobs)
