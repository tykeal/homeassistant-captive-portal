# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify that expiry shutdown drains in-flight offloaded SQLite operations."""

import asyncio
from threading import Event

import pytest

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
