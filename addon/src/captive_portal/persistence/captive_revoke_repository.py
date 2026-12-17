# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""SQLite ownership fences for deferred, device-scoped revocation."""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import or_
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Mapped, aliased
from sqlalchemy.sql.elements import BindParameter
from sqlalchemy.sql.selectable import Exists
from sqlmodel import Session, col, select
from sqlmodel.sql.expression import SelectOfScalar

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob

REVOKE_SECONDS = 12
_OWNER_LIFETIME = timedelta(seconds=20)


def revocation_fence(mac: str | BindParameter[str]) -> Exists:
    """Keep admission fenced until cleanup is confirmed, even between attempts."""
    return (
        select(CaptiveRevokeJob.id)
        .where(col(CaptiveRevokeJob.mac) == mac, col(CaptiveRevokeJob.claim).is_not(None))
        .exists()
    )


def has_revocation_fence(session: Session, mac: str) -> bool:
    """Prevent same-device dispatch until the claimed revocation is acknowledged."""
    return session.exec(select(revocation_fence(mac))).one()


def _other_owners(
    mac: str | Mapped[str], job_id: UUID | Mapped[UUID], now: datetime
) -> SelectOfScalar[UUID]:
    """Find another device revoke with live I/O ownership, not a retained fence."""
    other_job = aliased(CaptiveRevokeJob)
    return select(other_job.id).where(
        col(other_job.mac) == mac,
        col(other_job.id) != job_id,
        col(other_job.claim_until) > now,
    )


def due_job_ids(engine: Engine, now: datetime, *, limit: int = 50) -> list[UUID]:
    """Find a bounded batch without acquiring the writer lock on idle passes."""
    other_owner = (
        _other_owners(col(CaptiveRevokeJob.mac), col(CaptiveRevokeJob.id), now)
        .correlate(CaptiveRevokeJob)
        .exists()
    )
    with Session(engine) as session:
        return list(
            session.exec(
                select(CaptiveRevokeJob.id)
                .where(
                    col(CaptiveRevokeJob.due_utc) <= now,
                    col(CaptiveRevokeJob.confirmed_utc).is_(None),
                    or_(
                        col(CaptiveRevokeJob.claim_until).is_(None),
                        col(CaptiveRevokeJob.claim_until) <= now,
                    ),
                    ~other_owner,
                    ~_live_grants(col(CaptiveRevokeJob.mac), now)
                    .correlate(CaptiveRevokeJob)
                    .exists(),
                )
                .order_by(col(CaptiveRevokeJob.due_utc), col(CaptiveRevokeJob.id))
                .limit(limit)
            ).all()
        )


def _live_grants(mac: str | Mapped[str], now: datetime) -> SelectOfScalar[UUID]:
    """Find live authorization; treating the job's own live lease as a fence too."""
    pinned = aliased(CaptiveRevokeJob)
    expiry_pin = (
        select(pinned.id)
        .where(
            col(pinned.id) == col(AccessGrant.id),
            col(pinned.expiry).is_(True),
            col(pinned.confirmed_utc).is_(None),
        )
        .correlate(AccessGrant)
        .exists()
    )
    return select(AccessGrant.id).where(
        col(AccessGrant.mac) == mac,
        or_(
            (col(AccessGrant.status) == GrantStatus.ACTIVE) & (col(AccessGrant.end_utc) > now),
            (col(AccessGrant.status) == GrantStatus.PENDING)
            & or_(
                col(AccessGrant.reservation_deadline_utc) > now,
                col(AccessGrant.reservation_deadline_utc).is_(None)
                & (col(AccessGrant.end_utc) > now)
                & or_(col(AccessGrant.controller_grant_id).is_not(None), expiry_pin),
            ),
        ),
    )


def claim_job(engine: Engine, job_id: UUID, now: datetime) -> CaptiveRevokeJob | None:
    """Own one device revoke before I/O, under the same lock as captive reservation."""
    with Session(engine, expire_on_commit=False) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        job = session.get(CaptiveRevokeJob, job_id)
        if (
            job is None
            or job.confirmed_utc is not None
            or job.due_utc.replace(tzinfo=UTC) > now
            or (job.claim_until is not None and job.claim_until.replace(tzinfo=UTC) > now)
        ):
            return None
        live = session.exec(_live_grants(job.mac, now).limit(1)).first()
        if (
            live is not None
            or session.exec(select(_other_owners(job.mac, job.id, now).exists())).one()
        ):
            return None
        job.claim = uuid4()
        job.claim_until = now + _OWNER_LIFETIME
        # A timed-out or interrupted owner rejoins behind already-due work.
        job.due_utc = job.claim_until
        session.commit()
        return job


def request_revocation(
    engine: Engine, grant_id: UUID, now: datetime, *, fallback: CaptiveRevokeJob | None = None
) -> Literal["missing", "queued", "confirmed"]:
    """Make a previously confirmed captive grant due after an operator revokes it."""
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        job = session.get(CaptiveRevokeJob, grant_id)
        if job is None:
            if fallback is None:
                return "missing"
            session.add(fallback)
        elif not job.expiry:
            return "missing"
        elif job.confirmed_utc is not None:
            return "confirmed"
        else:
            job.due_utc = min(now, job.due_utc.replace(tzinfo=UTC))
        session.commit()
        return "queued"


def finish_job(
    engine: Engine, owned: CaptiveRevokeJob, *, confirmed: bool, now: datetime
) -> int | None:
    """Release the live lease on failure and clear the admission fence on confirmation."""
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        job = session.get(CaptiveRevokeJob, owned.id)
        if (
            job is None
            or job.claim != owned.claim
            or job.claim_until is None
            or job.claim_until.replace(tzinfo=UTC) <= now
        ):
            return None
        expired = 0
        if confirmed:
            if job.expiry:
                grant = session.get(AccessGrant, job.id)
                if (
                    grant is not None
                    and grant.status == GrantStatus.ACTIVE
                    and grant.end_utc.replace(tzinfo=UTC) <= now
                ):
                    grant.status = GrantStatus.EXPIRED
                    grant.updated_utc = now
                    expired = 1
                job.confirmed_utc = now
                job.claim = None
                job.claim_until = None
                job.target_json = ""
            else:
                pending = session.get(AccessGrant, job.id)
                if (
                    pending is not None
                    and pending.status == GrantStatus.PENDING
                    and pending.reservation_deadline_utc is not None
                    and pending.reservation_deadline_utc.replace(tzinfo=UTC) <= now
                ):
                    session.delete(pending)
                session.delete(job)
        else:
            # Keep the admission fence but let older due work through first.
            job.claim_until = None
            job.due_utc = now
        session.commit()
        return expired
