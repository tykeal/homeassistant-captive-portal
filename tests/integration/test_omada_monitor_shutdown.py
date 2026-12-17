# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Both real listener lifespans drain in-flight SQLite work on shutdown."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import import_module
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy.engine import Engine
from starlette.datastructures import State

from captive_portal.config.settings import AppSettings
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.omada_guest_status import OmadaGuestStatus
from captive_portal.services import guest_omada_monitor as checker


@pytest.mark.asyncio
@pytest.mark.parametrize("guest", [False, True])
async def test_shutdown_drains_a_running_sqlite_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guest: bool
) -> None:
    """Cancel the watcher while a worker owns a real SQLite connection."""
    module = import_module("captive_portal.guest_app" if guest else "captive_portal.app")
    loop = asyncio.get_running_loop()
    entered, worker_finished, watcher_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = Event()
    disposed: list[Engine] = []
    supervisor_exited = False
    real_run = checker.GuestOmadaMonitor.run

    def blocked_read(engine: Engine) -> tuple[OmadaConfig, OmadaGuestStatus | None]:
        """Hold a connection until the test has observed watcher cancellation."""
        try:
            with engine.connect() as conn:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(timeout=5)
                conn.exec_driver_sql("SELECT 1")
            return OmadaConfig(), None
        finally:
            loop.call_soon_threadsafe(worker_finished.set)

    async def observe_watcher(monitor: checker.GuestOmadaMonitor) -> None:
        """Signal when cancellation of the polling task is complete."""
        try:
            await real_run(monitor)
        finally:
            task = asyncio.current_task()
            assert task is not None
            task.add_done_callback(lambda _: watcher_done.set())

    @asynccontextmanager
    async def observe_supervisor(
        state: State, engine: Engine, *, publish: bool
    ) -> AsyncIterator[None]:
        """Observe the handoff from monitor teardown to engine disposal."""
        nonlocal supervisor_exited
        async with checker.supervise_captive_omada(state, engine, publish=publish):
            yield
        supervisor_exited = True

    def record_disposal(engine: Engine) -> None:
        """Record premature disposal without closing a live SQLite connection."""
        disposed.append(engine)
        if worker_finished.is_set():
            engine.dispose()

    monkeypatch.setattr(checker, "read_settings", blocked_read)
    monkeypatch.setattr(checker.GuestOmadaMonitor, "run", observe_watcher)
    monkeypatch.setattr(module, "supervise_captive_omada", observe_supervisor)
    monkeypatch.setattr(module, "dispose_engine", record_disposal)
    factory = module.create_guest_app if guest else module.create_app
    listener = factory(AppSettings(db_path=str(tmp_path / "shutdown.sqlite")))
    lifespan = listener.router.lifespan_context(listener)
    await lifespan.__aenter__()
    engine = listener.state.db_engine
    closing = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
        await asyncio.wait_for(watcher_done.wait(), 3)
        assert not supervisor_exited
        assert not disposed
        assert await listener.state.captive_omada.admit() is None
    finally:
        release.set()
        await asyncio.wait_for(worker_finished.wait(), 3)
        if closing is None:
            await lifespan.__aexit__(None, None, None)
        else:
            await asyncio.wait_for(closing, 3)
        engine.dispose()
    assert disposed == [engine]
