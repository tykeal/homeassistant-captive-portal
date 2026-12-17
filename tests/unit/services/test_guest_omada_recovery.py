# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify that late checks cannot recover a runtime invalidated by a real failure."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, create_engine

from captive_portal.controllers.tp_omada.adapter_factory import OmadaRuntimeConfig
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.omada_guest_status import OmadaGuestStatus
from captive_portal.persistence import omada_reload_repository as repository
from captive_portal.persistence.database import init_db
from captive_portal.persistence.omada_reload_repository import (
    confirm_guest_access,
    publish_guest_status,
    read_settings,
)
from captive_portal.services import guest_omada_monitor as module


@pytest.mark.asyncio
@pytest.mark.parametrize("with_cancel_callback", [False, True])
async def test_monitor_owns_cancelled_attempt_transactions(
    tmp_path: Path, with_cancel_callback: bool
) -> None:
    """Shutdown drains request writes even when their request task is cancelled."""
    entered, draining = asyncio.Event(), asyncio.Event()
    release, cancelled = Event(), Event()
    loop = asyncio.get_running_loop()
    engine = create_engine(f"sqlite:///{tmp_path / 'captive-shutdown.sqlite'}")
    monitor = module.GuestOmadaMonitor(engine, publish=False)

    def blocked_write() -> None:
        """Hold a SQLite connection until both shutdown and cancellation begin."""
        with engine.begin() as connection:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            connection.exec_driver_sql("SELECT 1")

    async def close() -> None:
        """Stop all admission and wait for the in-flight write's worker."""
        monitor.begin_shutdown()
        draining.set()
        await monitor.drain_database()

    writer = asyncio.create_task(
        monitor.write_attempt(cancelled.set if with_cancel_callback else None, blocked_write)
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        writer.cancel()
        closing = asyncio.create_task(close())
        await asyncio.wait_for(draining.wait(), 2)
        assert not closing.done() and not writer.done()
        assert cancelled.is_set() is with_cancel_callback
        with pytest.raises(TimeoutError):
            await monitor.write_attempt(None, lambda: None)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await writer
        await monitor.drain_database()
        engine.dispose()
    await closing


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "reserve", "discard"])
async def test_shutdown_drains_cancelled_reservation_discard(
    db_engine: Engine, failure: str | None
) -> None:
    """Keep the cleanup owned even if shutdown starts while the reserve is outstanding."""
    monitor = module.GuestOmadaMonitor(db_engine, publish=False)
    loop = asyncio.get_running_loop()
    reserving, discarding = asyncio.Event(), asyncio.Event()
    return_result, finish_discard = Event(), Event()

    def reserve() -> int:
        """Stop the worker before returning its would-be reservation."""
        loop.call_soon_threadsafe(reserving.set)
        assert return_result.wait(5)
        if failure == "reserve":
            raise TimeoutError
        return 42

    def discard(result: int) -> None:
        """Stop cancellation cleanup while shutdown waits for database ownership."""
        assert result == 42
        loop.call_soon_threadsafe(discarding.set)
        assert finish_discard.wait(5)
        if failure == "discard":
            raise TimeoutError

    writer = asyncio.create_task(monitor.write_reservation(discard, reserve))
    try:
        await asyncio.wait_for(reserving.wait(), 2)
        writer.cancel()
        monitor.begin_shutdown()
        draining = asyncio.create_task(monitor.drain_database())
        await asyncio.sleep(0)
        assert not draining.done()
        return_result.set()
        if failure != "reserve":
            await asyncio.wait_for(discarding.wait(), 2)
            assert not draining.done()
            writer.cancel()
    finally:
        return_result.set()
        finish_discard.set()
        with pytest.raises(asyncio.CancelledError):
            await writer
        await monitor.drain_database()
    await draining
    assert discarding.is_set() is (failure != "reserve")


