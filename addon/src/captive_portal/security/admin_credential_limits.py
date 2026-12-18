# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Admission boundaries for administrative credential work."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import blake2b
from math import ceil
from secrets import token_bytes
from threading import Lock
from time import monotonic
from typing import Literal

type CredentialFlow = Literal["login", "rotation"]


class CredentialThrottled(Exception):
    """Credential attempt is outside the current budget."""

    def __init__(self, retry_after: int) -> None:
        """Store the integer Retry-After delay in seconds."""
        self.retry_after = retry_after
        super().__init__("Credential attempt budget exhausted")


class CredentialUnavailable(Exception):
    """Credential workers cannot accept more work."""


class CredentialWorkers:
    """Admission boundary for shared Argon2 verification and hashing."""

    def __init__(self, *, wait_seconds: float = 2.0) -> None:
        """Set the queue-time deadline independently of execution time."""
        self._slots = asyncio.Semaphore(2)
        self._waiting = 0
        self._wait_seconds = wait_seconds

    async def run[T](
        self,
        work: Callable[[], T],
        *,
        on_complete: Callable[[asyncio.Task[T] | None], None] | None = None,
    ) -> T:
        """Offload work; call completion after it stops, or with None on failed admission."""
        try:
            await self._admit()
        except (CredentialUnavailable, asyncio.CancelledError):
            if on_complete is not None:
                on_complete(None)
            raise

        task = asyncio.create_task(asyncio.to_thread(work))
        task.add_done_callback(self._release)
        if on_complete is not None:
            task.add_done_callback(on_complete)
        return await asyncio.shield(task)

    async def _admit(self) -> None:
        """Bound waiting independently of the already-admitted worker calls."""
        if self._slots.locked():
            if self._waiting == 4:
                raise CredentialUnavailable
            self._waiting += 1
            try:
                async with asyncio.timeout(self._wait_seconds):
                    await self._slots.acquire()
            except TimeoutError:
                raise CredentialUnavailable from None
            finally:
                self._waiting -= 1
        else:
            await self._slots.acquire()

    def _release(self, task: asyncio.Task[object]) -> None:
        """Release capacity only after work ends and consume detached errors."""
        self._slots.release()
        if not task.cancelled():
            task.exception()


@dataclass(eq=False, slots=True)
class Reservation:
    """Track a single bounded attempt without retaining the submitted identity."""

    flow: CredentialFlow
    principal: bytes
    expires: float
    in_flight: bool = True


class AttemptBudget:
    """Maintain process-local budgets for each verification flow."""

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        """Configure the monotonic clock."""
        self._clock = clock
        self._key = token_bytes(32)
        self._lock = Lock()
        self._flows: dict[CredentialFlow, list[Reservation]] = {"login": [], "rotation": []}

    def reserve(self, flow: CredentialFlow, principal: str) -> Reservation:
        """Reserve an attempt or raise CredentialThrottled."""
        key = blake2b(
            principal.encode("utf-8", errors="surrogatepass"), key=self._key, digest_size=16
        ).digest()
        with self._lock:
            now = self._clock()
            attempts = [
                attempt
                for attempt in self._flows[flow]
                if attempt.in_flight or now < attempt.expires
            ]
            self._flows[flow] = attempts
            matching = [attempt for attempt in attempts if attempt.principal == key]
            blocked = []
            if len(matching) >= 5:
                blocked.append(min(attempt.expires for attempt in matching))
            if len(attempts) >= 60:
                blocked.append(min(attempt.expires for attempt in attempts))
            if blocked:
                raise CredentialThrottled(max(1, ceil(max(blocked) - now)))
            reservation = Reservation(flow, key, now + 60)
            attempts.append(reservation)
            return reservation

    def finish(self, reservation: Reservation, *, failed: bool) -> None:
        """Release or retain an attempt according to its outcome."""
        with self._lock:
            reservation.in_flight = False
            if not failed:
                self._flows[reservation.flow].remove(reservation)

    def finish_verification(
        self, reservation: Reservation, task: asyncio.Task[bool] | None, *, eligible: bool
    ) -> None:
        """Charge a completed credential denial even when the caller stopped waiting."""
        failed = False
        if task is not None and not task.cancelled():
            error = task.exception()
            if error is None:
                failed = not (task.result() and eligible)
            else:
                failed = isinstance(error, ValueError) and isinstance(error.__cause__, UnicodeError)
        self.finish(reservation, failed=failed)
