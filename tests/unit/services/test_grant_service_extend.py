# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Test grant extension logic (US2: Admin manages access grants)."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import get_ident
from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlmodel import Session

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.audit_log import AuditLog
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.persistence.database import create_listener_engine, init_db
from captive_portal.persistence.repositories import AccessGrantRepository
from captive_portal.services.audit_service import AuditService
from captive_portal.services.grant_service import (
    GrantOperationError,
    GrantService,
)


def _make_grant(
    session: Session,
    *,
    mac: str = "AA:BB:CC:DD:EE:01",
    status: GrantStatus = GrantStatus.ACTIVE,
    end_utc: datetime | None = None,
) -> AccessGrant:
    """Create and persist a grant for testing."""
    base = datetime.now(UTC)
    grant = AccessGrant(
        device_id=mac,
        mac=mac,
        start_utc=base - timedelta(hours=1),
        end_utc=end_utc or (base + timedelta(hours=1)),
        status=status,
    )
    session.add(grant)
    session.commit()
    session.refresh(grant)
    return grant


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["extend", "revoke", "admin_audit", "guest_audit"])
async def test_sqlite_write_wait_does_not_stall_requests(tmp_path: Path, operation: str) -> None:
    """The loop stays runnable while another SQLite connection owns the write lock."""
    engine = create_listener_engine(f"sqlite:///{tmp_path / 'portal.sqlite'}")
    init_db(engine)
    loop = asyncio.get_running_loop()
    loop_thread = get_ident()
    attempting_write = asyncio.Event()

    def observe_write_lock(*args: object) -> None:
        """Signal the event loop before a worker attempts the competing write."""
        if args[2] == "BEGIN IMMEDIATE" or str(args[2]).startswith("INSERT INTO audit_log"):
            # Fail directly rather than blocking the test's event loop in SQLite.
            assert get_ident() != loop_thread
            loop.call_soon_threadsafe(attempting_write.set)

    try:
        with Session(engine) as session, engine.connect() as blocker:
            grant = _make_grant(session)
            grant_id, original_end = grant.id, grant.end_utc
            session.rollback()
            blocker.exec_driver_sql("BEGIN IMMEDIATE")
            event.listen(engine, "before_cursor_execute", observe_write_lock)
            service = GrantService(session)
            async with asyncio.TaskGroup() as tasks:
                pending: asyncio.Task[AuditLog] | asyncio.Task[AccessGrant]
                if operation == "admin_audit":
                    audit = tasks.create_task(
                        AuditService(session).log_admin_action(uuid4(), "extend_grant")
                    )
                    pending = audit
                elif operation == "guest_audit":
                    audit = tasks.create_task(
                        AuditService(session).log("guest", "voucher.redeem", "error")
                    )
                    pending = audit
                else:
                    mutation = tasks.create_task(
                        service.extend(grant_id, 5)
                        if operation == "extend"
                        else service.revoke(grant_id)
                    )
                    pending = mutation
                try:
                    await asyncio.wait_for(attempting_write.wait(), timeout=2)
                    assert not pending.done()
                finally:
                    blocker.rollback()

            if operation == "admin_audit":
                assert audit.result().action == "extend_grant"
            elif operation == "guest_audit":
                assert audit.result().outcome == "error"
            elif operation == "extend":
                assert mutation.result().end_utc == original_end + timedelta(minutes=5)
            else:
                assert mutation.result().status == GrantStatus.REVOKED
    finally:
        engine.dispose()


class TestGrantServiceExtend:
    """Test GrantService.extend() method."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("confirmed", [False, True])
    async def test_cannot_extend_during_or_after_pinned_revoke(
        self, db_session: Session, confirmed: bool
    ) -> None:
        """Do not reactivate local access during or after device-wide revocation."""
        grant = _make_grant(db_session)
        now = datetime.now(UTC)
        db_session.add(
            CaptiveRevokeJob(
                id=grant.id,
                mac=grant.mac,
                target_json="",
                due_utc=now,
                expiry=True,
                claim=None if confirmed else uuid4(),
                confirmed_utc=now if confirmed else None,
            )
        )
        db_session.commit()
        with pytest.raises(GrantOperationError, match="revocation"):
            await GrantService(db_session).extend(grant.id, additional_minutes=30)

    @pytest.mark.asyncio
    async def test_extend_grant_increases_end_utc(self, db_session: Session) -> None:
        """Extend grant adds minutes to end_utc (ceiled to minute precision)."""
        grant = _make_grant(db_session, mac="AA:BB:CC:DD:EE:01")
        original_end = grant.end_utc

        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        result = await svc.extend(grant.id, additional_minutes=60)

        expected = original_end + timedelta(minutes=60)
        assert result.end_utc >= expected
        assert result.end_utc.second == 0
        assert result.end_utc.microsecond == 0

    @pytest.mark.asyncio
    async def test_extend_grant_updates_updated_utc(self, db_session: Session) -> None:
        """Extend updates grant.updated_utc to current timestamp."""
        grant = _make_grant(db_session, mac="AA:BB:CC:DD:EE:02")
        now = datetime.now(UTC)

        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        result = await svc.extend(grant.id, additional_minutes=30, current_time=now)
        # SQLite strips tzinfo; compare naive values
        assert result.updated_utc.replace(tzinfo=None) == now.replace(tzinfo=None)

    @pytest.mark.asyncio
    async def test_extend_grant_persists_changes(self, db_session: Session) -> None:
        """Extend commits updated grant to repository."""
        grant = _make_grant(db_session, mac="AA:BB:CC:DD:EE:03")
        original_end = grant.end_utc

        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        await svc.extend(grant.id, additional_minutes=60)

        fetched = repo.get_by_id(grant.id)
        assert fetched is not None
        assert fetched.end_utc > original_end

    @pytest.mark.asyncio
    async def test_extend_expired_grant_reactivates(self, db_session: Session) -> None:
        """Extend expired grant transitions status EXPIRED -> ACTIVE."""
        grant = _make_grant(
            db_session,
            mac="AA:BB:CC:DD:EE:04",
            status=GrantStatus.EXPIRED,
        )
        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        result = await svc.extend(grant.id, additional_minutes=60)
        assert result.status == GrantStatus.ACTIVE

    @pytest.mark.asyncio
    async def test_extend_revoked_grant_fails(self, db_session: Session) -> None:
        """Extend revoked grant raises exception (cannot revive revoked)."""
        grant = _make_grant(
            db_session,
            mac="AA:BB:CC:DD:EE:05",
            status=GrantStatus.REVOKED,
        )
        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        with pytest.raises(GrantOperationError):
            await svc.extend(grant.id, additional_minutes=60)
