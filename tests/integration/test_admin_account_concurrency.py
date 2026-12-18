# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify SQLite serializes competing changes to the last active admins."""

import asyncio
from pathlib import Path
from threading import Barrier, Event, Lock
from typing import Any

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from tests.integration.admin_account_harness import ACCOUNTS, account_listener, staff_client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "changed", "status"),
    [
        ("role", AdminRole.AUDITOR, 403),
        ("active", False, 401),
        ("version", 10, 409),
        ("session_generation", 10, 401),
    ],
)
async def test_account_writer_rechecks_actor_after_admission(
    tmp_path: Path, field: str, changed: object, status: int
) -> None:
    """Recheck the actor under SQLite's writer after a competing committed change."""
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.ADMIN}
    async with (
        account_listener(tmp_path / "changed-authority.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as client,
    ):
        engine = admin.app.state.db_engine
        loop = asyncio.get_running_loop()
        paused = asyncio.Event()
        resume = Event()
        intercepted = False

        def wait_before_begin(_conn: Any, _cursor: Any, stmt: str, *_args: Any) -> None:
            """Pause the first account transaction before its decisive reads."""
            nonlocal intercepted
            if stmt == "BEGIN IMMEDIATE" and not intercepted:
                intercepted = True
                loop.call_soon_threadsafe(paused.set)
                assert resume.wait(5)

        event.listen(engine, "before_cursor_execute", wait_before_begin)
        task = asyncio.create_task(
            client.patch(f"{ACCOUNTS}/{ids['cedar']}", json={"email": "unused@example.com"})
        )
        try:
            await asyncio.wait_for(paused.wait(), 3)
            with Session(engine) as db:
                actor = db.get(AdminUser, ids["willow"])
                assert actor is not None
                setattr(actor, field, changed)
                db.commit()
        finally:
            resume.set()
            try:
                reply = await task
            finally:
                event.remove(engine, "before_cursor_execute", wait_before_begin)
        assert reply.status_code == status
        with Session(engine) as db:
            target = db.get(AdminUser, ids["cedar"])
            assert target is not None and target.email == "cedar@example.com"
            changes = db.exec(
                select(AuditLog).where(AuditLog.action == "admin.account.update")
            ).one()
            assert changes.outcome == "denied" and changes.actor == "willow"


@pytest.mark.asyncio
async def test_last_active_admin_ignores_inactive_peer(tmp_path: Path) -> None:
    """Keep the original administrator eligible after any denied mixed edit."""
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.ADMIN}
    async with (
        account_listener(tmp_path / "last-active.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as client,
    ):
        actor_path = f"{ACCOUNTS}/{ids['willow']}"
        assert (
            await client.delete(actor_path)
        ).status_code == 403  # Self-removal is forbidden even with a peer.
        assert (
            await client.patch(f"{ACCOUNTS}/{ids['cedar']}", json={"active": False})
        ).status_code == 200
        for edit in (
            {"role": "viewer"},
            {"active": False},
            {"role": "operator", "active": False, "email": "unused@example.com"},
        ):
            reply = await client.patch(actor_path, json=edit)
            assert reply.status_code == 409
            assert reply.json() == {"detail": "At least one active administrator must remain."}
        assert (await client.delete(actor_path)).status_code == 403
        no_op = await client.patch(actor_path, json={"role": "admin", "active": True})
        assert no_op.status_code == 200 and no_op.json()["email"] == "willow@example.com"
        with Session(admin.app.state.db_engine) as db:
            actor = db.get(AdminUser, ids["willow"])
            assert actor is not None and actor.active and actor.session_generation == 1
            changes = db.exec(
                select(AuditLog).where(AuditLog.action == "admin.account.update")
            ).all()
            assert [row.outcome for row in changes].count("denied") == 3
            assert [row.outcome for row in changes].count("success") == 1
            assert all(row.actor == "willow" and row.target_id == str(actor.id) for row in changes)
            success = next(row for row in changes if row.outcome == "success")
            assert success.meta is not None and success.meta["changed_fields"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("create", [False, True])
async def test_two_writers_cannot_claim_one_email(tmp_path: Path, create: bool) -> None:
    """Serialize competing identity claims for both create and edit."""
    roles = {"willow": AdminRole.ADMIN, "cedar": AdminRole.ADMIN, "brook": AdminRole.VIEWER}
    async with (
        account_listener(tmp_path / "duplicate.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as willow,
        staff_client(admin, "cedar") as cedar,
    ):
        engine = admin.app.state.db_engine
        rendezvous = Barrier(2, timeout=5)
        lock = Lock()
        contenders: list[int] = []

        def wait_for_peer(conn: Any, _cursor: Any, stmt: str, *_args: Any) -> None:
            """Release both competing account transactions into SQLite together."""
            if stmt != "BEGIN IMMEDIATE":
                return
            with lock:
                if len(contenders) == 2:
                    return
                contenders.append(id(conn.connection.driver_connection))
            rendezvous.wait()

        shared_email = "same-claim@example.com"
        event.listen(engine, "before_cursor_execute", wait_for_peer)
        try:
            if create:
                data = {
                    "email": shared_email,
                    "role": "viewer",
                    "password": "suede mountain cabinet",
                }
                replies = await asyncio.gather(
                    willow.post(ACCOUNTS, json={**data, "username": "birch"}),
                    cedar.post(ACCOUNTS, json={**data, "username": "elm"}),
                )
            else:
                replies = await asyncio.gather(
                    willow.patch(f"{ACCOUNTS}/{ids['willow']}", json={"email": shared_email}),
                    cedar.patch(f"{ACCOUNTS}/{ids['brook']}", json={"email": shared_email}),
                )
        finally:
            event.remove(engine, "before_cursor_execute", wait_for_peer)
        assert sorted(reply.status_code for reply in replies) == [201 if create else 200, 409]
        assert len(set(contenders)) == 2
        action = "admin.account.create" if create else "admin.account.update"
        with Session(engine) as db:
            assert db.exec(select(AdminUser).where(AdminUser.email == shared_email)).one()
            changes = db.exec(select(AuditLog).where(AuditLog.action == action)).all()
            assert {row.outcome for row in changes} == {"success", "denied"}
            assert {row.actor for row in changes} == {"willow", "cedar"}
            assert all(shared_email not in str(row.meta) for row in changes)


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
