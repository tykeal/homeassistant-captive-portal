# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Fence controller confirmation inside a captive grant writer transaction."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, create_engine

from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.omada_guest_status import OmadaGuestStatus
from captive_portal.persistence import omada_reload_repository as repository
from captive_portal.persistence.database import create_listener_engine, init_db


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    """Provide independent file-backed connections for the checker and writer."""
    database = create_engine(f"sqlite:///{tmp_path / 'confirmation.sqlite'}")
    init_db(database)
    try:
        with Session(database) as session:
            session.add(OmadaConfig(intent="enabled"))
            session.commit()
        yield database
    finally:
        database.dispose()


def _applied(checked: datetime, generation: str = "checked") -> OmadaGuestStatus:
    """Return checked settings evidence, not proof of device authorization."""
    return OmadaGuestStatus(
        settings_revision=0,
        runtime_generation=generation,
        state="applied",
        last_checked_utc=checked,
    )


def test_publication_does_not_evaluate_fence_until_readers_release(engine: Engine) -> None:
    """Prevent any commit blocked on readers from passing the deadline fence early."""
    checked_fence = False

    def fence() -> bool:
        """Track whether publication reached its last check."""
        nonlocal checked_fence
        checked_fence = True
        return True

    with Session(engine) as reader:
        reader.connection().exec_driver_sql("BEGIN")
        assert reader.get(OmadaConfig, 1) is not None
        with engine.connect() as writer:
            writer.exec_driver_sql("PRAGMA busy_timeout=0")

        with pytest.raises(OperationalError, match="database is locked"):
            repository.publish_guest_status(
                engine, _applied(datetime.now(UTC)), expected_token=None, can_publish=fence
            )
        assert not checked_fence
    _, report = repository.read_settings(engine)
    assert report is None


def test_memory_publication_keeps_readiness_probe_available() -> None:
    """Keep the shared-cache memory database schema open to concurrent readers."""
    database = create_listener_engine("sqlite:///:memory:")
    try:
        init_db(database)

        def fence() -> bool:
            """Run the same connectivity query as the readiness route."""
            with database.connect() as reader:
                assert reader.exec_driver_sql("SELECT 1").scalar_one() == 1
            return True

        assert repository.publish_guest_status(
            database, _applied(datetime.now(UTC)), expected_token=None, can_publish=fence
        )
    finally:
        database.dispose()


@pytest.mark.parametrize("commit", [False, True])
def test_confirmation_is_transactional_and_survives_healthy_recheck(
    engine: Engine, commit: bool
) -> None:
    """Preserve concurrent confirmation across a recheck, but not a rollback."""
    checked = datetime.now(UTC) - timedelta(seconds=1)
    assert repository.publish_guest_status(engine, _applied(checked), expected_token=None)
    renewed = _applied(datetime.now(UTC))

    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        assert repository.confirm_guest_access(
            session, revision=0, generation="checked", now=datetime.now(UTC)
        )
        if commit:
            session.commit()
        else:
            session.rollback()

    _, report = repository.read_settings(engine)
    assert report is not None
    assert report.access_confirmed is commit
    assert report.last_checked_utc is not None
    assert report.last_checked_utc.replace(tzinfo=UTC) == checked

    assert repository.publish_guest_status(engine, renewed, expected_token="checked")
    _, report = repository.read_settings(engine)
    assert report is not None
    assert report.access_confirmed is commit


@pytest.mark.parametrize(
    ("revision", "generation", "age"),
    [(1, "checked", 1), (0, "old", 1), (0, "checked", 15), (0, "checked", -1)],
)
def test_confirmation_rejects_mismatched_or_stale_evidence(
    engine: Engine, revision: int, generation: str, age: int
) -> None:
    """A positive response is not evidence for a different or expired generation."""
    checked = datetime.now(UTC) - timedelta(seconds=1)
    assert repository.publish_guest_status(engine, _applied(checked), expected_token=None)
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        assert not repository.confirm_guest_access(
            session, revision=revision, generation=generation, now=checked + timedelta(seconds=age)
        )
        session.commit()
    _, report = repository.read_settings(engine)
    assert report is not None and not report.access_confirmed


def test_expired_generation_cannot_renew_its_evidence(engine: Engine) -> None:
    """Expiry requires a replacement generation and a fresh unverified result."""
    checked = datetime.now(UTC) - timedelta(seconds=16)
    with Session(engine) as session:
        old = _applied(checked)
        old.access_confirmed = True
        session.add(old)
        session.commit()

    assert not repository.publish_guest_status(
        engine, _applied(datetime.now(UTC)), expected_token="checked"
    )
    assert repository.publish_guest_status(
        engine, _applied(datetime.now(UTC), "replacement"), expected_token="checked"
    )
    config, report = repository.read_settings(engine)
    assert report is not None and report.runtime_generation == "replacement"
    assert repository.guest_display_state(config, report, datetime.now(UTC)) == "applied"


def test_new_save_blocks_confirmation_of_previous_report(engine: Engine) -> None:
    """A matching old report cannot update confirmation for the latest settings."""
    now = datetime.now(UTC)
    assert repository.publish_guest_status(engine, _applied(now), expected_token=None)
    with Session(engine) as session:
        assert repository.save_settings(session, lambda _: True) is not None
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        for revision in (0, 1):
            assert not repository.confirm_guest_access(
                session, revision=revision, generation="checked", now=now
            )
        session.commit()
    _, report = repository.read_settings(engine)
    assert report is not None and not report.access_confirmed


def test_check_report_cannot_create_confirmation(engine: Engine) -> None:
    """Neither an absent report nor supplied confirmation on a check is enough."""
    now = datetime.now(UTC)
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        assert not repository.confirm_guest_access(
            session, revision=0, generation="checked", now=now
        )
    stale = _applied(now - timedelta(seconds=16))
    assert not repository.publish_guest_status(engine, stale, expected_token=None)
    fresh = _applied(now)
    fresh.access_confirmed = True
    assert repository.publish_guest_status(engine, fresh, expected_token=None)
    _, report = repository.read_settings(engine)
    assert report is not None and not report.access_confirmed


def test_confirmation_fails_without_saved_settings(engine: Engine) -> None:
    """Orphan report evidence is not sufficient to confirm an authorization."""
    now = datetime.now(UTC)
    assert repository.publish_guest_status(engine, _applied(now), expected_token=None)
    with Session(engine) as session:
        config = session.get(OmadaConfig, 1)
        assert config is not None
        session.delete(config)
        session.commit()
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        assert not repository.confirm_guest_access(
            session, revision=0, generation="checked", now=now
        )
