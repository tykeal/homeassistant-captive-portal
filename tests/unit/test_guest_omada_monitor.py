# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Deterministic checks around a committed Omada settings cutover."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, create_engine
from starlette.datastructures import State

from captive_portal.controllers.tp_omada.adapter_factory import OmadaRuntimeConfig
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.omada_guest_status import OmadaGuestStatus
from captive_portal.persistence.database import init_db
from captive_portal.persistence.omada_reload_repository import (
    read_settings,
    read_settings_metadata,
    save_settings,
)


@pytest.mark.asyncio
async def test_cancelled_drain_keeps_database_worker_owned(tmp_path: Path) -> None:
    """A cancelled shutdown drain cannot lose a still-running SQLite worker."""
    from captive_portal.services.guest_omada_monitor import GuestOmadaMonitor

    engine = create_engine(f"sqlite:///{tmp_path / 'cancelled-drain.sqlite'}")
    monitor = GuestOmadaMonitor(engine, publish=False)
    release = Event()

    def database_read() -> int:
        """Complete a real database operation once the test releases the worker."""
        assert release.wait(3)
        with engine.connect() as conn:
            return int(conn.exec_driver_sql("SELECT 1").scalar_one())

    worker = monitor._submit_db(database_read)
    monitor.begin_shutdown()
    drain = asyncio.create_task(monitor.drain_database())
    try:
        await asyncio.sleep(0)
        drain.cancel()
        await asyncio.sleep(0)
        assert not worker.cancelled()
        assert not drain.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(drain, 2)
        engine.dispose()
    assert worker.result() == 1


