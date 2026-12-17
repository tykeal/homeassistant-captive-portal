# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify credential admission and transaction failure on the real admin listener."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select
from starlette.requests import ClientDisconnect

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from captive_portal.security import password_hashing
from tests.integration.admin_account_harness import STAFF_FIXTURE, account_listener, staff_client

_LOGIN = "/api/admin/auth/login"
_BOOTSTRAP = "/api/admin/auth/bootstrap"
_ACCOUNTS = "/api/admin/accounts"


@pytest.mark.asyncio
async def test_login_body_disconnect_is_a_safe_denial(tmp_path: Path) -> None:
    """Audit the fixed reason when the peer disconnects before the body is complete."""
    async with account_listener(tmp_path / "disconnect.sqlite", {}) as (admin, _):

        async def disconnected() -> AsyncIterator[bytes]:
            """Produce a partial JSON body then signal the disconnect."""
            yield b'{"username":"private-synthetic'
            raise ClientDisconnect

        reply = await admin.client.post(
            _LOGIN,
            headers={"Content-Type": "application/json", "Content-Length": "1024"},
            content=disconnected(),
        )
        assert reply.status_code == 422 and "private-synthetic" not in reply.text
        assert not reply.cookies


@pytest.mark.asyncio
async def test_missing_login_engine_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fail closed if listener storage and therefore denial audit are unavailable."""
    async with account_listener(tmp_path / "missing.sqlite", {}) as (admin, _):
        with monkeypatch.context() as scoped:
            scoped.setattr(admin.app.state, "db_engine", None)
            reply = await admin.client.post(
                _LOGIN, json={"username": "willow", "password": STAFF_FIXTURE}
            )
        assert reply.status_code == 503 and not reply.cookies
        assert "Account denial audit unavailable" in caplog.text


@pytest.mark.asyncio
async def test_bootstrap_unexpected_worker_error_sanitizes_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No worker exception text may reach bootstrap consumers or logs."""
    async with account_listener(tmp_path / "hash-fail.sqlite", {}) as (admin, _):

        def fail(_password: str) -> str:
            """Simulate an unexpected worker-side failure."""
            raise RuntimeError("diagnostic-sentinel")

        monkeypatch.setattr(password_hashing, "hash_password", fail)
        reply = await admin.client.post(
            _BOOTSTRAP,
            json={"username": "willow", "email": "willow@example.com", "password": STAFF_FIXTURE},
        )
        assert reply.status_code == 503 and not reply.cookies
        assert "diagnostic-sentinel" not in reply.text and "diagnostic-sentinel" not in caplog.text
        with Session(admin.app.state.db_engine) as db:
            assert db.exec(select(AdminUser)).first() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", [_LOGIN, _BOOTSTRAP, _ACCOUNTS])
