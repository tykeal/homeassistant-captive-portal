# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Exercise safe rollback and response behavior at the account writer."""

import asyncio
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from captive_portal.models.admin_user import AdminRole, AdminUser
from tests.integration.admin_account_harness import ACCOUNTS, account_listener, staff_client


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
async def test_logout_before_the_final_check_aborts_account_write(tmp_path: Path) -> None:
    """Logout can win while an audited write is staged but not finalized."""
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.AUDITOR}
    async with (
        account_listener(tmp_path / "concurrent-logout.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as client,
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
            client.patch(f"{ACCOUNTS}/{ids['cedar']}", json={"active": False})
        )
        try:
            await asyncio.wait_for(staged.wait(), 3)
            assert (await client.post("/api/admin/auth/logout")).status_code == 200
        finally:
            resume.set()
            result = await task
            event.remove(engine, "before_cursor_execute", pause_audit)
        assert result.status_code == 401
        with Session(engine) as db:
            staff = db.get(AdminUser, ids["cedar"])
            assert staff is not None and staff.active
