# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify durable revocation ownership using independently checked-out connections."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlmodel import Session

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.persistence.captive_revoke_repository import (
    claim_job,
    due_job_ids,
    finish_job,
    has_revocation_fence,
)
from captive_portal.persistence.database import create_listener_engine, init_db

_MAC = "AA:BB:CC:DD:EE:FF"


@pytest.mark.parametrize("valid_grant", [GrantStatus.ACTIVE, GrantStatus.PENDING])
def test_cleanup_stays_dormant_while_newer_same_device_access_exists(
    tmp_path: Path, valid_grant: GrantStatus
) -> None:
    """Revalidate both live grants and in-flight admissions inside the claim transaction."""
    engine = create_listener_engine(f"sqlite:///{tmp_path / 'newer.sqlite'}")
    now = datetime.now(UTC)
    job_id = uuid4()
    try:
        init_db(engine)
        with Session(engine) as session:
            session.add(CaptiveRevokeJob(id=job_id, mac=_MAC, target_json="{}", due_utc=now))
            session.add(
                AccessGrant(
                    mac=_MAC,
                    device_id=_MAC,
                    start_utc=now,
                    end_utc=now + timedelta(minutes=5),
                    status=valid_grant,
                    reservation_deadline_utc=(
                        now + timedelta(seconds=20) if valid_grant == GrantStatus.PENDING else None
                    ),
                )
            )
            session.commit()
        assert due_job_ids(engine, now) == []
        assert claim_job(engine, job_id, now) is None
        later = now + timedelta(minutes=7)
        assert due_job_ids(engine, later) == [job_id]
        assert claim_job(engine, job_id, later) is not None
    finally:
        engine.dispose()


def test_expired_worker_cannot_remove_the_restarted_workers_device_fence(tmp_path: Path) -> None:
    """A late result cannot clear another process's claim or unlock same-MAC admission."""
    url = f"sqlite:///{tmp_path / 'ownership.sqlite'}"
    first, second = create_listener_engine(url), create_listener_engine(url)
    now = datetime.now(UTC)
    job_id = uuid4()
    try:
        init_db(first)
        with Session(first) as session:
            session.add(CaptiveRevokeJob(id=job_id, mac=_MAC, target_json="{}", due_utc=now))
            session.commit()
        old = claim_job(first, job_id, now)
        assert old is not None
        assert claim_job(second, job_id, now) is None
        later = now + timedelta(seconds=21)
        current = claim_job(second, job_id, later)
        assert current is not None and current.claim != old.claim
        assert finish_job(first, old, confirmed=True, now=later) is None
        with Session(second) as session:
            assert has_revocation_fence(session, _MAC)
        assert finish_job(second, current, confirmed=True, now=later) == 0
        with Session(first) as session:
            assert not has_revocation_fence(session, _MAC)
    finally:
        first.dispose()
        second.dispose()


@pytest.mark.parametrize("timed_out", [False, True])
def test_failing_batch_does_not_starve_later_jobs(tmp_path: Path, timed_out: bool) -> None:
    """Keep fences but rotate 50 older failures behind the next healthy device."""
    engine = create_listener_engine(f"sqlite:///{tmp_path / 'retry-order.sqlite'}")
    now = datetime.now(UTC)
    old = [
        CaptiveRevokeJob(
            id=uuid4(), mac=f"AA:BB:CC:DD:EE:{index:02X}", target_json="{}", due_utc=now
        )
        for index in range(50)
    ]
    later = now + timedelta(seconds=1)
    healthy = CaptiveRevokeJob(id=uuid4(), mac=_MAC, target_json="{}", due_utc=later)
    try:
        init_db(engine)
        with Session(engine, expire_on_commit=False) as session:
            session.add_all([*old, healthy])
            session.commit()
        assert set(due_job_ids(engine, later)) == {job.id for job in old}
        later += timedelta(seconds=1)
        for job in old:
            claim = claim_job(engine, job.id, later)
            assert claim is not None
            if not timed_out:
                assert finish_job(engine, claim, confirmed=False, now=later) == 0
        due = later + timedelta(seconds=21)
        assert due_job_ids(engine, due)[0] == healthy.id
        with Session(engine) as session:
            assert has_revocation_fence(session, old[0].mac)
    finally:
        engine.dispose()


def test_confirmed_cleanup_removes_only_its_abandoned_pending_grant(tmp_path: Path) -> None:
    """A restart leaves no permanently pending row once controller cleanup succeeds."""
    engine = create_listener_engine(f"sqlite:///{tmp_path / 'abandoned.sqlite'}")
    now = datetime.now(UTC)
    grant_ids = (uuid4(), uuid4())
    try:
        init_db(engine)
        with Session(engine) as session:
            for grant_id in grant_ids:
                session.add(
                    AccessGrant(
                        id=grant_id,
                        mac=_MAC,
                        device_id=_MAC,
                        start_utc=now,
                        end_utc=now + timedelta(minutes=5),
                        reservation_deadline_utc=now,
                    )
                )
            session.add(CaptiveRevokeJob(id=grant_ids[0], mac=_MAC, target_json="{}", due_utc=now))
            session.commit()
        claim = claim_job(engine, grant_ids[0], now)
        assert claim is not None
        assert finish_job(engine, claim, confirmed=True, now=now) == 0
        with Session(engine) as session:
            assert session.get(AccessGrant, grant_ids[0]) is None
            assert session.get(AccessGrant, grant_ids[1]) is not None
    finally:
        engine.dispose()
