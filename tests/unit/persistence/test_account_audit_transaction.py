# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Ensure a database failure cannot commit unaudited account changes."""

from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, create_engine, select

from captive_portal.models.admin_user import AdminUser
from captive_portal.models.audit_log import AuditLog
from captive_portal.persistence.database import init_db
from captive_portal.services.admin_account_service import AccountStorageUnavailable, account_write
from captive_portal.services.audit_service import AuditService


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
