# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify that logout and timeout settings wait for the session gate off-loop."""

import asyncio
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from threading import Event, Thread

import pytest
from httpx import AsyncClient, Response

from captive_portal.models.admin_user import AdminRole
from captive_portal.security import session_middleware
from captive_portal.security.session_middleware import SessionConfig
from tests.integration.admin_account_harness import account_listener, staff_client

_LOGOUTS = ("/api/admin/auth/logout", "/admin/logout")
_API_SETTINGS = "/api/admin/portal-config"
_UI_SETTINGS = "/admin/portal-settings/"


async def _submit(client: AsyncClient, path: str) -> Response:
    """Send an existing request that changes live session state."""
    if path in _LOGOUTS:
        return await client.post(path)
    if path == _API_SETTINGS:
        return await client.put(path, json={"session_idle_minutes": 5})
    return await client.post(
        path,
        data={
            "csrf_token": client.headers["X-CSRF-Token"],
            "rate_limit_attempts": "5",
            "rate_limit_window_seconds": "60",
            "success_redirect_url": "/guest/welcome",
            "session_idle_minutes": "5",
            "session_max_hours": "8",
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "status"),
    [
        (_LOGOUTS[0], 200),
        (_LOGOUTS[1], 303),
        (_API_SETTINGS, 200),
        (_UI_SETTINGS, 303),
    ],
)
async def test_live_session_gate_does_not_block_request_loop(
    tmp_path: Path, path: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run an independent loop task while the endpoint waits on a worker-held gate."""
    async with (
        account_listener(tmp_path / "session-gate.sqlite", {"willow": AdminRole.ADMIN}) as (
            admin,
            ids,
        ),
        staff_client(admin, "willow") as client,
    ):
        state = admin.app.state
        store = state.session_store
        config = state.session_config
        initiating = client.cookies["session_id"]
        stale = store.create(ids["willow"], config)
        store.get(stale).last_activity_utc -= timedelta(minutes=10)

        loop = asyncio.get_running_loop()
        start = Event()
        locked = Event()
        release = Event()
        unlocked = Event()
        waiting = asyncio.Event()

        def hold_gate() -> None:
            """Hold the gate only after the request passes session resolution."""
            if start.wait(5):
                with store.finalization_gate:
                    locked.set()
                    release.wait(5)
                unlocked.set()

        def observe[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
            """Observe the worker immediately before it reaches the real gate."""

            def observed(*args: P.args, **kwargs: P.kwargs) -> T:
                """Wait for the independent owner, then invoke the actual operation."""
                start.set()
                assert locked.wait(3)
                loop.call_soon_threadsafe(waiting.set)
                return fn(*args, **kwargs)

            return observed

        if path in _LOGOUTS:
            monkeypatch.setattr(store, "delete", observe(store.delete))
        else:
            monkeypatch.setattr(
                session_middleware,
                "refresh_runtime_session_config",
                observe(session_middleware.refresh_runtime_session_config),
            )
        holder = Thread(target=hold_gate)
        holder.start()
        task = asyncio.create_task(_submit(client, path))
        try:
            await asyncio.wait_for(waiting.wait(), 3)
            probe = await asyncio.create_task(_loop_probe(unlocked, config))
            assert probe == (False, 30)
            assert not task.done()
        finally:
            release.set()
            start.set()
            try:
                reply = await task
            finally:
                await asyncio.to_thread(holder.join)
        assert reply.status_code == status
        if path in _LOGOUTS:
            assert store.get(initiating) is None
            assert store.get(stale) is not None
        else:
            assert config.idle_minutes == 5
            assert store.get(initiating) is not None
            assert store.get(stale) is None


async def _loop_probe(unlocked: Event, config: SessionConfig) -> tuple[bool, int]:
    """Return whether the gate was released and the currently visible timeout."""
    return unlocked.is_set(), config.idle_minutes
