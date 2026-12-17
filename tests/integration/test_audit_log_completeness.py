# SPDX-FileCopyrightText: 2025 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Integration tests for audit log completeness across all operations."""

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import Session, select

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from captive_portal.persistence.database import get_session
from captive_portal.security.password_hashing import hash_password
from tests.integration.admin_account_harness import ACCOUNTS, account_listener, staff_client

if TYPE_CHECKING:
    from httpx import AsyncClient


@pytest.mark.asyncio
async def test_account_mutations_have_attributable_safe_audit(tmp_path: Path) -> None:
    """Audit the stable target before deletion and keep raw submissions out of records."""
    async with account_listener(
        tmp_path / "account-audit.sqlite", {"willow": AdminRole.ADMIN, "cedar": AdminRole.AUDITOR}
    ) as (admin, ids):
        async with staff_client(admin, "willow") as client:
            path = f"{ACCOUNTS}/{ids['cedar']}"
            change = await client.patch(
                path, json={"role": "operator", "active": False, "email": "new@example.com"}
            )
            assert change.status_code == 200
            assert (await client.patch(path, json={"active": True})).status_code == 200
            bad = await client.patch(
                path,
                content=b'{"password":"parse-sentinel',
                headers={"Content-Type": "application/json"},
            )
            assert bad.status_code == 422 and "parse-sentinel" not in bad.text
            assert (await client.delete(path)).status_code == 204
        with Session(admin.app.state.db_engine) as db:
            stmt = select(AuditLog).where(AuditLog.target_id == str(ids["cedar"]))
            entries = list(db.exec(stmt).all())
            actions = {entry.action for entry in entries}
            assert actions == {
                "admin.account.update",
                "admin.account.deactivate",
                "admin.account.reactivate",
                "admin.account.delete",
            }
            assert all(
                entry.actor == "willow" and entry.role_snapshot == "admin" for entry in entries
            )
            assert all(
                entry.timestamp_utc and entry.meta and entry.meta["target_username"] == "cedar"
                for entry in entries
            )
            details = repr([entry.meta for entry in entries])
            assert "new@example.com" not in details and "parse-sentinel" not in details
            assert any(row.outcome == "denied" for row in entries)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_audit_log_admin_login(async_client: "AsyncClient") -> None:
    """Verify admin login operations are audited."""
    # GIVEN: Admin user
    session = next(get_session())
    try:
        admin = AdminUser(
            username="audit_login_test",
            password_hash=hash_password("test_password"),
            email="audit_login_test@test.local",
            role=AdminRole.ADMIN,
            created_utc=datetime.now(UTC),
        )
        session.add(admin)
        session.commit()
    finally:
        session.close()

    # WHEN: Admin logs in
    client = async_client
    response = await client.post(
        "/api/admin/auth/login",
        json={"username": "audit_login_test", "password": "test_password"},
    )
    assert response.status_code == 200

    # THEN: Audit log contains login event
    session = next(get_session())
    try:
        stmt: Any = (
            select(AuditLog)
            .where(AuditLog.actor == "audit_login_test")
            .where(
                AuditLog.action.like("%login%")  # type: ignore[attr-defined]
            )
        )
        audit_entries: list[Any] = list(session.exec(stmt).all())
        assert len(audit_entries) >= 1
        entry = audit_entries[-1]
        assert entry.outcome == "success"
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_audit_log_voucher_creation(async_client: "AsyncClient") -> None:
    """Verify voucher creation is audited."""
    # GIVEN: Authenticated admin
    session = next(get_session())
    try:
        admin = AdminUser(
            username="audit_voucher_admin",
            password_hash=hash_password("test_password"),
            email="audit_voucher_admin@test.local",
            role=AdminRole.ADMIN,
            created_utc=datetime.now(UTC),
        )
        session.add(admin)
        session.commit()
    finally:
        session.close()

    # WHEN: Admin creates a voucher
    client = async_client
    # Login
    login_response = await client.post(
        "/api/admin/auth/login",
        json={"username": "audit_voucher_admin", "password": "test_password"},
    )
    assert login_response.status_code == 200
    csrf_token = login_response.json()["csrf_token"]

    # Create voucher
    response = await client.post(
        "/api/vouchers",
        json={
            "duration_minutes": 10080,  # 7 days
        },
        headers={"X-CSRF-Token": csrf_token},
        follow_redirects=True,
    )
    assert response.status_code == 201

    # THEN: Audit log contains voucher creation
    session = next(get_session())
    try:
        stmt: Any = select(AuditLog).where(
            AuditLog.action.like("%voucher%")  # type: ignore[attr-defined]
        )
        audit_entries: list[Any] = list(session.exec(stmt).all())
        assert len(audit_entries) >= 1
        entry = audit_entries[-1]
        assert entry.target_type in ["voucher", "Voucher"]
        assert entry.outcome == "success"
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_audit_log_required_fields(async_client: "AsyncClient") -> None:
    """Verify all audit log entries have required fields populated."""
    # GIVEN: Some audited operation
    session = next(get_session())
    try:
        admin = AdminUser(
            username="audit_fields_test",
            password_hash=hash_password("test_password"),
            email="audit_fields_test@test.local",
            role=AdminRole.ADMIN,
            created_utc=datetime.now(UTC),
        )
        session.add(admin)
        session.commit()
    finally:
        session.close()

    # WHEN: Performing audited action
    client = async_client
    await client.post(
        "/api/admin/auth/login",
        json={"username": "audit_fields_test", "password": "test_password"},
    )

    # THEN: All required fields are populated
    session = next(get_session())
    try:
        stmt: Any = select(AuditLog).where(AuditLog.actor == "audit_fields_test").limit(1)
        recent_entries: list[Any] = list(session.exec(stmt).all())
        assert len(recent_entries) >= 1

        entry = recent_entries[0]
        # Required fields from audit log model
        assert entry.actor is not None and entry.actor != ""
        assert entry.action is not None and entry.action != ""
        assert entry.outcome is not None and entry.outcome != ""
        assert entry.timestamp_utc is not None
    finally:
        session.close()
