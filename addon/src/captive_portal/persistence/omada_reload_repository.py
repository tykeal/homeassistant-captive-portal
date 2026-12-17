# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Short SQLite transactions for saved Omada settings and guest evidence."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.omada_expiry_settings import OmadaExpirySettings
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
        previous = (
            config.model_dump_json()
            if config.intent == "enabled" and (config.omada_configured or config.openapi_configured)
            else None
        )
        if not update(config):
            session.rollback()
            return None
        if config.intent == "disabled" and previous is not None:
            session.merge(OmadaExpirySettings(config_json=previous))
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


def read_disabled_expiry_settings(engine: Engine) -> OmadaConfig | None:
    """Load retained credentials for expiry, never for a new admission."""
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        intent = session.exec(select(OmadaConfig.intent).where(OmadaConfig.id == 1)).first()
        if intent != "disabled":
            return None
        previous = session.get(OmadaExpirySettings, 1)
        return (
            OmadaConfig.model_validate_json(previous.config_json) if previous is not None else None
        )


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
    engine: Engine,
    report: OmadaGuestStatus,
    *,
    expected_token: str | None,
    can_publish: Callable[[], bool] | None = None,
) -> bool:
    """Replace guest evidence iff the saved revision and observed token still match."""
    with Session(engine) as session:
        # A file-backed rollback journal can wait on readers at COMMIT.
        # A shared memory database instead obtains table locks at flush;
        # EXCLUSIVE would needlessly lock its schema and block readiness.
        file_backed = (
            engine.url.database not in {None, "", ":memory:"}
            and engine.url.query.get("mode") != "memory"
        )
        session.connection().exec_driver_sql(
            "BEGIN EXCLUSIVE" if can_publish is not None and file_backed else "BEGIN IMMEDIATE"
        )
        config = session.get(OmadaConfig, 1)
        prior = session.get(OmadaGuestStatus, 1)
        revision = config.settings_revision if config is not None else 0
        token = prior.runtime_generation if prior is not None else None
        if revision != report.settings_revision or token != expected_token:
            return False
        if not _carry_confirmation(prior, report, datetime.now(UTC)):
            return False
        session.merge(report)
        if can_publish is not None:
            session.flush()
            if not can_publish():
                return False
        session.commit()
        return True


def _carry_confirmation(
    prior: OmadaGuestStatus | None, report: OmadaGuestStatus, now: datetime
) -> bool:
    """Keep confirmation only for continuous, unexpired checked evidence."""
    report.access_confirmed = False
    if report.state != "applied":
        return True
    if not _fresh_applied(report, now):
        return False
    if prior is None or prior.runtime_generation != report.runtime_generation:
        return True
    if prior.settings_revision != report.settings_revision or not _fresh_applied(prior, now):
        return False
    report.access_confirmed = prior.access_confirmed
    return True


def confirm_guest_access(
    session: Session, *, revision: int, generation: str, now: datetime
) -> bool:
    """Record a positive guest authorization inside the caller's grant transaction.

    The caller must hold the SQLite writer lock and invoke this only for positive
    controller confirmation on the guest listener. A mismatch does not prevent
    an otherwise valid grant from finalizing, and this function never commits or
    extends the report's freshness.
    """
    config_matches = (
        select(OmadaConfig.id)
        .where(OmadaConfig.id == 1, OmadaConfig.settings_revision == revision)
        .exists()
    )
    statement = select(OmadaGuestStatus).where(OmadaGuestStatus.id == 1, config_matches)
    report = session.exec(statement.execution_options(populate_existing=True)).first()
    if (
        report is None
        or report.settings_revision != revision
        or report.runtime_generation != generation
        or not _fresh_applied(report, now)
    ):
        return False
    report.access_confirmed = True
    return True


def _fresh_applied(report: OmadaGuestStatus, now: datetime) -> bool:
    """Require applied status within its check's UTC lease."""
    return report.state == "applied" and _recent(report.last_checked_utc, now, FRESHNESS)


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
        if not _fresh_applied(report, now):
            return "unavailable"
        return "confirmed" if report.access_confirmed else "applied"
    if report.state in {"not_configured", "disabled"}:
        return report.state
    return "unavailable"
