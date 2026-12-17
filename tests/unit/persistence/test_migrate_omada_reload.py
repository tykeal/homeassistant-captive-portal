# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Coordination schema upgrades on the same SQLite file."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.voucher import Voucher, VoucherStatus
from captive_portal.persistence.database import init_db


@pytest.mark.parametrize(("password", "intent"), [("", "unset"), ("ciphertext", "enabled")])
def test_concurrent_upgrade_preserves_partial_configuration(
    tmp_path: Path, password: str, intent: str
) -> None:
    """Backfill empty and partial inputs without rewriting encrypted values."""
    url = f"sqlite:///{tmp_path / 'upgrade.sqlite'}"
    first, second = create_engine(url), create_engine(url)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    end = now + timedelta(hours=1)
    voucher = Voucher(
        code="UPGRADE",
        duration_minutes=60,
        activated_utc=now,
        redeemed_count=1,
        last_redeemed_utc=now,
        status=VoucherStatus.ACTIVE,
    )
    grant = AccessGrant(
        voucher_code=voucher.code,
        mac="AA:BB:CC:DD:EE:FF",
        device_id="AA:BB:CC:DD:EE:FF",
        start_utc=now,
        end_utc=end,
        status=GrantStatus.ACTIVE,
        controller_grant_id="old-controller-grant",
    )
    grant_id = grant.id
    with first.begin() as conn:
        SQLModel.metadata.tables["voucher"].create(conn)
        SQLModel.metadata.tables["accessgrant"].create(conn)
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
    with Session(first) as session:
        session.add(voucher)
        session.add(grant)
        session.commit()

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
        with Session(second) as session:
            stored_voucher = session.get(Voucher, "UPGRADE")
            stored_grant = session.get(AccessGrant, grant_id)
            assert stored_voucher is not None and stored_voucher.redeemed_count == 1
            assert stored_voucher.activated_utc is not None
            assert stored_voucher.activated_utc.replace(tzinfo=UTC) == now
            assert stored_voucher.status == VoucherStatus.ACTIVE
            assert stored_grant is not None
            assert stored_grant.controller_grant_id == "old-controller-grant"
            assert stored_grant.end_utc.replace(tzinfo=UTC) == end
            assert stored_grant.status == GrantStatus.ACTIVE
    finally:
        first.dispose()
        second.dispose()
