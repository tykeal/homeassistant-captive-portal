# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify SQLite serializes competing changes to the last active admins."""

import asyncio
from pathlib import Path
from threading import Barrier, Lock
from typing import Any

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from tests.integration.admin_account_harness import ACCOUNTS, account_listener, staff_client


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"role": "auditor"}, {"active": False}])
async def test_two_admins_cannot_both_remove_their_admin_capacity(
    tmp_path: Path, change: dict[str, object]
) -> None:
    """Synchronize independent writer attempts and allow exactly one proposed state."""
    async with account_listener(
        tmp_path / "concurrent.sqlite", {"willow": AdminRole.ADMIN, "cedar": AdminRole.ADMIN}
    ) as (admin, ids):
        barrier = Barrier(2, timeout=5)
        lock = Lock()
        contenders: list[int] = []

        def wait_for_peer(conn: Any, _cursor: Any, stmt: str, *_args: Any) -> None:
            """Release the first two account writers together before lock admission."""
            if stmt != "BEGIN IMMEDIATE":
                return
            with lock:
                if len(contenders) == 2:
                    return
                contenders.append(id(conn.connection.driver_connection))
            barrier.wait()

        async with staff_client(admin, "willow") as willow, staff_client(admin, "cedar") as cedar:
            engine = admin.app.state.db_engine
            event.listen(engine, "before_cursor_execute", wait_for_peer)
            try:
                responses = await asyncio.gather(
                    willow.patch(f"{ACCOUNTS}/{ids['willow']}", json=change),
                    cedar.patch(f"{ACCOUNTS}/{ids['cedar']}", json=change),
                )
            finally:
                event.remove(engine, "before_cursor_execute", wait_for_peer)
        assert sorted(response.status_code for response in responses) == [200, 409]
        assert len(set(contenders)) == 2
        with Session(admin.app.state.db_engine) as db:
            assert (
                sum(a.active and a.role == AdminRole.ADMIN for a in db.exec(select(AdminUser))) == 1
            )
            audit = list(db.exec(select(AuditLog).where(AuditLog.action != "admin.login")))
            assert any(row.outcome == "success" for row in audit)
            assert any(row.meta and row.meta.get("reason") == "last_active_admin" for row in audit)