@pytest.mark.asyncio
async def test_old_check_cannot_install_after_two_saves(tmp_path: Path) -> None:
    """A late probe cannot install an obsolete settings revision."""
    from captive_portal.services.guest_omada_monitor import GuestOmadaMonitor

    engine = create_engine(f"sqlite:///{tmp_path / 'monitor.sqlite'}")
    init_db(engine)
    started, release = asyncio.Event(), asyncio.Event()

    async def check(config: OmadaConfig) -> OmadaRuntimeConfig:
        """Hold the first read until later input is committed."""
        if config.settings_revision == 1:
            started.set()
            await release.wait()
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake login accepted",
            base_url=config.controller_url,
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    def save(name: str) -> None:
        """Commit a settings revision over a separate connection."""

        def update(config: OmadaConfig) -> bool:
            """Set test controller and enable it."""
            config.intent = "enabled"
            config.controller_url = f"https://{name}.example.test"
            return True

        with Session(engine) as session:
            assert save_settings(session, update) is not None

    monitor = GuestOmadaMonitor(engine, publish=True, check=check)
    try:
        save("a")
        old = asyncio.create_task(monitor.poll())
        try:
            await asyncio.wait_for(started.wait(), 2)
            save("b")
            save("c")
        finally:
            release.set()
            await old
        assert monitor.snapshot is None
        await monitor.poll()
        assert monitor.snapshot is not None
        assert monitor.snapshot.revision == 3
        assert monitor.snapshot.runtime.base_url == "https://c.example.test"
        _, report = read_settings(engine)
        assert report is not None and report.settings_revision == 3
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_stable_save_converges_behind_full_budget_old_cycle(tmp_path: Path) -> None:
    """Include observation, checks and publication in the cutoff after a stable save."""
    from captive_portal.services import guest_omada_monitor as module

    elapsed = 0.0
    old_started = asyncio.Event()
    complete_old = asyncio.Event()
    sampled: list[int] = []
    engine = create_engine(f"sqlite:///{tmp_path / 'timing.sqlite'}")
    init_db(engine)

    class TimedMonitor(module.GuestOmadaMonitor):
        """Charge controlled time for each real offloaded SQLite operation."""

        async def _db[**P, T](self, call: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
            """Model the observation and publication budgets without sleeping."""
            nonlocal elapsed
            elapsed += 2
            return await super()._db(call, *args, **kwargs)

    async def probe(config: OmadaConfig) -> OmadaRuntimeConfig:
        """Spend the full network allocation even if another save occurred."""
        nonlocal elapsed
        sampled.append(config.settings_revision)
        if config.settings_revision == 1:
            old_started.set()
            await complete_old.wait()
        elapsed += 8
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake login accepted",
            base_url=config.controller_url,
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    def enable(config: OmadaConfig) -> bool:
        """Accept each identical save as a distinct revision."""
        config.intent = "enabled"
        return True

    monitor = TimedMonitor(engine, publish=True, check=probe, monotonic=lambda: elapsed)
    try:
        with Session(engine) as session:
            assert save_settings(session, enable) is not None
        old = asyncio.create_task(monitor.poll())
        try:
            await asyncio.wait_for(old_started.wait(), 2)
            saved_at = elapsed
            with Session(engine) as session:
                for _ in range(2):
                    assert save_settings(session, enable) is not None
        finally:
            complete_old.set()
            await old
        assert monitor.snapshot is None
        assert read_settings(engine)[1] is None
        elapsed += 2
        await monitor.poll()
        assert elapsed - saved_at == 24
        assert sampled == [1, 3]
        assert monitor.snapshot is not None and monitor.snapshot.revision == 3
        _, report = read_settings(engine)
        assert report is not None and report.settings_revision == 3
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("publish", [False, True])
@pytest.mark.parametrize("unexpected_failure", [False, True])
async def test_checked_runtime_freshness_and_same_revision_fallback(
    tmp_path: Path, publish: bool, unexpected_failure: bool
) -> None:
    """Recheck without traffic, rotate on fallback, and reject expired snapshots."""
    from captive_portal.services.guest_omada_monitor import GuestOmadaMonitor

    engine = create_engine(f"sqlite:///{tmp_path / 'freshness.sqlite'}")
    init_db(engine)
    elapsed = 0.0
    available = True
    preferred = True
    calls = 0

    async def check(config: OmadaConfig) -> OmadaRuntimeConfig | None:
        """Return the effective backend at the controlled sampling time."""
        nonlocal calls
        calls += 1
        if not available:
            if unexpected_failure:
                raise RuntimeError("private controller details")
            return None
        return OmadaRuntimeConfig(
            selected_backend="openapi" if preferred else "legacy",
            selection_reason="fake check accepted",
            base_url=config.controller_url,
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    monitor = GuestOmadaMonitor(engine, publish=publish, check=check, monotonic=lambda: elapsed)
    try:
        assert read_settings_metadata(engine)[0].settings_revision == 0
        with Session(engine) as session:
            session.add(OmadaConfig(intent="enabled", settings_revision=1))
            session.commit()
        await monitor.poll()
        first = await monitor.admit()
        assert first is not None
        await monitor.poll()
        assert calls == 1

        elapsed = 2
        await monitor.poll()
        healthy = await monitor.admit()
        assert healthy is not None and healthy.runtime is first.runtime
        assert healthy.generation == first.generation

        preferred = False
        elapsed = 4
        await monitor.poll()
        fallback = await monitor.admit()
        assert fallback is not None
        assert fallback.runtime.selected_backend == "legacy"
        assert fallback.generation != first.generation
        assert fallback.revision == first.revision

        elapsed = 19
        assert await monitor.admit() is None
        available = False
        await monitor.poll()
        assert monitor.snapshot is None
        if publish:
            _, report = read_settings(engine)
            assert report is not None and report.state == "unavailable"
        available = preferred = True
        elapsed = 21
        await monitor.poll()
        recovered = await monitor.admit()
        assert recovered is not None and recovered.runtime.selected_backend == "openapi"
        assert recovered.generation not in (fallback.generation, first.generation)

        if publish:
            with Session(engine) as session:
                replaced = session.get(OmadaGuestStatus, 1)
                assert replaced is not None
                replaced.runtime_generation = "replaced"
                session.commit()
            assert await monitor.admit() is None
        with Session(engine) as session:
            config = session.get(OmadaConfig, 1)
            assert config is not None
            config.intent = "disabled"
            config.settings_revision += 1
            session.commit()
        assert await monitor.admit() is None
        await monitor.poll()
        assert calls == 5
        assert monitor.snapshot is None
        if publish:
            _, report = read_settings(engine)
            assert report is not None and report.state == "disabled"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_admission_fails_closed_when_revision_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unavailable database cannot grant authorization from retained evidence."""
    from captive_portal.services import guest_omada_monitor

    def broken_read(_engine: object) -> tuple[OmadaConfig, None]:
        """Model SQLite becoming unavailable."""
        raise OperationalError("SELECT", {}, RuntimeError("test read error"))

    engine = create_engine(f"sqlite:///{tmp_path / 'read-error.sqlite'}")
    try:
        monitor = guest_omada_monitor.GuestOmadaMonitor(engine, publish=True)
        monkeypatch.setattr(guest_omada_monitor, "read_settings_metadata", broken_read)
        assert await monitor.admit() is None
        monkeypatch.setattr(guest_omada_monitor, "read_settings", broken_read)
        await monitor.poll()
        assert monitor.snapshot is None
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_cancelled_network_result_is_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel the check during shutdown and discard even a late successful result."""
    from captive_portal.services import guest_omada_monitor

    started, cancelled = asyncio.Event(), asyncio.Event()

    async def accept_after_cancellation(config: OmadaConfig) -> OmadaRuntimeConfig:
        """Simulate a transport completing successfully while cancellation arrives."""
        try:
            started.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake late result",
            base_url=config.controller_url,
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    engine = create_engine(f"sqlite:///{tmp_path / 'cancelled.sqlite'}")
    try:
        init_db(engine)
        with Session(engine) as session:
            session.add(OmadaConfig(intent="enabled", settings_revision=1))
            session.commit()
        monkeypatch.setattr(
            guest_omada_monitor, "build_checked_omada_config", accept_after_cancellation
        )
        state = State()
        async with guest_omada_monitor.supervise_captive_omada(state, engine, publish=True):
            await asyncio.wait_for(started.wait(), 2)
        assert cancelled.is_set()
        assert state.captive_omada.snapshot is None
        assert read_settings(engine)[1] is None
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_timed_out_database_wait_remains_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep responsibility for the SQLite operation even after the caller times out."""
    from captive_portal.services import guest_omada_monitor

    release, finished = Event(), Event()
    wait = asyncio.wait

    async def expire(
        futures: tuple[asyncio.Future[object], ...], *, timeout: float
    ) -> tuple[set[asyncio.Future[object]], set[asyncio.Future[object]]]:
        """Expire the monitor's DB wait before the held read can return."""
        assert timeout == 2
        return await wait(futures, timeout=0)

    def blocked_read(_engine: object) -> tuple[OmadaConfig, None]:
        """Hold the DB worker beyond the wait budget."""
        try:
            assert release.wait(timeout=5)
            return OmadaConfig(), None
        finally:
            finished.set()

    engine = create_engine(f"sqlite:///{tmp_path / 'timeout.sqlite'}")
    monitor = guest_omada_monitor.GuestOmadaMonitor(engine, publish=False)
    try:
        monkeypatch.setattr(guest_omada_monitor, "read_settings", blocked_read)
        monkeypatch.setattr(asyncio, "wait", expire)
        await monitor.poll()
        assert not finished.is_set()
        assert monitor.snapshot is None
    finally:
        monitor.begin_shutdown()
        release.set()
        await monitor.drain_database()
        engine.dispose()
    assert finished.is_set()
