# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Self-service staff credential rotation using the guarded account writer."""

import asyncio

from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from captive_portal.models.admin_user import AdminUser
from captive_portal.persistence.database import run_db_work
from captive_portal.security.password_hashing import verify_admin_password
from captive_portal.services.account_audit import (
    AccountAuthority,
    AccountDenied,
    AccountStorageUnavailable,
    AuditChanges,
    AuditIdentity,
    Reason,
    staff_write,
    stage_account_event,
)
from captive_portal.services.admin_account_service import AccountSecurity, new_password_hash


def _read_current(engine: Engine, authority: AccountAuthority) -> AdminUser:
    """Release the reader before attempting expensive credential work."""
    try:
        with Session(engine) as db:
            return authority.current_account(db, admin_only=False)
    except SQLAlchemyError:
        raise AccountStorageUnavailable("Account storage unavailable") from None


async def _verify_current(security: AccountSecurity, account: AdminUser, current: str) -> None:
    """Verify the exact legacy credential under a shared per-account rotation budget."""
    reservation = security.attempts.reserve("rotation", str(account.id))

    def complete(task: asyncio.Task[bool] | None) -> None:
        """Settle the attempt after worker admission or completion, independent of the client."""
        security.attempts.finish_verification(reservation, task, eligible=True)

    try:
        verified = await verify_admin_password(
            security.workers, current, account.password_hash, on_complete=complete
        )
    except ValueError as exc:
        if not isinstance(exc.__cause__, UnicodeError):
            raise AccountStorageUnavailable("Credential verification unavailable") from None
        verified = False
    if not verified:
        raise AccountDenied(Reason.CURRENT_MISMATCH, AuditIdentity.from_account(account))


async def rotate_password(
    engine: Engine,
    authority: AccountAuthority,
    security: AccountSecurity,
    current: str,
    candidate: str,
) -> None:
    """Replace only the initiating staff credential and revoke the old generation on commit."""
    verified = await run_db_work(_read_current, engine, authority)
    await _verify_current(security, verified, current)
    identity = AuditIdentity.from_account(verified)
    if candidate == current:
        raise AccountDenied(Reason.UNCHANGED, identity)
    hashed = await new_password_hash(
        security, candidate, username=verified.username, email=verified.email
    )

    def change(db: Session, account: AdminUser) -> None:
        """Check the verified hash and policy context against the locked actor."""
        if account.password_hash != verified.password_hash or account.email != verified.email:
            raise AccountDenied(Reason.STALE, identity)
        account.password_hash = hashed
        account.version += 1
        account.session_generation += 1
        stage_account_event(
            db,
            "admin.password.change",
            actor=identity,
            target=identity,
            changes=AuditChanges(("password",)),
        )

    await run_db_work(
        staff_write,
        engine,
        authority,
        change,
        admin_only=False,
        revoke=lambda _: identity.account_id,
    )
