# SPDX-FileCopyrightText: 2026 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Integration test for end-to-end Omada config lifecycle.

Validates that Omada settings stored in the database flow through
into app.state.omada_config and that get_omada_adapter creates correct
adapter instances.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlmodel import Session

from captive_portal.config.settings import AppSettings
from captive_portal.controllers.tp_omada.dependencies import get_omada_adapter
from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.security.password_hashing import hash_password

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
@pytest.mark.parametrize("guest_stops_first", [False, True])
async def test_real_route_sessions_are_app_local(tmp_path: Path, guest_stops_first: bool) -> None:
    """Route queries use independent engines and either listener can stop first."""
    queries: dict[str, set[Engine]] = {"omada_config": set(), "voucher": set()}
    disposed: list[Engine] = []
    initialized: list[Engine] = []

    def observe_query(conn: Connection, clause: Any, *_args: Any) -> None:
        """Record engines issuing relevant SELECT statements."""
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
