# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Ensure a database failure cannot commit unaudited account changes."""

from pathlib import Path
from sqlite3 import OperationalError as SQLiteOperationalError
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, create_engine, select

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from captive_portal.persistence.database import init_db
from captive_portal.security.session_middleware import StaffPrincipal
from captive_portal.services.account_audit import (
    AccountStorageUnavailable,
    Reason,
    _rollback_connection,
    account_write,
    record_account_denial,
)
from captive_portal.services.audit_service import AuditService


def test_denial_retains_only_trusted_uuid_when_actor_record_is_missing(tmp_path: Path) -> None:
    """Record a previously resolved UUID without inventing a username or role snapshot."""
    engine = create_engine(f"sqlite:///{tmp_path / 'missing-actor.sqlite'}")
    init_db(engine)
    actor = StaffPrincipal(uuid4(), AdminRole.ADMIN, 1, 1)
    try:
        record_account_denial(engine, "admin.account.create", Reason.SESSION, actor, None)
        with Session(engine) as db:
            row = db.exec(select(AuditLog)).one()
            assert row.actor == "unknown" and row.role_snapshot is None
            assert row.meta == {"actor_id": str(actor.account_id), "reason": "ineligible_session"}
    finally:
        engine.dispose()


@pytest.mark.parametrize("closed", [False, True])
def test_rollback_never_returns_a_broken_connection_to_the_pool(closed: bool) -> None:
    """Skip a released connection and invalidate rather than reuse one that cannot roll back."""
    connection = Mock(spec=Connection)
    connection.closed = closed
    connection.invalidated = False
    connection.connection.rollback.side_effect = SQLiteOperationalError("synthetic I/O failure")
    _rollback_connection(connection)
    if closed:
        connection.connection.rollback.assert_not_called()
        connection.invalidate.assert_not_called()
    else:
        connection.connection.rollback.assert_called_once_with()
        connection.invalidate.assert_called_once_with()


@pytest.mark.parametrize("failure", ["none", "staging", "commit"])
def test_account_and_audit_share_the_transaction(tmp_path: Path, failure: str) -> None:
    """A flushed write is still atomic with audit publication."""
    engine = create_engine(f"sqlite:///{tmp_path / 'account-write.sqlite'}")
    init_db(engine)

    def mutate(db: Session) -> str:
        """Stage both records, then abort before publication if requested."""
        account = AdminUser(
            username="staff",
            email="staff@example.test",
            password_hash="synthetic fixture hash",
        )
        db.add(account)
        db.flush()
        AuditService(db).stage(
            AuditLog(
                actor="synthetic operator",
                target_type="admin_account",
                target_id=str(account.id),
                action="admin.account.create",
                outcome="success",
            )
        )
        db.flush()
        if failure == "staging":
            raise RuntimeError("synthetic transaction abort")
        return str(account.id)

    def deny_commit(_connection: Connection) -> None:
        """Fail the commit with sensitive-looking diagnostic bindings."""
        raise OperationalError("private query", {"secret": "private value"}, Exception())

    try:
        if failure == "staging":
            with pytest.raises(RuntimeError, match="synthetic transaction abort"):
                account_write(engine, mutate)
        elif failure == "commit":
            event.listen(engine, "commit", deny_commit)
            try:
                with pytest.raises(
                    AccountStorageUnavailable, match=r"^Account storage unavailable$"
                ):
                    account_write(engine, mutate)
            finally:
                event.remove(engine, "commit", deny_commit)
        else:
            assert account_write(engine, mutate) is not None
        with Session(engine) as db:
            accounts = db.exec(select(AdminUser)).all()
            audits = db.exec(select(AuditLog)).all()
            if failure != "none":
                assert not accounts and not audits
            else:
                assert len(accounts) == len(audits) == 1
                assert audits[0].target_id == str(accounts[0].id)
    finally:
        engine.dispose()
