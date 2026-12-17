# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for runtime session middleware configuration."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.types import Receive, Scope, Send

from captive_portal.security import session_middleware
from captive_portal.security.session_middleware import (
    SessionConfig,
    SessionData,
    SessionMiddleware,
    SessionStore,
    apply_runtime_session_config,
    refresh_runtime_session_config,
)


@pytest.mark.asyncio
async def test_runtime_config_keeps_newest_saved_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker completion order must not overwrite a later saved timeout."""
    state = SimpleNamespace(session_config=SessionConfig(), session_store=SessionStore())
    loop = asyncio.get_running_loop()
    waiting = asyncio.Event()
    resume = Event()
    real_refresh = refresh_runtime_session_config

    def refresh(state: Any, idle: int, maximum: int, **kwargs: Any) -> SessionConfig:
        """Delay publishing the first update until the second worker has applied."""
        if idle == 30:
            loop.call_soon_threadsafe(waiting.set)
            assert resume.wait(5)
        return real_refresh(state, idle, maximum, **kwargs)

    monkeypatch.setattr(session_middleware, "refresh_runtime_session_config", refresh)
    older = asyncio.create_task(apply_runtime_session_config(state, 30, 8))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        await apply_runtime_session_config(state, 5, 6)
    finally:
        resume.set()
        await older
    assert state.session_config.idle_minutes == 5
    assert state.session_config.max_hours == 6


async def _noop_app(scope: Scope, receive: Receive, send: Send) -> None:
    """Provide a no-op ASGI app for middleware construction.

    Args:
        scope: ASGI connection scope.
        receive: ASGI receive callable.
        send: ASGI send callable.

    Returns:
        None.
    """
    del scope, receive, send


def test_session_store_uses_current_max_hours() -> None:
    """Session cleanup applies updated max_hours to existing sessions."""
    now = datetime.now(UTC)
    store = SessionStore()
    store._sessions["existing"] = SessionData(
        admin_id=uuid4(),
        created_utc=now - timedelta(hours=2),
        last_activity_utc=now,
        expires_utc=now + timedelta(hours=6),
    )

    removed = store.cleanup_expired(SessionConfig(idle_minutes=30, max_hours=1))

    assert removed == 1
    assert store.get("existing") is None


def test_session_ends_at_exact_absolute_expiry() -> None:
    """The expiry boundary is exclusive, including on finalization."""
    now = datetime.now(UTC)
    store = SessionStore()
    session = SessionData(
        admin_id=uuid4(),
        created_utc=now - timedelta(hours=1),
        last_activity_utc=now,
        expires_utc=now,
    )
    assert store._is_expired(session, SessionConfig(), now)


def test_store_only_middleware_evicts_expired_and_ignores_unknown_cookie() -> None:
    """Keep the original store-only authentication mode fail-closed."""
    app = FastAPI()
    store = SessionStore()
    config = SessionConfig()
    app.add_middleware(SessionMiddleware, store=store, config=config)

    @app.get("/")
    def identity(request: Request) -> dict[str, bool]:
        """Report whether middleware established a session."""
        return {"authenticated": request.state.admin_id is not None}

    session_id = store.create(uuid4(), config)
    session = store.get(session_id)
    assert session is not None
    session.expires_utc = datetime.now(UTC) - timedelta(seconds=1)
    with TestClient(app, base_url="https://testserver") as client:
        client.cookies.set(config.cookie_name, session_id)
        assert client.get("/").json() == {"authenticated": False}
        assert store.get(session_id) is None
        assert client.get("/").json() == {"authenticated": False}


def test_middleware_uses_current_max_hours() -> None:
    """Middleware expiry applies updated max_hours to existing sessions."""
    now = datetime.now(UTC)
    middleware = SessionMiddleware(
        _noop_app,
        config=SessionConfig(idle_minutes=30, max_hours=1),
    )
    session = SessionData(
        admin_id=uuid4(),
        created_utc=now - timedelta(hours=2),
        last_activity_utc=now,
        expires_utc=now + timedelta(hours=6),
    )

    assert middleware._is_session_expired(session) is True


def test_middleware_preserves_stored_absolute_expiry() -> None:
    """Middleware does not revive sessions expired before a config increase."""
    now = datetime.now(UTC)
    middleware = SessionMiddleware(
        _noop_app,
        config=SessionConfig(idle_minutes=30, max_hours=8),
    )
    session = SessionData(
        admin_id=uuid4(),
        created_utc=now - timedelta(hours=2),
        last_activity_utc=now,
        expires_utc=now - timedelta(minutes=1),
    )

    assert middleware._is_session_expired(session) is True


def test_refresh_caps_existing_session_expiry() -> None:
    """Runtime refresh removes sessions expired by a max_hours reduction."""
    now = datetime.now(UTC)
    store = SessionStore()
    store._sessions["existing"] = SessionData(
        admin_id=uuid4(),
        created_utc=now - timedelta(hours=2),
        last_activity_utc=now,
        expires_utc=now + timedelta(hours=6),
    )
    state = SimpleNamespace(
        session_config=SessionConfig(idle_minutes=30, max_hours=8),
        session_store=store,
    )

    refresh_runtime_session_config(state, idle_minutes=30, max_hours=1)

    assert store.get("existing") is None
    assert state.session_config.max_hours == 1


def test_refresh_removes_sessions_idle_expired_before_increase() -> None:
    """Runtime refresh does not revive sessions idle-expired before increase."""
    now = datetime.now(UTC)
    store = SessionStore()
    store._sessions["existing"] = SessionData(
        admin_id=uuid4(),
        created_utc=now - timedelta(hours=1),
        last_activity_utc=now - timedelta(minutes=45),
        expires_utc=now + timedelta(hours=7),
    )
    state = SimpleNamespace(
        session_config=SessionConfig(idle_minutes=30, max_hours=8),
        session_store=store,
    )

    refresh_runtime_session_config(state, idle_minutes=60, max_hours=8)

    assert store.get("existing") is None
    assert state.session_config.idle_minutes == 60
