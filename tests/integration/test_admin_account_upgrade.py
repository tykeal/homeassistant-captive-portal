# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify legacy account invariants across repeated real listener startup."""

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlmodel import SQLModel

from captive_portal.models.admin_user import AdminRole
from captive_portal.security.password_hashing import hash_password
from tests.integration.admin_account_harness import ACCOUNTS, staff_client
from tests.integration.omada_reload_harness import listeners

_LEGACY_PASSWORD = "  Ré\n "
_TIMESTAMP = "2024-01-01 02:10:30"
_AUTH = "/api/admin/auth"
_ROOT = "/api/hassio_ingress/disposable"
type AccountRow = tuple[str, str, str, str, str, int, int, str | None]


def _seed_legacy_database(path: Path, active_admin: bool) -> list[AccountRow]:
    """Write the pre-generation schema and imported records without app migrations."""
    engine = create_engine(f"sqlite:///{path}")
    password_hash = hash_password(_LEGACY_PASSWORD)
    accounts = [
        (
            f"{index:032x}",
            role.value,
            "shared@example.com",
            role.name,
            password_hash,
            int(role is not AdminRole.ADMIN or active_admin),
            index + 10,
            _TIMESTAMP if index % 2 == 0 else None,
        )
        for index, role in enumerate(AdminRole, 1)
    ]
    try:
        with engine.begin() as conn:
            SQLModel.metadata.tables["audit_log"].create(conn)
            conn.exec_driver_sql(
                "CREATE TABLE adminuser (id CHAR(32) PRIMARY KEY, username VARCHAR(64) UNIQUE, "
                "email VARCHAR(255), role VARCHAR(8), password_hash VARCHAR(255), "
                "active BOOLEAN, version INTEGER, last_login_utc DATETIME, "
                "created_utc DATETIME NOT NULL)"
            )
            conn.exec_driver_sql(
                "INSERT INTO adminuser VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(*row, _TIMESTAMP) for row in accounts],
            )
            conn.exec_driver_sql(
                "INSERT INTO audit_log "
                "(id, actor, action, target_type, target_id, outcome, timestamp_utc) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "a" * 32,
                        "synthetic untrusted",
                        "admin.login",
                        "session",
                        None,
                        "failure",
                        _TIMESTAMP,
                    ),
                    (
                        "b" * 32,
                        "operator",
                        "admin.login",
                        "session",
                        "synthetic cookie",
                        "success",
                        _TIMESTAMP,
                    ),
                    (
                        "c" * 32,
                        "operator",
                        "other.action",
                        "session",
                        "untouched",
                        "success",
                        _TIMESTAMP,
                    ),
                ],
            )
    finally:
        engine.dispose()
    return accounts


def _assert_migrated_records(engine: Engine, accounts: list[AccountRow]) -> None:
    """Compare every stored account field and exactly the legacy audit targets."""
    with engine.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT id, username, email, role, password_hash, active, version, "
            "last_login_utc, created_utc, session_generation FROM adminuser ORDER BY id"
        ).all() == [(*row, _TIMESTAMP, 1) for row in accounts]
        assert conn.exec_driver_sql(
            "SELECT actor, action, target_id, outcome, timestamp_utc FROM audit_log ORDER BY id"
        ).all() == [
            ("unknown", "admin.login", None, "failure", _TIMESTAMP),
            ("operator", "admin.login", None, "success", _TIMESTAMP),
            ("operator", "other.action", "untouched", "success", _TIMESTAMP),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("active_admin", [False, True])
async def test_real_listener_legacy_upgrade_is_idempotent(
    tmp_path: Path, active_admin: bool
) -> None:
    """Never reopen setup, force a reset, or alter unrelated listener permissions."""
    path = tmp_path / "legacy.sqlite"
    expected = _seed_legacy_database(path, active_admin)
    for pass_number in (1, 2):
        async with listeners(path) as (admin, guest):
            _assert_migrated_records(admin.app.state.db_engine, expected)
            assert (await admin.client.get(f"{_AUTH}/status")).json() == {"needs_setup": False}
            assert (await guest.client.get("/api/health")).status_code == 200
            portal = await guest.client.get("/guest/authorize?clientMac=02-00-00-00-00-01")
            assert portal.status_code == 200 and 'name="clientMac"' in portal.text
            assert (await guest.client.get("/admin/accounts/")).status_code == 404
            assert (await guest.client.get(ACCOUNTS)).status_code == 404
            if pass_number == 1:
                continue
            setup = await admin.client.post(
                f"{_AUTH}/bootstrap",
                json={
                    "username": "synthetic",
                    "password": "unrelated forest cabinet",
                    "email": "synthetic@example.com",
                },
            )
            assert setup.status_code == 409 and not setup.cookies
            if not active_admin:
                inactive = await admin.client.post(
                    f"{_AUTH}/login", json={"username": "admin", "password": _LEGACY_PASSWORD}
                )
                assert inactive.status_code == 401 and not inactive.cookies
            for role in AdminRole:
                if role is AdminRole.ADMIN and not active_admin:
                    continue
                for root in ("", _ROOT):
                    async with staff_client(
                        admin, role.value, root=root, password=_LEGACY_PASSWORD
                    ) as client:
                        assert (await client.get(f"{root}/api/grants/")).status_code == 200
                        expected_status = 403 if role is AdminRole.VIEWER else 200
                        assert (await client.get(f"{root}/grants")).status_code == expected_status
                        allowed = 200 if role is AdminRole.ADMIN else 403
                        assert (await client.get(f"{root}/admin/accounts/")).status_code == allowed
                        assert (await client.get(f"{root}{ACCOUNTS}")).status_code == allowed
