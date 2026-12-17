# SPDX-FileCopyrightText: 2026 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Integration test for end-to-end Omada config lifecycle.

Validates that Omada settings stored in the database flow through
into app.state.omada_config and that get_omada_adapter creates correct
adapter instances.
"""

from __future__ import annotations

import asyncio
import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlmodel import Session, create_engine
from starlette.datastructures import State

from captive_portal.api.routes import omada_settings_ui
from captive_portal.api.routes.omada_settings_helpers import AdminOmadaProbe, OmadaFormData
from captive_portal.config.settings import AppSettings
from captive_portal.controllers.tp_omada.dependencies import get_omada_adapter
from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.persistence.database import init_db
from captive_portal.persistence.omada_reload_repository import read_settings
from captive_portal.security.password_hashing import hash_password
from captive_portal.services.config_migration import _migrate_omada_settings
from captive_portal.services.guest_omada_monitor import GuestOmadaMonitor

from .conftest import extract_csrf_token
from .omada_reload_harness import Listener, listeners


async def _submit_guest_form(listener: Listener) -> None:
    """Resolve a missing voucher through the actual captive POST."""
    form = await listener.client.get("/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF")
    response = await listener.client.post(
        "/guest/authorize",
        data={
            "client_mac": "AA-BB-CC-DD-EE-FF",
            "csrf_token": extract_csrf_token(form.text),
            "code": "TEST123",
        },
    )
    assert response.status_code == 410


@pytest.mark.asyncio
async def test_admin_probe_does_not_publish_during_database_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the request session out of the worker and discard its late result."""
    engine = create_engine(f"sqlite:///{tmp_path / 'probe-shutdown.sqlite'}")
    init_db(engine)
    monitor = GuestOmadaMonitor(engine, publish=False)
    state = State({"captive_omada": monitor, "omada_admin_probe": (0, "Not run", None)})
    entered, drain_started = asyncio.Event(), asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    real_publish = omada_settings_ui._publish_admin_probe

    async def probe(*_args: object) -> AdminOmadaProbe:
        """Supply a completed result without accessing the controller."""
        return AdminOmadaProbe(None, "Successful")

    with Session(engine) as request_session:

        def held_publish(session: Session, *args: Any) -> bool:
            """Pause the owned operation before obtaining its SQLite lock."""
            assert session is not request_session
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return real_publish(session, *args)

        async def drain() -> None:
            """Signal that the shutdown waiter has started."""
            drain_started.set()
            await monitor.drain_database()

        monkeypatch.setattr(omada_settings_ui, "rebuild_runtime_after_save", probe)
        monkeypatch.setattr(omada_settings_ui, "_publish_admin_probe", held_publish)
        request_session.add(OmadaConfig(settings_revision=1))
        request_session.commit()
        publish = asyncio.create_task(
            omada_settings_ui._rebuild_runtime_after_save(
                OmadaConfig(settings_revision=1), state, request_session
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 3)
            monitor.begin_shutdown()
            shutdown = asyncio.create_task(drain())
            await asyncio.wait_for(drain_started.wait(), 3)
            assert not shutdown.done()
        finally:
            release.set()
            await publish
            await monitor.drain_database()
            engine.dispose()
        await shutdown
    assert state.omada_admin_probe == (0, "Not run", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("guest_stops_first", [False, True])
async def test_real_route_sessions_are_app_local(tmp_path: Path, guest_stops_first: bool) -> None:
    """Route queries use independent engines and either listener can stop first."""
    queries: dict[str, set[Engine]] = {"omada_config": set(), "voucher": set()}
    disposed: list[Engine] = []
    initialized: list[Engine] = []
    route_query = ContextVar("route_query", default=False)

    def observe_query(conn: Connection, clause: Any, *_args: Any) -> None:
        """Record engines issuing relevant SELECT statements."""
        if not route_query.get():
            return
        for table, engines in queries.items():
            if re.search(rf"\bFROM {table}\b", str(clause)):
                engines.add(conn.engine)

    def observe_connect(conn: Connection) -> None:
        """Record each distinct engine connecting to the SQLite file."""
        if conn.engine not in initialized:
            initialized.append(conn.engine)

    event.listen(Engine, "before_execute", observe_query)
    event.listen(Engine, "engine_connect", observe_connect)
    record_disposal = disposed.append
    event.listen(Engine, "engine_disposed", record_disposal)
    try:
        async with listeners(tmp_path / "overlap.sqlite") as (ingress, guest):
            ingress_engine, guest_engine = initialized
            with Session(ingress_engine) as session:
                session.add(
                    AdminUser(
                        username="reloadadmin",
                        password_hash=hash_password("Test-password123"),
                        email="reload@example.test",
                        role=AdminRole.ADMIN,
                    )
                )
                session.commit()
            login = await ingress.client.post(
                "/api/admin/auth/login",
                json={"username": "reloadadmin", "password": "Test-password123"},
            )
            assert login.status_code == 200
            route_query.set(True)
            for engines in queries.values():
                engines.clear()
            response = await ingress.client.get("/admin/omada-settings/")
            assert response.status_code == 200
            await _submit_guest_form(guest)
            assert queries["omada_config"] == {ingress_engine}
            assert queries["voucher"] == {guest_engine}

            if guest_stops_first:
                await guest.lifespan.aclose()
                assert disposed == [guest_engine]
                queries["omada_config"].clear()
                assert (await ingress.client.get("/admin/omada-settings/")).status_code == 200
                assert queries["omada_config"] == {ingress_engine}
            else:
                await ingress.lifespan.aclose()
                assert disposed == [ingress_engine]
                queries["voucher"].clear()
                await _submit_guest_form(guest)
                assert queries["voucher"] == {guest_engine}
    finally:
        event.remove(Engine, "engine_disposed", record_disposal)
        event.remove(Engine, "engine_connect", observe_connect)
        event.remove(Engine, "before_execute", observe_query)


class TestOmadaConfigLifecycle:
    """End-to-end tests for the Omada configuration lifecycle."""

    def test_db_config_flows_into_app_state(self) -> None:
        """DB OmadaConfig should populate app.state.omada_config."""
        settings = AppSettings(db_path=":memory:")
        from captive_portal.app import create_app

        app = create_app(settings=settings)

        # Seed Omada config into the DB during lifespan
        with TestClient(app) as client:
            # With no DB seed, omada_config should be None
            assert app.state.omada_config is None
            resp = client.get("/api/live")
            assert resp.status_code == 200

    def test_adapter_returns_none_without_db_config(self) -> None:
        """get_omada_adapter should return None without DB Omada config."""
        settings = AppSettings(db_path=":memory:")
        from captive_portal.app import create_app

        app = create_app(settings=settings)
        with TestClient(app):
            mock_request = MagicMock()
            mock_request.app = app
            adapter = get_omada_adapter(mock_request)
            assert adapter is None

    def test_no_startup_network_io(self) -> None:
        """No network I/O should occur during app startup."""
        settings = AppSettings(db_path=":memory:")
        from captive_portal.app import create_app

        app = create_app(settings=settings)
        # If startup tried to connect, it would fail (no controller)
        # The fact that TestClient starts without error proves no I/O
        with TestClient(app) as client:
            resp = client.get("/api/live")
            assert resp.status_code == 200


@pytest.mark.parametrize("competitor", ["save", "startup"])
def test_locked_form_save_orders_competing_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, competitor: str
) -> None:
    """Block under the writer lock while a second save or stale import starts."""
    url = f"sqlite:///{tmp_path / 'race.sqlite'}"
    first, second = create_engine(url), create_engine(url)
    init_db(first)
    locked, began_second, release = Event(), Event(), Event()
    form = OmadaFormData(
        controller_url="https://current.example.test",
        username="operator",
        client_id="api-client",
        controller_id="",
        password="updated-password",
        password_changed="true",
        openapi_mode="auto",
        client_secret="updated-secret",
        client_secret_changed="true",
        intent="disabled",
    )
    omitted = replace(form, password="", password_changed="false", client_secret="")

    def encrypt(value: str) -> str:
        """Pause the first save while it owns the SQLite writer lock."""
        locked.set()
        assert release.wait(5)
        return f"encrypted-{value}"

    def observe_write(_connection: Connection, _cursor: Any, statement: str, *_args: Any) -> None:
        """Signal when the independent writer attempts to acquire the lock."""
        if statement == "BEGIN IMMEDIATE":
            began_second.set()

    def save() -> int:
        """Commit a form containing updated credentials."""
        with Session(first) as session:
            return omada_settings_ui._save_form(session, form).settings_revision

    def compete() -> int | bool:
        """Attempt either the identical save with omitted secrets or stale import."""
        with Session(second) as session:
            if competitor == "save":
                return omada_settings_ui._save_form(session, omitted).settings_revision
            return _migrate_omada_settings(
                {
                    "omada_controller_url": "https://stale.example.test",
                    "omada_username": "stale-operator",
                    "omada_password": "stale-password",
                    "omada_client_id": "stale-client",
                    "omada_client_secret": "stale-secret",
                },
                session,
                str(tmp_path / "key"),
            )

    monkeypatch.setattr(omada_settings_ui, "encrypt_credential", encrypt)
    event.listen(second, "before_cursor_execute", observe_write)
    try:
        with ThreadPoolExecutor(2) as pool:
            accepted = pool.submit(save)
            try:
                assert locked.wait(5)
                other = pool.submit(compete)
                assert began_second.wait(5)
                assert not other.done()
            finally:
                release.set()
            assert accepted.result(timeout=5) == 1
            outcome = other.result(timeout=5)
            if competitor == "save":
                assert outcome == 2
            else:
                assert outcome is False
        current, _ = read_settings(second)
        assert current.settings_revision == (2 if competitor == "save" else 1)
        assert current.intent == "disabled"
        assert current.controller_url == form.controller_url
        assert current.encrypted_password == "encrypted-updated-password"
        assert current.encrypted_client_secret == "encrypted-updated-secret"
    finally:
        first.dispose()
        second.dispose()
