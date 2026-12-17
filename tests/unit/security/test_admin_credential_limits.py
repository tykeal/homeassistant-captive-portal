# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Check bounded administrative credential admission with a fake clock."""

import asyncio
from threading import Event

import pytest

from captive_portal.security.admin_credential_limits import (
    AttemptBudget,
    CredentialThrottled,
    CredentialUnavailable,
    CredentialWorkers,
)


def test_failures_and_inflight_share_budget_without_sliding_penalty() -> None:
    """Each flow limits an exact principal independently and does not prolong refusal."""
    now = 0.0
    budget = AttemptBudget(lambda: now)
    held = [budget.reserve("login", "staff") for _ in range(5)]
    budget.finish(held[0], failed=True)
    now = 0.25
    with pytest.raises(CredentialThrottled) as denied:
        budget.reserve("login", "staff")
    assert denied.value.retry_after == 60
    assert budget.reserve("rotation", "staff")
    budget.finish(held[1], failed=False)
    assert budget.reserve("login", "staff")
    now = 59.01
    with pytest.raises(CredentialThrottled) as denied:
        budget.reserve("login", "staff")
    assert denied.value.retry_after == 1
    for handle in held[2:]:
        budget.finish(handle, failed=True)
    now = 60.0
    assert budget.reserve("login", "staff")


def test_aggregate_counts_distinct_principals() -> None:
    """Distinct usernames cannot grow state past the aggregate reservation limit."""
    budget = AttemptBudget(lambda: 0.0)
    reservations = [budget.reserve("login", f"staff-{i}") for i in range(60)]
    with pytest.raises(CredentialThrottled):
        budget.reserve("login", "extra staff")
    budget.finish(reservations[-1], failed=False)
    assert budget.reserve("login", "extra staff")


@pytest.mark.asyncio
async def test_worker_admission_and_running_cancellation() -> None:
    """Cancelling a caller does not make its still-running worker slot reusable."""
    workers = CredentialWorkers(wait_seconds=0.1)
    loop = asyncio.get_running_loop()
    entered = [asyncio.Event(), asyncio.Event()]
    release = Event()

    def blocked_worker(index: int) -> int:
        """Signal entry and wait for the test to release this worker."""
        loop.call_soon_threadsafe(entered[index].set)
        assert release.wait(5)
        return index

    first = asyncio.create_task(workers.run(lambda: blocked_worker(0)))
    second = asyncio.create_task(workers.run(lambda: blocked_worker(1)))
    try:
        await asyncio.sleep(0)
        assert not first.done() and not second.done()
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered)), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        queued = [asyncio.create_task(workers.run(lambda: 3)) for _ in range(4)]
        await asyncio.sleep(0)
        with pytest.raises(CredentialUnavailable):
            await workers.run(lambda: 4)
        assert all(
            isinstance(error, CredentialUnavailable)
            for error in await asyncio.gather(*queued, return_exceptions=True)
        )
        cancelled: list[asyncio.Task[None] | None] = []
        waiting = asyncio.create_task(
            workers.run(lambda: pytest.fail("Cancelled worker ran"), on_complete=cancelled.append)
        )
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert cancelled == [None]
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
    assert await workers.run(lambda: 42) == 42


@pytest.mark.asyncio
async def test_worker_completion_belongs_to_admitted_work() -> None:
    """Deliver the result once work finishes, independently of the awaiting task."""
    workers = CredentialWorkers()
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    completed: asyncio.Future[asyncio.Task[bool] | None] = loop.create_future()
    release = Event()

    def work() -> bool:
        """Return a synthetic result only after the caller has stopped waiting."""
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return False

    task = asyncio.create_task(workers.run(work, on_complete=completed.set_result))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not completed.done()
    finally:
        release.set()
    worker = await asyncio.wait_for(completed, 2)
    assert worker is not None and worker.result() is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "eligible", "failed"),
    [
        ("pass", True, False),
        ("pass", False, True),
        ("mismatch", True, True),
        ("encoding", True, True),
        ("worker_error", True, False),
        ("worker_cancelled", True, False),
    ],
)
async def test_attempt_disposition_uses_only_completed_verification(
    outcome: str, eligible: bool, failed: bool
) -> None:
    """Keep only credential denials; release cancelled or unavailable work."""
    budget = AttemptBudget(lambda: 0.0)
    held = [budget.reserve("login", "staff") for _ in range(5)]

    async def verify() -> bool:
        """Return a synthetic result or a fixed test error."""
        if outcome == "encoding":
            try:
                "\ud800".encode()
            except UnicodeError as exc:
                raise ValueError("unencodable") from exc
        if outcome == "worker_error":
            raise ValueError("synthetic verifier error")
        return outcome == "pass"

    task = asyncio.create_task(verify())
    if outcome == "worker_cancelled":
        task.cancel()
    await asyncio.wait((task,))
    budget.finish_verification(held[0], task, eligible=eligible)
    if failed:
        with pytest.raises(CredentialThrottled):
            budget.reserve("login", "staff")
    else:
        assert budget.reserve("login", "staff")


@pytest.mark.asyncio
async def test_worker_failure_releases_capacity() -> None:
    """A failing invocation propagates the error and returns its worker slot."""
    workers = CredentialWorkers()

    def fail() -> int:
        """Raise an ordinary worker-side failure."""
        raise ValueError("synthetic worker failure")

    for _ in range(3):
        with pytest.raises(ValueError, match="synthetic worker failure"):
            await workers.run(fail)
    assert await workers.run(lambda: 42) == 42
