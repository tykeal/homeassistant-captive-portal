# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify the admin grant list projection without changing filtering or audit."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event
from sqlmodel import Session, col, select

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.admin_user import AdminRole
from captive_portal.models.audit_log import AuditLog
from tests.integration.admin_account_harness import account_listener, staff_client


@pytest.mark.asyncio
async def test_grant_list_projects_only_display_inputs(tmp_path: Path) -> None:
    """Keep ordered limits, derived status, leased rows, and success auditing intact."""
    async with (
        account_listener(tmp_path / "grant-list.sqlite", {"maple": AdminRole.AUDITOR}) as (
            admin,
            ids,
        ),
        staff_client(admin, "maple") as client,
    ):
        now = datetime.now(UTC)
        engine = admin.app.state.db_engine
        leased = AccessGrant(
            device_id="leased",
            mac="02:00:00:00:00:01",
            start_utc=now - timedelta(hours=1),
            end_utc=now + timedelta(hours=1),
            created_utc=now,
            reservation_deadline_utc=now + timedelta(minutes=1),
        )
        current = AccessGrant(
            device_id="current",
            mac="02:00:00:00:00:02",
            start_utc=now - timedelta(hours=1),
            end_utc=now + timedelta(hours=1),
            created_utc=now - timedelta(minutes=1),
            booking_ref="TEST-BOOKING",
            session_token="synthetic unlisted field",
        )
        current_id = current.id
        grant_ids = [str(leased.id), str(current_id)]
        with Session(engine) as db:
            db.add_all([leased, current])
            db.commit()
        selects: list[str] = []

        def capture(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            """Record only the list select shape, not database values."""
            if "FROM accessgrant" in statement:
                selects.append(statement)

        event.listen(engine, "before_cursor_execute", capture)
        try:
            payload = (await client.get("/api/grants/?limit=2")).json()
            omitted = await client.get("/api/grants/?limit=1&status_filter=active")
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert [row["id"] for row in payload] == grant_ids
        assert [row["status"] for row in payload] == ["pending", "active"]
        assert payload[1]["booking_ref"] == "TEST-BOOKING"
        assert set(payload[1]) == {
            "id",
            "voucher_code",
            "booking_ref",
            "mac",
            "start_utc",
            "end_utc",
            "status",
            "created_utc",
        }
        assert omitted.status_code == 200 and omitted.json() == []
        assert len(selects) == 2 and all("session_token" not in sql for sql in selects)
        with Session(engine) as db:
            persisted = db.get(AccessGrant, current_id)
            assert persisted is not None and persisted.status is GrantStatus.PENDING
            audit = db.exec(
                select(AuditLog)
                .where(AuditLog.action == "list_grants")
                .order_by(col(AuditLog.timestamp_utc))
            ).all()
            assert [(r.actor, r.outcome, (r.meta or {}).get("count")) for r in audit] == [
                (str(ids["maple"]), "success", 2),
                (str(ids["maple"]), "success", 0),
            ]