@pytest.mark.asyncio
async def test_publication_worker_cannot_commit_after_its_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Release stalled publication after its deadline and reject its old result."""
    clock = 0.0
    loop = asyncio.get_running_loop()
    publishing, resume = asyncio.Event(), Event()
    engine = create_engine(f"sqlite:///{tmp_path / 'late.sqlite'}")
    init_db(engine)

    def stall(
        engine: Engine,
        report: OmadaGuestStatus,
        *,
        expected_token: str | None,
        can_publish: Callable[[], bool] | None = None,
    ) -> bool:
        """Stop the worker before SQLite, independently of the awaiting poll."""
        loop.call_soon_threadsafe(publishing.set)
        assert resume.wait(3)
        return publish_guest_status(
            engine, report, expected_token=expected_token, can_publish=can_publish
        )

    monkeypatch.setattr(module, "publish_guest_status", stall)
    monitor = module.GuestOmadaMonitor(engine, publish=True, monotonic=lambda: clock)
    poll = asyncio.create_task(monitor.poll())
    try:
        await asyncio.wait_for(publishing.wait(), 2)
        clock = 2.01
        resume.set()
        await poll
        assert read_settings(engine)[1] is None
        assert monitor.snapshot is None
        clock = 4.01
        await monitor.poll()
        report = read_settings(engine)[1]
        assert report is not None and report.state == "not_configured"
    finally:
        resume.set()
        await poll
        await monitor.drain_database()
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("publication_fails", [False, True])
async def test_systemic_failure_fences_inflight_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publication_fails: bool
) -> None:
    """Revoke local admission even when the status DB write fails, then rotate on recovery."""
    clock = 0.0
    hold_check = False
    started, release = asyncio.Event(), asyncio.Event()
    engine = create_engine(f"sqlite:///{tmp_path / 'recovery.sqlite'}")
    init_db(engine)
    with Session(engine) as session:
        session.add(OmadaConfig(intent="enabled", settings_revision=1))
        session.commit()

    async def probe(_config: OmadaConfig) -> OmadaRuntimeConfig:
        """Return a successfully completed old check only after invalidation."""
        if hold_check:
            started.set()
            await release.wait()
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake",
            base_url="https://controller.example.test",
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    def broken(*_args: object, **_kwargs: object) -> bool:
        """Simulate temporary SQLite unavailability at invalidation."""
        raise OperationalError("BEGIN", {}, RuntimeError("controlled failure"))

    monitor = module.GuestOmadaMonitor(engine, publish=True, check=probe, monotonic=lambda: clock)
    try:
        await monitor.poll()
        first = await monitor.admit()
        assert first is not None
        with Session(engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            assert confirm_guest_access(
                session, revision=1, generation=first.generation, now=datetime.now(UTC)
            )
            session.commit()
        clock = 2.0
        hold_check = True
        old = asyncio.create_task(monitor.poll())
        try:
            await asyncio.wait_for(started.wait(), 2)
            if publication_fails:
                monkeypatch.setattr(module, "publish_guest_status", broken)
            await monitor.invalidate(first)
            assert await monitor.admit() is None
        finally:
            release.set()
            await old
        assert monitor.snapshot is None
        _, report = read_settings(engine)
        assert isinstance(report, OmadaGuestStatus)
        if not publication_fails:
            assert report.state == "unavailable"
            assert not report.access_confirmed

        monkeypatch.setattr(module, "publish_guest_status", publish_guest_status)
        hold_check = False
        clock = 4.0
        await monitor.poll()
        recovered = await monitor.admit()
        assert recovered is not None and recovered.generation != first.generation
        await monitor.invalidate(first)
        assert await monitor.admit() is recovered
        _, report = read_settings(engine)
        assert report is not None and report.state == "applied"
        assert not report.access_confirmed
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["read", "publish", "read_failure"])
async def test_runtime_invalidation_fences_outstanding_sqlite_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    """Make sure stale reads and writes cannot reinstall an invalidated runtime."""
    clock = 0.0
    loop = asyncio.get_running_loop()
    waiting, resume = asyncio.Event(), Event()
    engine = create_engine(f"sqlite:///{tmp_path / 'race.sqlite'}")
    init_db(engine)
    with Session(engine) as session:
        session.add(OmadaConfig(intent="enabled", settings_revision=1))
        session.commit()

    async def probe(_config: OmadaConfig) -> OmadaRuntimeConfig:
        """Return the same effective backend for both checks."""
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake",
            base_url="https://controller.example.test",
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    def held_read(engine: Engine) -> tuple[OmadaConfig, OmadaGuestStatus | None]:
        """Read a coherent but now obsolete snapshot before waiting."""
        result = read_settings(engine)
        loop.call_soon_threadsafe(waiting.set)
        assert resume.wait(3)
        if phase == "read_failure":
            raise OperationalError("SELECT", {}, RuntimeError("controlled read failure"))
        return result

    def held_publish(
        engine: Engine,
        report: OmadaGuestStatus,
        *,
        expected_token: str | None,
        can_publish: Callable[[], bool] | None = None,
    ) -> bool:
        """Delay only the refresh write, not the concurrent invalidation."""
        if report.state == "applied":
            loop.call_soon_threadsafe(waiting.set)
            assert resume.wait(3)
        return publish_guest_status(
            engine, report, expected_token=expected_token, can_publish=can_publish
        )

    monitor = module.GuestOmadaMonitor(engine, publish=True, check=probe, monotonic=lambda: clock)
    await monitor.poll()
    initial = monitor.snapshot
    assert initial is not None
    if phase == "publish":
        monkeypatch.setattr(module, "publish_guest_status", held_publish)
    else:
        monkeypatch.setattr(module, "read_settings", held_read)
    clock = 2.0
    refresh = asyncio.create_task(monitor.poll())
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        await monitor.invalidate(initial)
        resume.set()
        await refresh
        report = read_settings(engine)[1]
        assert report is not None and report.state == "unavailable"
        assert report.runtime_generation != initial.generation
        assert monitor.snapshot is None
    finally:
        resume.set()
        await refresh
        await monitor.drain_database()
        engine.dispose()


@pytest.mark.asyncio
async def test_full_budget_healthy_rechecks_preserve_confirmation_until_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spend the observation, network and publication budgets without losing confirmation."""
    origin = datetime(2026, 12, 16, tzinfo=UTC)
    elapsed = 0.0
    available = True
    engine = create_engine(f"sqlite:///{tmp_path / 'renewal.sqlite'}")
    init_db(engine)
    with Session(engine) as session:
        session.add(OmadaConfig(intent="enabled", settings_revision=1))
        session.commit()

    class Clock:
        """Represent SQLite UTC and the event-loop clock with one deterministic timeline."""

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            """Return simulated UTC, optionally converted to a requested timezone."""
            current = origin + timedelta(seconds=elapsed)
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    class TimedMonitor(module.GuestOmadaMonitor):
        """Charge controlled time for each database call."""

        async def _db[**P, T](self, call: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
            """Spend observation and publication budgets before doing real SQL."""
            nonlocal elapsed
            elapsed += 2
            return await super()._db(call, *args, **kwargs)

    async def probe(_config: OmadaConfig) -> OmadaRuntimeConfig | None:
        """Use all network budgets with no guest request to trigger the probe."""
        nonlocal elapsed
        elapsed += 8
        if not available:
            return None
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake",
            base_url="https://controller.example.test",
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(repository, "datetime", Clock)
    monitor = TimedMonitor(engine, publish=True, check=probe, monotonic=lambda: elapsed)
    try:
        await monitor.poll()
        first = monitor.snapshot
        assert first is not None
        with Session(engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            assert confirm_guest_access(
                session, revision=1, generation=first.generation, now=Clock.now(UTC)
            )
            session.commit()

        for _ in range(2):
            await monitor.poll()
            renewed = monitor.snapshot
            assert renewed is not None and renewed.runtime is first.runtime
            assert renewed.generation == first.generation
            config, report = read_settings(engine)
            assert repository.guest_display_state(config, report, Clock.now(UTC)) == "confirmed"

        last_check = elapsed - 2
        elapsed = last_check + 15
        assert repository.guest_display_state(config, report, Clock.now(UTC)) == "unavailable"
        available = False
        await monitor.poll()
        assert monitor.snapshot is None
        restored = elapsed - 8 - 2
        available = True
        elapsed += 2
        await monitor.poll()
        assert elapsed - restored <= 25
        recovered = monitor.snapshot
        assert recovered is not None and recovered.generation != first.generation
        config, report = read_settings(engine)
        assert repository.guest_display_state(config, report, Clock.now(UTC)) == "applied"
    finally:
        engine.dispose()
