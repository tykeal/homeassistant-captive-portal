# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Coordination schema upgrades on the same SQLite file."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlmodel import create_engine

from captive_portal.persistence.database import init_db


@pytest.mark.parametrize(("password", "intent"), [("", "unset"), ("ciphertext", "enabled")])
def test_concurrent_upgrade_preserves_partial_configuration(
    tmp_path: Path, password: str, intent: str
) -> None:
    """Backfill empty and partial inputs without rewriting encrypted values."""
    url = f"sqlite:///{tmp_path / 'upgrade.sqlite'}"
    first, second = create_engine(url), create_engine(url)
    with first.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE omada_config (id INTEGER PRIMARY KEY, controller_url TEXT DEFAULT '', "
            "username TEXT DEFAULT '', encrypted_password TEXT DEFAULT '', "
            "site_name TEXT DEFAULT 'Default', controller_id TEXT DEFAULT '', "
            "verify_ssl BOOLEAN DEFAULT 1)"
        )
        conn.execute(
            text("INSERT INTO omada_config(id, encrypted_password) VALUES (1, :password)"),
            {"password": password},
        )

    start = Barrier(2)

    def initialize(engine: Engine) -> None:
        """Release both schema writers together."""
        start.wait(timeout=5)
        init_db(engine)

    try:
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(initialize, engine) for engine in (first, second)]
            for future in futures:
                future.result(timeout=10)
        assert "omada_guest_status" in inspect(first).get_table_names()
        with first.connect() as conn:
            row = conn.exec_driver_sql(
                "SELECT settings_revision, accepted_utc, intent, encrypted_password "
                "FROM omada_config WHERE id = 1"
            ).one()
        assert (row.intent, row.encrypted_password) == (intent, password)
        assert row.settings_revision == 0
    finally:
        first.dispose()
        second.dispose()
