# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Test grant revocation logic (US2: Admin manages access grants)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import Session, create_engine

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.persistence.database import init_db
from captive_portal.persistence.repositories import AccessGrantRepository
from captive_portal.services.grant_service import GrantService


def _make_grant(
    session: Session,
    *,
    mac: str = "AA:BB:CC:DD:EE:01",
    status: GrantStatus = GrantStatus.ACTIVE,
) -> AccessGrant:
    """Create and persist a grant for testing."""
    base = datetime.now(UTC)
    grant = AccessGrant(
        device_id=mac,
        mac=mac,
        start_utc=base - timedelta(hours=1),
        end_utc=base + timedelta(hours=1),
        status=status,
    )
    session.add(grant)
    session.commit()
    session.refresh(grant)
    return grant


@pytest.mark.asyncio
@pytest.mark.parametrize("already_revoked", [False, True])
async def test_local_revoke_returns_connection_before_controller_work(
    tmp_path: Path, already_revoked: bool
) -> None:
    """A sole pool connection must be available to the following revocation worker."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'revoke-pool.sqlite'}",
        pool_size=1,
        max_overflow=0,
        pool_timeout=0,
    )
    try:
        init_db(engine)
        with Session(engine) as request:
            grant = _make_grant(
                request, status=GrantStatus.REVOKED if already_revoked else GrantStatus.ACTIVE
            )
            grant_id = grant.id
            request.rollback()
            revoked = await GrantService(request).revoke(grant_id)
            assert revoked.id == grant_id and revoked.status == GrantStatus.REVOKED
            with Session(engine) as worker:
                saved = worker.get(AccessGrant, grant_id)
                assert saved is not None and saved.status == GrantStatus.REVOKED
    finally:
        engine.dispose()


class TestGrantServiceRevoke:
    """Test GrantService.revoke() method."""

    @pytest.mark.asyncio
    async def test_pinned_job_is_due_when_local_revocation_commits(
        self, db_session: Session
    ) -> None:
        """A restart before the HTTP handler sends the revoke must not delay cleanup."""
        grant = _make_grant(db_session)
        grant_id = grant.id
        now = datetime.now(UTC)
        db_session.add(
            CaptiveRevokeJob(
                id=grant_id, mac=grant.mac, target_json="{}", due_utc=grant.end_utc, expiry=True
            )
        )
        db_session.commit()
        await GrantService(db_session).revoke(grant_id, current_time=now)
        with Session(db_session.get_bind()) as reader:
            job = reader.get(CaptiveRevokeJob, grant_id)
            assert job is not None and job.due_utc.replace(tzinfo=UTC) == now

    @pytest.mark.asyncio
    async def test_revoke_active_grant_transitions_to_revoked(self, db_session: Session) -> None:
        """Revoke active grant transitions status ACTIVE -> REVOKED."""
        grant = _make_grant(db_session, mac="AA:BB:CC:DD:EE:01")
        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        result = await svc.revoke(grant.id)
        assert result.status == GrantStatus.REVOKED

    @pytest.mark.asyncio
    async def test_revoke_pending_grant_transitions_to_revoked(self, db_session: Session) -> None:
        """Revoke pending grant transitions status PENDING -> REVOKED."""
        grant = _make_grant(db_session, mac="AA:BB:CC:DD:EE:02", status=GrantStatus.PENDING)
        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        result = await svc.revoke(grant.id)
        assert result.status == GrantStatus.REVOKED

    @pytest.mark.asyncio
    async def test_revoke_expired_grant_succeeds(self, db_session: Session) -> None:
        """Revoke expired grant transitions status to REVOKED without error."""
        grant = _make_grant(db_session, mac="AA:BB:CC:DD:EE:03", status=GrantStatus.EXPIRED)
        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        result = await svc.revoke(grant.id)
        assert result.status == GrantStatus.REVOKED

    @pytest.mark.asyncio
    async def test_revoke_already_revoked_idempotent(self, db_session: Session) -> None:
        """Revoke already-revoked grant is idempotent (no error)."""
        grant = _make_grant(db_session, mac="AA:BB:CC:DD:EE:04", status=GrantStatus.REVOKED)
        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        result = await svc.revoke(grant.id)
        assert result.status == GrantStatus.REVOKED

    @pytest.mark.asyncio
    async def test_revoke_updates_updated_utc(self, db_session: Session) -> None:
        """Revoke sets grant.updated_utc to current timestamp."""
        grant = _make_grant(db_session, mac="AA:BB:CC:DD:EE:05")
        now = datetime.now(UTC)

        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        result = await svc.revoke(grant.id, current_time=now)
        # SQLite strips tzinfo; compare naive values
        assert result.updated_utc.replace(tzinfo=None) == now.replace(tzinfo=None)

    @pytest.mark.asyncio
    async def test_revoke_persists_changes(self, db_session: Session) -> None:
        """Revoke commits updated grant to repository."""
        grant = _make_grant(db_session, mac="AA:BB:CC:DD:EE:06")
        grant_id = grant.id

        repo = AccessGrantRepository(db_session)
        svc = GrantService(session=db_session, grant_repo=repo)
        await svc.revoke(grant_id)

        fetched = repo.get_by_id(grant_id)
        assert fetched is not None
        assert fetched.status == GrantStatus.REVOKED
