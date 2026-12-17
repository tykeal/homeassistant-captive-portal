# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Coalesce contended captive voucher writes without sharing controller I/O."""

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from captive_portal.models.access_grant import AccessGrant
from captive_portal.persistence.database import run_db_work

logger = logging.getLogger("captive_portal.omada.checked")
_BATCH_LIMIT = 16


@dataclass(slots=True)
class _QueuedWrite[T]:
    """Track a write and its caller's ownership through durable cleanup."""

    request: T
    result: asyncio.Future[AccessGrant]
    owned: asyncio.Future[None]
    started: bool = False


class VoucherWriteQueue[T]:
    """Share commits only among callers already waiting for the listener's writer."""

    def __init__(
        self,
        writer: asyncio.Lock,
        pending: set[asyncio.Future[Any]],
        submit: Callable[[list[T]], asyncio.Future[list[AccessGrant | Exception]]],
        *,
        discard: Callable[[AccessGrant], None] | None = None,
    ) -> None:
        """Bind the listener's writer, worker tracking, and reservation storage."""
        self._writer = writer
        self._pending = pending
        self._submit = submit
        self._discard = discard
        self._queue: deque[_QueuedWrite[T]] = deque()
        self._worker: asyncio.Task[None] | None = None

    async def write(
        self, request: T, *, on_cancel: Callable[[], None] | None = None
    ) -> AccessGrant:
        """Await a durable write, retaining its ownership after request cancellation."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[AccessGrant] = loop.create_future()
        owned: asyncio.Future[None] = loop.create_future()
        job = _QueuedWrite(request, result, owned)
        self._pending.add(owned)
        self._queue.append(job)
        if self._worker is None:
            self._worker = loop.create_task(self._flush())
            self._worker.add_done_callback(self._worker_done)
        try:
            return await asyncio.shield(result)
        except asyncio.CancelledError:
            if on_cancel is not None:
                on_cancel()
            if not job.started and not result.done():
                result.cancel()
            else:
                await _drain(result)
                if self._discard is not None:
                    await discard_cancelled_reservation(result, self._discard)
                else:
                    result.exception()
            raise
        finally:
            owned.set_result(None)
            self._pending.discard(owned)

    def _worker_done(self, worker: asyncio.Task[None]) -> None:
        """Settle queued callers even if cancellation stopped the worker before its first turn."""
        if self._worker is worker:
            self._retire_worker()
        if not worker.cancelled():
            worker.result()

    def _retire_worker(self) -> None:
        """Reject jobs the worker did not start and allow a fresh worker."""
        while self._queue:
            job = self._queue.popleft()
            if not job.result.done():
                job.result.set_exception(TimeoutError("Voucher write worker stopped"))
        self._worker = None

    async def _flush(self) -> None:
        """Drain bounded groups, keeping the writer slot through any cancelled cleanup."""
        try:
            while self._queue:
                async with self._writer:
                    batch = [
                        self._queue.popleft() for _ in range(min(_BATCH_LIMIT, len(self._queue)))
                    ]
                    await self._write_batch(batch)
        finally:
            self._retire_worker()

    async def _write_batch(self, batch: list[_QueuedWrite[T]]) -> None:
        """Settle every caller, even if the worker is cancelled during the commit."""
        active = [job for job in batch if not job.result.cancelled()]
        if not active:
            return
        for job in active:
            job.started = True
        interrupted = False
        try:
            transaction = self._submit([job.request for job in active])
            interrupted = await _drain(transaction)
            results = transaction.result()
        except Exception as exc:  # noqa: BLE001 - settle every started caller
            results = [exc] * len(active)
        for job, result in zip(active, results, strict=True):
            if isinstance(result, Exception):
                job.result.set_exception(result)
            else:
                job.result.set_result(result)
        if await _drain(*(job.owned for job in active)) or interrupted:
            raise asyncio.CancelledError


async def discard_cancelled_reservation[T](
    future: asyncio.Future[T], discard: Callable[[T], None]
) -> None:
    """Release a committed reservation known not to have dispatched."""
    if future.cancelled() or future.exception() is not None:
        return
    try:
        await run_db_work(discard, future.result())
    except (SQLAlchemyError, TimeoutError) as exc:
        logger.warning("Could not discard cancelled reservation (%s)", type(exc).__name__)


async def _drain(*futures: asyncio.Future[Any]) -> bool:
    """Wait for owned work without cancelling it and report any interrupted wait."""
    interrupted = False
    pending = set(futures)
    while pending:
        try:
            _, pending = await asyncio.wait(pending)
        except asyncio.CancelledError:
            interrupted = True
    return interrupted
