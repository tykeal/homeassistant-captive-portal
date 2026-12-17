# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Exercise safe rollback and response behavior at the account writer."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.security import session_middleware
from captive_portal.security.session_middleware import (
    apply_runtime_session_config,
    refresh_runtime_session_config,
)
from tests.integration.admin_account_harness import (
    ACCOUNTS,
    STAFF_FIXTURE,
    account_listener,
    staff_client,
)

_ROTATE = "/api/admin/auth/password"
_PASSWORDS = {"current_password": STAFF_FIXTURE, "new_password": "separate alpine cabinet"}


@pytest.mark.asyncio
async def test_failed_account_audit_never_publishes_revocation(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An audit insert error rolls back state without leaking the exception or losing sessions."""
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.AUDITOR}
    async with (
        account_listener(tmp_path / "failed-audit.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as willow,
        staff_client(admin, "cedar") as cedar,
    ):
        engine = admin.app.state.db_engine

        def unavailable(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            """Reject audit inserts to simulate an audit storage failure."""
            if "INSERT INTO audit_log" in sql:
                raise OperationalError(
                    "private query", {"private": "storage-sentinel"}, Exception()
                )

        event.listen(engine, "before_cursor_execute", unavailable)
        try:
            denied = await willow.patch(f"{ACCOUNTS}/{ids['cedar']}", json={"active": False})
        finally:
            event.remove(engine, "before_cursor_execute", unavailable)
        assert denied.status_code == 503
        assert "storage-sentinel" not in denied.text and "storage-sentinel" not in caplog.text
        assert (await cedar.get("/api/grants/")).status_code == 200
        with Session(engine) as db:
            staff = db.get(AdminUser, ids["cedar"])
            assert staff is not None and staff.active and staff.session_generation == 1


@pytest.mark.asyncio
async def test_busy_writer_returns_safe_unavailable_without_revoking(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Keep the original account and session when SQLite admits neither write nor audit."""
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.AUDITOR}
    async with (
        account_listener(tmp_path / "busy-writer.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as willow,
        staff_client(admin, "cedar") as cedar,
    ):
        engine = admin.app.state.db_engine

        def fail_fast(_conn: Any, cursor: Any, sql: str, *_args: Any) -> None:
            """Use a zero waiting budget for this isolated failure test."""
            if sql == "BEGIN IMMEDIATE":
                cursor.execute("PRAGMA busy_timeout = 0")

        with engine.connect() as blocker:
            blocker.exec_driver_sql("BEGIN IMMEDIATE")
            event.listen(engine, "before_cursor_execute", fail_fast)
            try:
                reply = await willow.patch(f"{ACCOUNTS}/{ids['cedar']}", json={"active": False})
            finally:
                event.remove(engine, "before_cursor_execute", fail_fast)
                blocker.rollback()
        assert reply.status_code == 503
        assert reply.json() == {"detail": "Account operation temporarily unavailable. Try again."}
        assert "database is locked" not in caplog.text
        assert "Account denial audit unavailable" in caplog.text
        assert (await cedar.get("/api/grants/")).status_code == 200
        with Session(engine) as db:
            staff = db.get(AdminUser, ids["cedar"])
            assert staff is not None and staff.active and staff.session_generation == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("compete", ["cancel", "logout", "refresh"])
@pytest.mark.parametrize("rotate", [False, True])
async def test_admitted_revocation_survives_missing_local_cleanup(
    tmp_path: Path, compete: str, rotate: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once committed, the generation fences old sessions even without local purging."""
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.AUDITOR}
    async with (
        account_listener(tmp_path / "durable-revocation.sqlite", roles) as (admin, ids),
        staff_client(admin, "cedar" if rotate else "willow") as willow,
        staff_client(admin, "cedar") as cedar,
    ):
        state = admin.app.state
        cookie = cedar.cookies["session_id"]
        initiating = willow.cookies["session_id"]
        purges: list[UUID] = []
        monkeypatch.setattr(state.session_store, "purge_account", purges.append)
        loop = asyncio.get_running_loop()
        committing = asyncio.Event()
        contending = asyncio.Event()
        resume = Event()
        contender: asyncio.Task[None] | None = None

        def pause(_conn: Any) -> None:
            """Pause the already-admitted commit while it owns the finalization gate."""
            loop.call_soon_threadsafe(committing.set)
            assert resume.wait(5)

        def compete_for_gate() -> None:
            """Logout or publish timeouts only after the admitted writer finishes."""
            loop.call_soon_threadsafe(contending.set)
            if compete == "logout":
                assert state.session_store.delete(initiating)
            else:
                refresh_runtime_session_config(state, 5, 8)
            with Session(state.db_engine) as db:
                after = db.get(AdminUser, ids["cedar"])
                assert after is not None and after.session_generation == 2

        event.listen(state.db_engine, "commit", pause)
        task = asyncio.create_task(
            willow.post(_ROTATE, json=_PASSWORDS)
            if rotate
            else willow.patch(f"{ACCOUNTS}/{ids['cedar']}", json={"active": False})
        )
        try:
            await asyncio.wait_for(committing.wait(), 3)
            if compete == "cancel":
                task.cancel()
                await asyncio.sleep(0)
            else:
                contender = asyncio.create_task(asyncio.to_thread(compete_for_gate))
                await asyncio.wait_for(contending.wait(), 3)
                assert not contender.done()
        finally:
            resume.set()
            try:
                if compete == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    assert (await task).status_code == (204 if rotate else 200)
                    assert contender is not None
                    await contender
            finally:
                event.remove(state.db_engine, "commit", pause)
        assert purges == [ids["cedar"]]
        assert state.session_store.get(cookie) is not None
        assert (await cedar.get("/api/grants/")).status_code == 401
        with Session(state.db_engine) as db:
            staff = db.get(AdminUser, ids["cedar"])
            assert staff is not None and staff.active is rotate and staff.session_generation == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidate", ["logout", "timeout", "refresh"])
@pytest.mark.parametrize("rotate", [False, True])
async def test_invalid_session_before_final_check_aborts_account_write(
    tmp_path: Path, invalidate: str, rotate: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Logout or expiry can win while an audited write is staged but not finalized."""
    now = datetime.now(UTC)

    class Clock:
        """Return a controllable time for the initiating session."""

        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            """Use the fixture clock rather than real elapsed time."""
            return now.astimezone(tz)

    monkeypatch.setattr(session_middleware, "datetime", Clock)
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.AUDITOR}
    async with (
        account_listener(tmp_path / "concurrent-logout.sqlite", roles) as (admin, ids),
        staff_client(admin, "cedar" if rotate else "willow") as client,
    ):
        engine = admin.app.state.db_engine
        loop = asyncio.get_running_loop()
        staged = asyncio.Event()
        resume = Event()
        write_paused = False

        def pause_audit(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            """Pause the first write's audit flush immediately before finalization."""
            nonlocal write_paused
            if not write_paused and "INSERT INTO audit_log" in sql:
                write_paused = True
                loop.call_soon_threadsafe(staged.set)
                assert resume.wait(5)

        event.listen(engine, "before_cursor_execute", pause_audit)
        task = asyncio.create_task(
            client.post(_ROTATE, json=_PASSWORDS)
            if rotate
            else client.patch(f"{ACCOUNTS}/{ids['cedar']}", json={"active": False})
        )
        try:
            await asyncio.wait_for(staged.wait(), 3)
            if invalidate == "logout":
                assert (await client.post("/api/admin/auth/logout")).status_code == 200
            elif invalidate == "timeout":
                now += timedelta(minutes=31)
            else:
                now += timedelta(minutes=10)
                await apply_runtime_session_config(admin.app.state, 5, 8)
        finally:
            resume.set()
            result = await task
            event.remove(engine, "before_cursor_execute", pause_audit)
        assert result.status_code == 401
        with Session(engine) as db:
            staff = db.get(AdminUser, ids["cedar"])
            assert staff is not None and staff.active and staff.session_generation == 1