async def test_storage_read_failure_uses_fixed_detail(
    tmp_path: Path, operation: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Keep SQL details out of diagnostics and deny when an account read fails."""
    async with (
        account_listener(tmp_path / "read-fail.sqlite", {"willow": AdminRole.ADMIN}) as (admin, _),
        staff_client(admin, "willow") as client,
    ):
        engine = admin.app.state.db_engine

        def fail_read(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            """Fail the route's account query, not the eligibility projection."""
            if "FROM adminuser" in sql and ("password_hash" in sql or " LIMIT " in sql):
                raise OperationalError("private query", {"bound": "sql-sentinel"}, Exception())

        event.listen(engine, "before_cursor_execute", fail_read)
        try:
            if operation == _ACCOUNTS:
                reply = await client.get(operation)
            else:
                data = {"username": "willow", "password": STAFF_FIXTURE}
                if operation == _BOOTSTRAP:
                    data["email"] = "willow@example.com"
                reply = await admin.client.post(operation, json=data)
        finally:
            event.remove(engine, "before_cursor_execute", fail_read)
        assert reply.status_code == 503
        assert reply.json() == {"detail": "Account operation temporarily unavailable. Try again."}
        assert "sql-sentinel" not in reply.text and "sql-sentinel" not in caplog.text
        assert not reply.cookies


@pytest.mark.asyncio
async def test_login_unencodable_input_and_verifier_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Deny unencodable strings and sanitize verifier failures separately."""
    async with account_listener(tmp_path / "unencodable.sqlite", {"willow": AdminRole.ADMIN}) as (
        admin,
        _,
    ):
        for body in (
            rb'{"username":"\ud800","password":"synthetic"}',
            rb'{"username":"willow","password":"\ud800"}',
        ):
            reply = await admin.client.post(
                _LOGIN, headers={"Content-Type": "application/json"}, content=body
            )
            assert reply.status_code == 401
            assert reply.json() == {"detail": "Invalid username or password"}

        def fail(_password: str, _phc: str) -> bool:
            """Raise an internal verifier failure with private diagnostic text."""
            raise ValueError("verifier-sentinel")

        monkeypatch.setattr(password_hashing, "verify_password", fail)
        reply = await admin.client.post(
            _LOGIN, json={"username": "willow", "password": STAFF_FIXTURE}
        )
        assert reply.status_code == 503
        assert "verifier-sentinel" not in reply.text and "verifier-sentinel" not in caplog.text


@pytest.mark.asyncio
async def test_verified_login_denies_changed_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recheck the credential under the writer after concurrent state change."""
    async with account_listener(tmp_path / "stale-login.sqlite", {"willow": AdminRole.ADMIN}) as (
        admin,
        ids,
    ):
        engine = admin.app.state.db_engine
        loop = asyncio.get_running_loop()
        verified = asyncio.Event()
        resume = Event()
        real_verify = password_hashing.verify_password
        new_hash = password_hashing.hash_password("different synthetic reference credential")

        def verify(password: str, phc: str) -> bool:
            """Pause after successful verification against the old snapshot."""
            result = real_verify(password, phc)
            loop.call_soon_threadsafe(verified.set)
            assert resume.wait(5)
            return result

        monkeypatch.setattr(password_hashing, "verify_password", verify)
        task = asyncio.create_task(
            admin.client.post(_LOGIN, json={"username": "willow", "password": STAFF_FIXTURE})
        )
        try:
            await asyncio.wait_for(verified.wait(), 3)
            with Session(engine) as db:
                staff = db.get(AdminUser, ids["willow"])
                assert staff is not None
                staff.password_hash = new_hash
                db.commit()
        finally:
            resume.set()
            reply = await task
        assert reply.status_code == 401 and not reply.cookies
        with Session(engine) as db:
            staff = db.get(AdminUser, ids["willow"])
            assert staff is not None and staff.last_login_utc is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_commit", [False, True])
async def test_login_cancellation_never_leaves_an_unreturned_session(
    tmp_path: Path, fail_commit: bool
) -> None:
    """Cancel an admitted response while the owning thread is in the transaction."""
    async with account_listener(tmp_path / "cancelled.sqlite", {"willow": AdminRole.ADMIN}) as (
        admin,
        ids,
    ):
        engine = admin.app.state.db_engine
        store = admin.app.state.session_store
        loop = asyncio.get_running_loop()
        committing = asyncio.Event()
        resume = Event()

        def pause(_conn: Any) -> None:
            """Keep the request in its critical section until cancellation is observed."""
            loop.call_soon_threadsafe(committing.set)
            assert resume.wait(5)
            if fail_commit:
                raise OperationalError("private query", {}, Exception())

        event.listen(engine, "commit", pause)
        task = asyncio.create_task(
            admin.client.post(_LOGIN, json={"username": "willow", "password": STAFF_FIXTURE})
        )
        try:
            await asyncio.wait_for(committing.wait(), 3)
            assert task.cancel()
            await asyncio.sleep(0)
        finally:
            resume.set()
            try:
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                event.remove(engine, "commit", pause)
        assert not store._sessions
        assert not admin.client.cookies
        with Session(engine) as db:
            staff = db.get(AdminUser, ids["willow"])
            assert staff is not None
            audit = db.exec(select(AuditLog).where(AuditLog.action == "admin.login")).all()
            if fail_commit:
                assert staff.last_login_utc is None and not audit
            else:
                assert staff.last_login_utc is not None
                assert len(audit) == 1
                assert audit[0].outcome == "success" and audit[0].target_id == str(staff.id)
