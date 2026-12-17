# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Short SQLite transactions for saved Omada settings and guest evidence."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.omada_guest_status import OmadaGuestStatus

FRESHNESS = timedelta(seconds=15)
PENDING_LIMIT = timedelta(seconds=25)


def save_settings(session: Session, update: Callable[[OmadaConfig], bool]) -> OmadaConfig | None:
    """Lock before reading retained fields and return the detached accepted save.

    The callback runs synchronously under the writer lock. A false result
    means no revision was accepted; validation errors also roll back.
    """
    try:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        existing = session.get(OmadaConfig, 1, populate_existing=True)
        config = existing if existing is not None else OmadaConfig()
        if not update(config):
            session.rollback()
            return None
        config.settings_revision += 1
        config.accepted_utc = datetime.now(UTC)
        session.add(config)
        session.flush()
        session.expunge(config)
        session.commit()
        return config
    except Exception:
        session.rollback()
        raise


def read_settings(engine: Engine) -> tuple[OmadaConfig, OmadaGuestStatus | None]:
    """Return config and guest evidence from the same fresh read snapshot."""
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        config = session.get(OmadaConfig, 1)
        report = session.get(OmadaGuestStatus, 1)
        return config if config is not None else OmadaConfig(), report


def read_settings_metadata(engine: Engine) -> tuple[OmadaConfig, OmadaGuestStatus | None]:
    """Read admission metadata without loading any encrypted configuration fields."""
    statement = select(OmadaConfig.settings_revision, OmadaConfig.accepted_utc).where(
        OmadaConfig.id == 1
    )
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        row = session.exec(statement).first()
        report = session.get(OmadaGuestStatus, 1)
        config = OmadaConfig()
        if row is not None:
            config.settings_revision, config.accepted_utc = row
        return config, report


def publish_guest_status(
    engine: Engine, report: OmadaGuestStatus, *, expected_token: str | None
) -> bool:
    """Replace guest evidence iff the saved revision and observed token still match."""
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        config = session.get(OmadaConfig, 1)
        prior = session.get(OmadaGuestStatus, 1)
        revision = config.settings_revision if config is not None else 0
        token = prior.runtime_generation if prior is not None else None
        if revision != report.settings_revision or token != expected_token:
            return False
        session.merge(report)
        session.commit()
        return True


def _recent(timestamp: datetime | None, now: datetime, limit: timedelta) -> bool:
    """Reject missing, future, or expired timestamps; SQLite stores UTC naively."""
    if timestamp is None:
        return False
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    return timedelta(0) <= now - timestamp < limit


def guest_display_state(config: OmadaConfig, report: OmadaGuestStatus | None, now: datetime) -> str:
    """Return a safe display state without treating old evidence as current."""
    pending = _recent(config.accepted_utc, now, PENDING_LIMIT)
    if report is None or report.settings_revision != config.settings_revision:
        return "pending" if pending else "unavailable"
    if report.state == "pending":
        return "pending" if pending else "unavailable"
    if report.state == "applied":
        if not _recent(report.last_checked_utc, now, FRESHNESS):
            return "unavailable"
        return "confirmed" if report.access_confirmed else "applied"
    if report.state in {"not_configured", "disabled"}:
        return report.state
    return "unavailable"
