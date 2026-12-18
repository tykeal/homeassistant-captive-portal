# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify session eligibility against the current account on the admin listener."""

import asyncio
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.security.password_hashing import hash_password
from tests.integration.admin_account_harness import ACCOUNTS, account_listener, staff_client
from tests.integration.omada_reload_harness import listeners


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["logout", "unavailable", "missing-engine"])
async def test_lookup_rejects_an_interrupted_live_session(
    tmp_path: Path,
    interrupt: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Do not publish request identity after logout or unavailable storage."""
    async with (
        account_listener(tmp_path / "lookup-interrupted.sqlite", {"willow": AdminRole.ADMIN}) as (
            admin,
            _,
        ),
        staff_client(admin, "willow") as client,
    ):
        engine = admin.app.state.db_engine
        store = admin.app.state.session_store
        cookie = client.cookies["session_id"]
        loop = asyncio.get_running_loop()
        reading = asyncio.Event()
        resume = Event()

        def pause_lookup(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            """Pause the live read without holding the finalization gate."""
            if "FROM adminuser" not in sql or "password_hash" in sql:
                return
            if interrupt == "unavailable":
                raise OperationalError("private query", {"bound": "lookup-sentinel"}, Exception())
            loop.call_soon_threadsafe(reading.set)
            assert resume.wait(5)

        if interrupt == "missing-engine":
            with monkeypatch.context() as scoped:
                scoped.setattr(admin.app.state, "db_engine", None)
                reply = await client.get(ACCOUNTS)
        else:
            event.listen(engine, "before_cursor_execute", pause_lookup)
            task = asyncio.create_task(client.get(ACCOUNTS))
            try:
                if interrupt == "logout":
                    await asyncio.wait_for(reading.wait(), 3)
                    assert await store.discard(cookie)
            finally:
                resume.set()
                try:
                    reply = await task
                finally:
                    event.remove(engine, "before_cursor_execute", pause_lookup)
        assert reply.status_code == 401
        assert "lookup-sentinel" not in caplog.text


@pytest.mark.asyncio
async def test_existing_cookie_requires_an_active_account(tmp_path: Path) -> None:
    """Deactivation denies the next protected read and evicts the cookie's session."""
    async with listeners(tmp_path / "principal.sqlite") as (admin, _):
        password = "disposable exact credential"
        with Session(admin.app.state.db_engine) as db:
            row = AdminUser(
                username="synthetic-staff",
                email="staff@example.test",
                role=AdminRole.OPERATOR,
                password_hash=hash_password(password),
            )
            account_id = row.id
            db.add(row)
            db.commit()
        login = await admin.client.post(
            "/api/admin/auth/login", json={"username": "synthetic-staff", "password": password}
        )
        assert login.status_code == 200
        cookie = login.cookies["session_id"]
        assert (await admin.client.get("/api/grants/")).status_code == 200
        with Session(admin.app.state.db_engine) as db:
            current = db.get(AdminUser, account_id)
            assert current is not None
            current.active = False
            db.add(current)
            db.commit()
        assert (await admin.client.get("/api/grants/")).status_code == 401
        assert admin.app.state.session_store.get(cookie) is None


@pytest.mark.asyncio
async def test_current_role_controls_placeholder_not_staff_routes(tmp_path: Path) -> None:
    """The protected placeholder uses role while real grant listing retains staff access."""
    async with listeners(tmp_path / "role-change.sqlite") as (admin, _):
        password = "disposable exact credential"
        with Session(admin.app.state.db_engine) as db:
            row = AdminUser(
                username="synthetic-staff",
                email="staff@example.test",
                role=AdminRole.AUDITOR,
                password_hash=hash_password(password),
            )
            account_id = row.id
            db.add(row)
            db.commit()
        login = await admin.client.post(
            "/api/admin/auth/login", json={"username": "synthetic-staff", "password": password}
        )
        assert login.status_code == 200
        listing = await admin.client.get("/grants")
        assert listing.status_code == 200 and listing.json() == {"items": []}
        with Session(admin.app.state.db_engine) as db:
            current = db.get(AdminUser, account_id)
            assert current is not None
            current.role = AdminRole.VIEWER
            db.add(current)
            db.commit()
        assert (await admin.client.get("/grants")).status_code == 403
        assert (await admin.client.get("/api/grants/")).status_code == 200


@pytest.mark.asyncio
async def test_lookup_only_for_a_live_cookie_and_generation_mismatch_is_evicted(
    tmp_path: Path,
) -> None:
    """Observe exactly one projected lookup on a live hit and none after revocation."""
    async with listeners(tmp_path / "session-generation.sqlite") as (admin, _):
        store = admin.app.state.session_store
        config = admin.app.state.session_config
        with Session(admin.app.state.db_engine) as db:
            row = AdminUser(
                username="synthetic-staff",
                email="staff@example.test",
                role=AdminRole.AUDITOR,
                password_hash="synthetic fixture hash",
                session_generation=2,
            )
            account_id = row.id
            db.add(row)
            db.commit()
        observed: list[str] = []

        def capture(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            """Record only count and shape, never database parameters."""
            if "FROM adminuser" in statement:
                observed.append(statement)

        engine = admin.app.state.db_engine
        event.listen(engine, "before_cursor_execute", capture)
        try:
            assert (await admin.client.get("/grants")).status_code == 403
            assert observed == []
            cookie = store.create(account_id, config)
            activity = store.get(cookie).last_activity_utc
            admin.client.cookies.set("session_id", cookie)
            assert (await admin.client.get("/grants")).status_code == 403
            assert len(observed) == 1
            assert "adminuser.id = ?" in observed[0] and "password_hash" not in observed[0]
            assert store.get(cookie) is None
            assert (await admin.client.get("/grants")).status_code == 403
            assert len(observed) == 1
            cookie = store.create(account_id, config, generation=2)
            admin.client.cookies.set("session_id", cookie)
            assert (await admin.client.get("/grants")).status_code == 200
            assert len(observed) == 2 and store.get(cookie).last_activity_utc >= activity
        finally:
            event.remove(engine, "before_cursor_execute", capture)
