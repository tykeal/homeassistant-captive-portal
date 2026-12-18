# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify credential rotation, audit, and durable session generation fencing."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from captive_portal.security import password_hashing, session_middleware
from captive_portal.security.password_hashing import hash_password
from captive_portal.security.session_middleware import apply_runtime_session_config
from tests.integration.admin_account_harness import STAFF_FIXTURE, account_listener, staff_client
from tests.integration.omada_reload_harness import listeners

_ROTATE = "/api/admin/auth/password"
_NEW_PASSWORD = "suede mountain cabinet"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("role", 409),
        ("hash", 409),
        ("status", 401),
        ("logout", 401),
        ("expiry", 401),
        ("refresh", 401),
    ],
)
async def test_rotation_rechecks_verified_snapshot(
    tmp_path: Path, change: str, expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the original generation when the verified request becomes stale."""
    async with (
        account_listener(tmp_path / "rotation-fence.sqlite", {"willow": AdminRole.ADMIN}) as (
            admin,
            ids,
        ),
        staff_client(admin, "willow") as client,
    ):
        state = admin.app.state
        now = datetime.now(UTC)

        class Clock:
            """Keep expiry checks deterministic while verification is paused."""

            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                """Return the test-controlled time."""
                return now.astimezone(tz)

        monkeypatch.setattr(session_middleware, "datetime", Clock)
        loop = asyncio.get_running_loop()
        verified = asyncio.Event()
        resume = Event()
        real_verify = password_hashing.verify_password
        competing_hash = hash_password("different synthetic reference credential")

        def verify(password: str, phc: str) -> bool:
            """Pause verification while a trusted concurrent state update completes."""
            result = real_verify(password, phc)
            loop.call_soon_threadsafe(verified.set)
            assert resume.wait(5)
            return result

        monkeypatch.setattr(password_hashing, "verify_password", verify)
        task = asyncio.create_task(
            client.post(
                _ROTATE, json={"current_password": STAFF_FIXTURE, "new_password": _NEW_PASSWORD}
            )
        )
        try:
            await asyncio.wait_for(verified.wait(), 3)
            if change == "logout":
                assert await state.session_store.discard(client.cookies["session_id"])
            elif change == "expiry":
                now += timedelta(minutes=31)
            elif change == "refresh":
                now += timedelta(minutes=10)
                await apply_runtime_session_config(state, 5, 8)
            else:
                with Session(state.db_engine) as db:
                    row = db.get(AdminUser, ids["willow"])
                    assert row is not None
                    if change == "role":
                        row.role = AdminRole.AUDITOR
                        row.version += 1
                    elif change == "status":
                        row.active = False
                    else:
                        row.password_hash = competing_hash
                    db.commit()
        finally:
            resume.set()
            reply = await task
        assert reply.status_code == expected
        assert reply.headers["Cache-Control"] == "no-store"
        detail = (
            "Account state changed. Reload and try again."
            if expected == 409
            else "Authentication required"
        )
        assert reply.json() == {"detail": detail}
        with Session(state.db_engine) as db:
            row = db.get(AdminUser, ids["willow"])
            assert row is not None and row.session_generation == 1
            assert not real_verify(_NEW_PASSWORD, row.password_hash)
            audits = db.exec(
                select(AuditLog).where(AuditLog.action == "admin.password.change")
            ).all()
            assert len(audits) == 1 and audits[0].outcome == "denied"


@pytest.mark.asyncio
async def test_rotation_invalidates_login_that_verified_the_old_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A competing sign-in cannot publish a session from a previous credential generation."""
    async with (
        account_listener(tmp_path / "rotation-login.sqlite", {"willow": AdminRole.ADMIN}) as (
            admin,
            ids,
        ),
        staff_client(admin, "willow") as client,
    ):
        loop = asyncio.get_running_loop()
        verified = asyncio.Event()
        resume = Event()
        real_verify = password_hashing.verify_password
        intercept = True

        def verify(password: str, phc: str) -> bool:
            """Pause the first verification while the rotation completes independently."""
            nonlocal intercept
            result = real_verify(password, phc)
            if intercept:
                intercept = False
                loop.call_soon_threadsafe(verified.set)
                assert resume.wait(5)
            return result

        monkeypatch.setattr(password_hashing, "verify_password", verify)
        task = asyncio.create_task(
            admin.client.post(
                "/api/admin/auth/login", json={"username": "willow", "password": STAFF_FIXTURE}
            )
        )
        try:
            await asyncio.wait_for(verified.wait(), 3)
            rotated = await client.post(
                _ROTATE, json={"current_password": STAFF_FIXTURE, "new_password": _NEW_PASSWORD}
            )
            assert rotated.status_code == 204
        finally:
            resume.set()
            rejected = await task
        assert rejected.status_code == 401 and not rejected.cookies
        with Session(admin.app.state.db_engine) as db:
            row = db.get(AdminUser, ids["willow"])
            assert row is not None and row.session_generation == 2
        async with staff_client(admin, "willow", password=_NEW_PASSWORD) as fresh:
            assert (await fresh.get("/api/grants/")).status_code == 200


@pytest.mark.asyncio
async def test_failed_rotation_never_renews_idle_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use a fake clock to ensure rejection preserves the original idle deadline."""
    now = datetime.now(UTC)

    class Clock:
        """Supply a controlled session time throughout this scenario."""

        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            """Return the fixture's current instant."""
            return now.astimezone(tz)

    monkeypatch.setattr(session_middleware, "datetime", Clock)
    async with (
        account_listener(tmp_path / "rotation-idle.sqlite", {"willow": AdminRole.AUDITOR}) as (
            admin,
            _,
        ),
        staff_client(admin, "willow") as client,
    ):
        state = admin.app.state
        cookie = client.cookies["session_id"]
        first_activity = now
        now += timedelta(minutes=state.session_config.idle_minutes - 1)
        reply = await client.post(
            _ROTATE, json={"current_password": STAFF_FIXTURE, "new_password": "short"}
        )
        assert reply.status_code == 422
        assert state.session_store.get(cookie).last_activity_utc == first_activity
        now += timedelta(minutes=1)
        assert (await client.get("/api/grants/")).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("old", [None, "invalid unicode", "error"])
async def test_rotation_sanitizes_credential_processing_errors(
    tmp_path: Path,
    old: str | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Keep distinct read and verification failure classes safe and state-preserving."""
    async with (
        account_listener(
            tmp_path / "rotation-processing.sqlite", {"willow": AdminRole.AUDITOR}
        ) as (admin, _),
        staff_client(admin, "willow") as client,
    ):
        engine = admin.app.state.db_engine

        def fail_read(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            """Fail credential snapshots without changing hash-free lookup behavior."""
            if "FROM adminuser" in sql and "password_hash" in sql:
                raise OperationalError(
                    "private query", {"bound": "synthetic-diagnostic"}, Exception()
                )

        def fail_verify(_candidate: str, _hash: str) -> bool:
            """Return no credential result for an unexpected worker-side error."""
            raise ValueError("synthetic-diagnostic")

        if old is None:
            event.listen(engine, "before_cursor_execute", fail_read)
        elif old == "error":
            monkeypatch.setattr(password_hashing, "verify_password", fail_verify)
        try:
            candidate = "\ud800" if old == "invalid unicode" else STAFF_FIXTURE
            reply = await client.post(
                _ROTATE,
                headers={"Content-Type": "application/json"},
                # The JSON encoder preserves the synthetic invalid code point as an escape.
                content=json.dumps({"current_password": candidate, "new_password": _NEW_PASSWORD}),
            )
        finally:
            if old is None:
                event.remove(engine, "before_cursor_execute", fail_read)
        assert reply.status_code == (422 if old == "invalid unicode" else 503)
        assert (
            "synthetic-diagnostic" not in reply.text and "synthetic-diagnostic" not in caplog.text
        )
        assert (await client.get("/api/grants/")).status_code == 200


@pytest.mark.asyncio
async def test_rotation_rolls_back_when_audit_is_unavailable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed rotation preserves both the credential and active sessions."""
    async with (
        account_listener(
            tmp_path / "rotation-audit-rollback.sqlite", {"willow": AdminRole.VIEWER}
        ) as (
            admin,
            ids,
        ),
        staff_client(admin, "willow") as client,
        staff_client(admin, "willow") as other,
    ):
        engine = admin.app.state.db_engine

        def fail(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            """Allow account IO but make the required audit write unavailable."""
            if "INSERT INTO audit_log" in sql:
                raise OperationalError(
                    "private query", {"bound": "synthetic-storage-diagnostic"}, Exception()
                )

        event.listen(engine, "before_cursor_execute", fail)
        try:
            reply = await client.post(
                _ROTATE, json={"current_password": STAFF_FIXTURE, "new_password": _NEW_PASSWORD}
            )
        finally:
            event.remove(engine, "before_cursor_execute", fail)
        assert reply.status_code == 503
        assert reply.json() == {"detail": "Account operation temporarily unavailable. Try again."}
        assert "synthetic-storage-diagnostic" not in caplog.text
        assert (await client.get("/api/grants/")).status_code == 200
        assert (await other.get("/api/grants/")).status_code == 200
        with Session(engine) as db:
            row = db.get(AdminUser, ids["willow"])
            assert row is not None and row.session_generation == 1
            assert password_hashing.verify_password(STAFF_FIXTURE, row.password_hash)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", list(AdminRole))
async def test_rotation_revokes_every_old_generation(tmp_path: Path, role: AdminRole) -> None:
    """Every active staff role can replace an exact legacy password, including across stores."""
    path = tmp_path / "rotation.sqlite"
    legacy = "  Ré\n "
    async with account_listener(path, {"willow": role}) as (admin, ids):
        account_id = ids["willow"]
        engine = admin.app.state.db_engine
        with Session(engine) as db:
            row = db.get(AdminUser, account_id)
            assert row is not None
            row.password_hash = hash_password(legacy)
            db.commit()
        async with (
            listeners(path) as (independent, _),
            staff_client(admin, "willow", password=legacy) as initiator,
            staff_client(admin, "willow", password=legacy) as peer,
            staff_client(independent, "willow", password=legacy) as remote_peer,
        ):
            with Session(engine) as db:
                row = db.get(AdminUser, account_id)
                assert row is not None
                history = row.last_login_utc
                revision = row.version
            rotated = await initiator.post(
                _ROTATE, json={"current_password": legacy, "new_password": _NEW_PASSWORD}
            )
            assert rotated.status_code == 204
            assert (await peer.get("/api/grants/")).status_code == 401
            assert (await remote_peer.get("/api/grants/")).status_code == 401
            with Session(engine) as db:
                row = db.get(AdminUser, account_id)
                assert (
                    row is not None and row.session_generation == 2 and row.version == revision + 1
                )
                assert row.last_login_utc == history and row.role == role
                event = db.exec(
                    select(AuditLog).where(AuditLog.action == "admin.password.change")
                ).one()
                assert event.actor == "willow" and event.target_id == str(account_id)
                assert event.role_snapshot == role.value and event.outcome == "success"
                assert event.meta == {
                    "actor_id": str(account_id),
                    "target_username": "willow",
                    "changed_fields": ["password"],
                }
            old = await admin.client.post(
                "/api/admin/auth/login", json={"username": "willow", "password": legacy}
            )
            assert old.status_code == 401 and not old.cookies
            async with staff_client(admin, "willow", password=_NEW_PASSWORD) as fresh:
                assert (await fresh.get("/api/grants/")).status_code == 200


@pytest.mark.asyncio
async def test_rotation_budget_is_shared_across_cookie_jars(tmp_path: Path) -> None:
    """Repeated incorrect current credentials are limited by the staff account."""
    async with (
        account_listener(tmp_path / "rotation-budget.sqlite", {"willow": AdminRole.AUDITOR}) as (
            admin,
            _,
        ),
        staff_client(admin, "willow") as first,
        staff_client(admin, "willow") as second,
    ):
        for index in range(5):
            client = first if index % 2 == 0 else second
            denied = await client.post(
                _ROTATE,
                json={"current_password": "incorrect current", "new_password": _NEW_PASSWORD},
            )
            assert denied.status_code == 422
            assert denied.json() == {"detail": "Current password is incorrect."}
        throttled = await second.post(
            _ROTATE, json={"current_password": STAFF_FIXTURE, "new_password": _NEW_PASSWORD}
        )
        assert throttled.status_code == 429
        assert throttled.json() == {"detail": "Too many credential attempts. Try again later."}
        assert 1 <= int(throttled.headers["Retry-After"]) <= 60
        assert (await first.get("/api/grants/")).status_code == 200
        assert (await second.get("/api/grants/")).status_code == 200
