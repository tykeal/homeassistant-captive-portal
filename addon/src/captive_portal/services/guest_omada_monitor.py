# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Listener-local checked runtime, synchronized through saved SQLite revisions."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from contextvars import copy_context
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any
from uuid import uuid4

from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import State

from captive_portal.config.omada_config import build_checked_omada_config
from captive_portal.controllers.tp_omada.adapter_factory import OmadaRuntimeConfig
from captive_portal.models.access_grant import AccessGrant
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.omada_guest_status import OmadaGuestStatus
from captive_portal.persistence.omada_reload_repository import (
    FRESHNESS,
    guest_display_state,
    publish_guest_status,
    read_settings,
    read_settings_metadata,
)
from captive_portal.services.captive_attempt_service import CaptiveAttemptService
from captive_portal.services.voucher_write_queue import (
    VoucherWriteQueue,
    discard_cancelled_reservation,
)

logger = logging.getLogger("captive_portal.omada.checked")
DB_BUDGET_SECONDS = 2


@dataclass(frozen=True)
class CheckedRuntime:
    """Request-local evidence for the effective backend and checked revision."""

    revision: int
    generation: str
    runtime: OmadaRuntimeConfig
    expires_monotonic: float


class GuestOmadaMonitor:
    """Refresh checked evidence independently of administrative controller state."""

    def __init__(
        self,
        engine: Engine,
        *,
        publish: bool,
        check: Callable[[OmadaConfig], Awaitable[OmadaRuntimeConfig | None]] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Bind one app's database, optional guest publication, and supported checker."""
        self.engine = engine
        self.publish = publish
        self._check = check or build_checked_omada_config
        self._monotonic = monotonic
        self._next_check = 0.0
        self._confirmed_generation: str | None = None
        self._invalidation = 0
        self._stopping = False
        self._pending_db: set[asyncio.Future[Any]] = set()
        self.captive_writer = asyncio.Lock()
        attempts = CaptiveAttemptService(engine)
        self.voucher_reservations = self._voucher_queue(
            attempts.reserve_voucher_batch, discard=lambda grant: attempts.release(grant.id)
        )
        self.voucher_finalizations = self._voucher_queue(attempts.finalize_voucher_batch)
        self.snapshot: CheckedRuntime | None = None

    def _voucher_queue[T](
        self,
        write: Callable[[list[T]], list[AccessGrant | Exception]],
        *,
        discard: Callable[[AccessGrant], None] | None = None,
    ) -> VoucherWriteQueue[T]:
        """Bind an operation queue to the listener's shared writer and ownership tracking."""

        def submit(requests: list[T]) -> asyncio.Future[list[AccessGrant | Exception]]:
            """Offload one batch as a listener-owned transaction."""
            return self._submit_db(write, requests)

        return VoucherWriteQueue(self.captive_writer, self._pending_db, submit, discard=discard)

    async def _db[**P, T](self, call: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """Bound the caller's wait without cancelling or losing the SQLite operation."""
        future = self._submit_db(call, *args, **kwargs)
        done, _ = await asyncio.wait((future,), timeout=DB_BUDGET_SECONDS)
        if not done:
            raise TimeoutError("Omada settings operation timed out")
        return future.result()

    def _submit_db[**P, T](
        self, call: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> asyncio.Future[T]:
        """Track the worker even if its async caller is timed out or cancelled."""
        if self._stopping:
            raise TimeoutError("Omada monitor is stopping")
        future = asyncio.get_running_loop().run_in_executor(
            None, copy_context().run, partial(call, *args, **kwargs)
        )
        self._pending_db.add(future)
        future.add_done_callback(self._db_finished)
        return future

    async def write_attempt[**P, T](
        self,
        on_cancel: Callable[[], None] | None,
        call: Callable[P, T],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Run an attempt transaction with optional cancellation notification."""
        return await self._write_attempt(on_cancel, None, call, *args, **kwargs)

    async def write_reservation[**P, T](
        self,
        discard: Callable[[T], None],
        call: Callable[P, T],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Run a reservation and discard its undispatched result on cancellation."""
        return await self._write_attempt(None, discard, call, *args, **kwargs)

    async def _write_attempt[**P, T](
        self,
        on_cancel: Callable[[], None] | None,
        discard: Callable[[T], None] | None,
        call: Callable[P, T],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Queue local writers and drain an owned transaction before releasing its slot."""
        async with self.captive_writer:
            future = self._submit_db(call, *args, **kwargs)
            # Shutdown must also wait for any follow-up DB work on a cancelled reserve.
            owned = asyncio.get_running_loop().create_future()
            self._pending_db.add(owned)
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                if on_cancel is not None:
                    on_cancel()
                while not future.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.wait((future,))
                if discard is not None:
                    await discard_cancelled_reservation(future, discard)
                raise
            finally:
                owned.set_result(None)
                self._pending_db.discard(owned)

    def _db_finished(self, future: asyncio.Future[Any]) -> None:
        """Retire completed operations and retrieve errors from abandoned waits."""
        self._pending_db.discard(future)
        if not future.cancelled():
            future.exception()

    def begin_shutdown(self) -> None:
        """Reject scheduling and admission before cancelling network and polling work."""
        self._stopping = True
        self.snapshot = None

    @property
    def stopping(self) -> bool:
        """Report whether listener-owned work can still publish results."""
        return self._stopping

    async def drain_database(self) -> None:
        """Drain SQLite operations and caller cleanup before propagating cancellation."""
        draining = asyncio.gather(*self._pending_db, return_exceptions=True)
        interrupted = False
        while not draining.done():
            try:
                await asyncio.shield(draining)
            except asyncio.CancelledError:
                interrupted = True
        if interrupted:
            raise asyncio.CancelledError

    async def run(self) -> None:
        """Poll independently of guest traffic until the owning lifespan cancels."""
        while not self._stopping:
            await self.poll()
            remaining = self._next_check - self._monotonic()
            await asyncio.sleep(max(0, min(2, remaining)))

    async def read_current_settings(self) -> tuple[OmadaConfig, OmadaGuestStatus | None]:
        """Read a coherent settings snapshot with listener-owned database work."""
        return await self._db(read_settings, self.engine)

    async def poll(self) -> None:
        """Check the latest revision and install only a report that survives cutover."""
        epoch = self._invalidation
        try:
            config, prior = await self._db(read_settings, self.engine)
            if epoch != self._invalidation:
                return
            current = self.snapshot
            start = self._monotonic()
            if self._same_revision(current, config.settings_revision, start):
                if start < self._next_check:
                    return
            else:
                self.snapshot = None
            if (
                config.intent != "enabled"
                and prior is not None
                and prior.settings_revision == config.settings_revision
                and prior.state == self._check_state(config, None)
            ):
                self._next_check = start + 2
                return
            await self._refresh(config, prior)
        except (SQLAlchemyError, TimeoutError, ValueError):
            if epoch == self._invalidation:
                self._forget_snapshot()
            logger.warning("Could not refresh checked Omada settings")

    async def _refresh(self, config: OmadaConfig, prior: OmadaGuestStatus | None) -> None:
        """Publish matching guest evidence or check the local ingress revision."""
        epoch = self._invalidation
        try:
            runtime = await self._check(config) if config.intent == "enabled" else None
        except Exception as exc:  # noqa: BLE001 - isolate the external check from the watcher
            # A broken controller reply must not kill the watcher. Cancellation
            # still propagates, and no controller response content is logged.
            logger.warning("Omada runtime check failed (%s)", type(exc).__name__)
            runtime = None
        if self._stopping or epoch != self._invalidation:
            return
        checked = self._monotonic()
        self._next_check = checked + 2
        observed_utc = datetime.now(UTC)
        state = self._check_state(config, runtime)
        previous = self.snapshot
        token = self._generation(previous, runtime, config.settings_revision, checked)
        if state != "applied" or previous is None or token != previous.generation:
            self.snapshot = None

        report = OmadaGuestStatus(
            settings_revision=config.settings_revision,
            runtime_generation=token,
            state=state,
            last_checked_utc=observed_utc if runtime is not None else None,
        )
        accepted = await self._still_current(report, prior)
        if self._stopping or epoch != self._invalidation:
            return
        if not accepted:
            self._forget_snapshot()
            return
        if runtime is not None:
            pinned = (
                previous.runtime
                if previous is not None and token == previous.generation
                else runtime
            )
            self.snapshot = CheckedRuntime(
                config.settings_revision, token, pinned, checked + FRESHNESS.total_seconds()
            )

    async def _still_current(
        self, report: OmadaGuestStatus, prior: OmadaGuestStatus | None
    ) -> bool:
        """Fence publication or local installation against the committed settings."""
        if self.publish:
            epoch = self._invalidation
            deadline = self._monotonic() + DB_BUDGET_SECONDS
            return await self._db(
                publish_guest_status,
                self.engine,
                report,
                expected_token=prior.runtime_generation if prior is not None else None,
                can_publish=lambda: (
                    not self._stopping
                    and epoch == self._invalidation
                    and self._monotonic() <= deadline
                ),
            )
        config, _ = await self._db(read_settings, self.engine)
        return config.settings_revision == report.settings_revision

    async def admit(self) -> CheckedRuntime | None:
        """Pin a fresh checked runtime matching independent committed evidence."""
        runtime, _ = await self.admission()
        return runtime

    async def admission(self) -> tuple[CheckedRuntime | None, str]:
        """Return local evidence and a truthful retry state for the captive form."""
        try:
            config, report = await self._db(read_settings_metadata, self.engine)
        except (SQLAlchemyError, TimeoutError, ValueError):
            self._forget_snapshot()
            return None, "unavailable"
        state = guest_display_state(config, report, datetime.now(UTC))
        current = self.snapshot
        if current is None or not self._same_revision(
            current, config.settings_revision, self._monotonic()
        ):
            return None, state
        if self.publish and (
            report is None
            or report.runtime_generation != current.generation
            or state not in {"applied", "confirmed"}
        ):
            return None, state
        return current, state

    def is_current(self, runtime: CheckedRuntime) -> bool:
        """Check the local generation without consulting stale administrative state."""
        current = self.snapshot
        return (
            current is not None
            and current.generation == runtime.generation
            and self._same_revision(current, runtime.revision, self._monotonic())
        )

    def local_runtime(self) -> CheckedRuntime | None:
        """Return a locally fresh candidate; reservation must still read committed evidence."""
        snapshot = self.snapshot
        return snapshot if snapshot is not None and self.is_current(snapshot) else None

    def needs_confirmation(self, runtime: CheckedRuntime) -> bool:
        """Check evidence only once per continuously healthy runtime generation."""
        return self._confirmed_generation != runtime.generation and self.is_current(runtime)

    def record_confirmed_generation(self, runtime: CheckedRuntime) -> None:
        """Remember only a generation whose positive evidence already committed."""
        self._confirmed_generation = runtime.generation

    def _forget_snapshot(self) -> None:
        """Invalidate local evidence and fence any outstanding probe result."""
        self.snapshot = None
        self._invalidation += 1
        self._next_check = self._monotonic() + 2

    async def invalidate(self, runtime: CheckedRuntime) -> None:
        """Invalidate only the generation that observed a reliably systemic failure."""
        current = self.snapshot
        if current is None or current.generation != runtime.generation:
            return
        self._forget_snapshot()
        if not self.publish:
            return
        report = OmadaGuestStatus(
            settings_revision=runtime.revision,
            runtime_generation=uuid4().hex,
            state="unavailable",
        )
        try:
            await self._db(
                publish_guest_status, self.engine, report, expected_token=runtime.generation
            )
        except (SQLAlchemyError, TimeoutError, ValueError) as exc:
            logger.warning(
                "Could not publish invalidation of the checked Omada runtime (%s)",
                type(exc).__name__,
            )

    @staticmethod
    def _same_revision(snapshot: CheckedRuntime | None, revision: int, now: float) -> bool:
        """Require both current revision and unexpired monotonic evidence."""
        return (
            snapshot is not None
            and snapshot.revision == revision
            and now < snapshot.expires_monotonic
        )

    @staticmethod
    def _check_state(config: OmadaConfig, runtime: OmadaRuntimeConfig | None) -> str:
        """Translate the non-authorizing check into a private state."""
        if config.intent == "unset":
            return "not_configured"
        if config.intent == "disabled":
            return "disabled"
        return "applied" if runtime is not None else "unavailable"

    def _generation(
        self,
        previous: CheckedRuntime | None,
        runtime: OmadaRuntimeConfig | None,
        revision: int,
        now: float,
    ) -> str:
        """Keep a healthy generation only if a fresh check uses the same backend."""
        if (
            previous is not None
            and runtime is not None
            and self._same_revision(previous, revision, now)
        ):
            old = previous.runtime
            if self._effective_backend(old) == self._effective_backend(runtime):
                return previous.generation
        return uuid4().hex

    @staticmethod
    def _effective_backend(runtime: OmadaRuntimeConfig) -> tuple[str, str, str | None]:
        """Treat changed site resolution as a replacement even for the same backend."""
        site = runtime.site_cache.site_id if runtime.site_cache is not None else None
        return runtime.selected_backend, runtime.controller_id, site


@asynccontextmanager
async def supervise_captive_omada(
    app_state: State, engine: Engine, *, publish: bool
) -> AsyncIterator[None]:
    """Start the app-local checker and stop it before its engine is disposed."""
    monitor = GuestOmadaMonitor(engine, publish=publish)
    app_state.captive_omada = monitor
    task = asyncio.create_task(monitor.run())
    try:
        yield
    finally:
        monitor.begin_shutdown()
        task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await task
        finally:
            await monitor.drain_database()
