# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Atomic settings saves and revision-fenced guest evidence."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from sqlmodel import Session, create_engine

from captive_portal.models.omada_config import OmadaConfig
from captive_portal.persistence.database import init_db
from captive_portal.services.config_migration import _migrate_omada_settings


def test_serialized_saves_retain_latest_secrets_and_prevent_import(tmp_path: Path) -> None:
    """Every save gets its own revision and migration cannot replay over disable."""
    from captive_portal.persistence.omada_reload_repository import save_settings

    url = f"sqlite:///{tmp_path / 'settings.sqlite'}"
    first, second = create_engine(url), create_engine(url)
    init_db(first)
    start = Barrier(2)

    def disable(config: OmadaConfig) -> bool:
        """Set only disable intent, preserving credentials."""
        config.intent = "disabled"
        return True

    def change_password(config: OmadaConfig) -> bool:
        """Change only the stored password."""
        config.encrypted_password = "new-ciphertext"
        return True

    def save_other() -> OmadaConfig | None:
        """Race a separate connection against the first writer."""
        start.wait(timeout=5)
        with Session(second) as session:
            return save_settings(session, disable)

    try:
        with ThreadPoolExecutor(1) as pool:
            other = pool.submit(save_other)
            start.wait(timeout=5)
            with Session(first) as session:
                one = save_settings(session, change_password)
            two = other.result(timeout=5)
        assert one is not None and two is not None
        assert {one.settings_revision, two.settings_revision} == {1, 2}
        with Session(first) as session:
            saved = save_settings(session, disable)
            assert saved is not None
            assert saved.settings_revision == 3
            assert saved.accepted_utc is not None
            assert saved.encrypted_password == "new-ciphertext"
            assert not _migrate_omada_settings(
                {
                    "omada_controller_url": "https://old.example.test",
                    "omada_username": "old",
                    "omada_password": "old",
                },
                session,
                str(tmp_path / "key"),
            )
            latest = session.get(OmadaConfig, 1)
            assert latest is not None and latest.intent == "disabled"
            assert latest.settings_revision == 3
    finally:
        first.dispose()
        second.dispose()


def test_report_publication_matches_revision_and_expected_token(tmp_path: Path) -> None:
    """Stale writers cannot publish and a save invalidates old evidence."""
    from captive_portal.models.omada_guest_status import OmadaGuestStatus
    from captive_portal.persistence.omada_reload_repository import (
        guest_display_state,
        publish_guest_status,
        read_settings,
        save_settings,
    )

    engine = create_engine(f"sqlite:///{tmp_path / 'report.sqlite'}")
    now = datetime.now(UTC)
    try:
        init_db(engine)
        report = OmadaGuestStatus(
            settings_revision=0,
            runtime_generation="one",
            state="applied",
            last_checked_utc=now,
        )
        assert publish_guest_status(engine, report, expected_token=None)
        assert not publish_guest_status(engine, report, expected_token=None)
        config, observed = read_settings(engine)
        assert observed is not None and observed.runtime_generation == "one"
        assert guest_display_state(config, observed, now) == "applied"
        assert guest_display_state(config, observed, now - timedelta(seconds=1)) == "unavailable"
        assert guest_display_state(config, observed, now + timedelta(seconds=15)) == "unavailable"

        with Session(engine) as session:
            saved = save_settings(session, lambda _: True)
        assert saved is not None and saved.accepted_utc is not None
        assert not publish_guest_status(engine, report, expected_token="one")
        config, observed = read_settings(engine)
        accepted = saved.accepted_utc.replace(tzinfo=UTC)
        assert guest_display_state(config, observed, accepted) == "pending"
        assert (
            guest_display_state(config, observed, accepted + timedelta(seconds=25)) == "unavailable"
        )
    finally:
        engine.dispose()


def test_failed_settings_write_rolls_back_old_revision(tmp_path: Path) -> None:
    """A rejected mutation leaves the preceding accepted snapshot unchanged."""
    from captive_portal.persistence.omada_reload_repository import read_settings, save_settings

    def reject(config: OmadaConfig) -> bool:
        """Mutate retained fields, then reject the save."""
        config.encrypted_password = "must-not-be-saved"
        raise ValueError("invalid test form")

    engine = create_engine(f"sqlite:///{tmp_path / 'reject.sqlite'}")
    try:
        init_db(engine)
        with Session(engine) as session:
            assert save_settings(session, lambda _: True) is not None
            with pytest.raises(ValueError, match="invalid test form"):
                save_settings(session, reject)
        config, _ = read_settings(engine)
        assert config.settings_revision == 1
        assert config.encrypted_password == ""
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("state", "checked", "confirmed", "expected"),
    [
        ("pending", False, False, "pending"),
        ("applied", False, True, "unavailable"),
        ("applied", True, True, "confirmed"),
        ("applied", True, False, "applied"),
        ("not_configured", False, False, "not_configured"),
        ("disabled", False, False, "disabled"),
        ("invalid", True, True, "unavailable"),
    ],
)
def test_display_rejects_missing_or_invalid_evidence(
    state: str, checked: bool, confirmed: bool, expected: str
) -> None:
    """Only matching, complete evidence implies an applied or confirmed runtime."""
    from captive_portal.models.omada_guest_status import OmadaGuestStatus
    from captive_portal.persistence.omada_reload_repository import guest_display_state

    now = datetime.now(UTC)
    config = OmadaConfig(settings_revision=2, accepted_utc=now)
    report = OmadaGuestStatus(
        settings_revision=2,
        runtime_generation="one",
        state=state,
        last_checked_utc=now.replace(tzinfo=None) if checked else None,
        access_confirmed=confirmed,
    )
    assert guest_display_state(config, report, now) == expected
    assert guest_display_state(OmadaConfig(settings_revision=3), report, now) == "unavailable"
