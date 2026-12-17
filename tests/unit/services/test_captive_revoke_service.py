# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify that expiry shutdown drains in-flight offloaded SQLite operations."""

import asyncio
from datetime import datetime
from threading import Event
from uuid import UUID, uuid4

import pytest
from sqlalchemy.engine import Engine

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
