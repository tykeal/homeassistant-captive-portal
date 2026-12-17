# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Transactions for administrative account mutations."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from sqlite3 import Error as SQLiteError
from typing import Literal
from uuid import UUID

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from captive_portal.persistence.admin_repositories import AdminUserRepository
from captive_portal.persistence.database import run_db_work
from captive_portal.security.admin_credential_limits import AttemptBudget, CredentialWorkers
from captive_portal.security.password_hashing import hash_admin_password, verify_admin_password
from captive_portal.security.password_policy import password_allowed
from captive_portal.security.session_middleware import SessionConfig, SessionStore, StaffPrincipal
from captive_portal.services.audit_service import AuditService
from captive_portal.utils.time_utils import as_utc, utc_now

logger = logging.getLogger(__name__)

type AccountAction = Literal[
    "admin.bootstrap",
    "admin.login",
    "admin.account.create",
    "admin.account.update",
    "admin.account.deactivate",
    "admin.account.reactivate",
    "admin.account.delete",
    "admin.password.change",
    "admin.account.list",
]

# Deliberately never matched to an account; only supplies equivalent Argon2 work.
_DUMMY_PHC = (
    "$argon2id$v=19$m=65536,t=3,p=4$AAAAAAAAAAAAAAAAAAAAAA$"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
)


class Reason(StrEnum):
    """Fixed account audit reason codes."""

    INVALID_CREDENTIALS = "invalid_credentials"
    SETUP_COMPLETE = "setup_complete"
    POLICY = "password_policy"
    VALIDATION = "invalid_input"
    TOO_LARGE = "body_too_large"
    ATTEMPTS = "attempt_budget"
    UNAVAILABLE = "temporarily_unavailable"
    STALE = "stale_state"
    SESSION = "ineligible_session"
    ROLE = "insufficient_role"
    CSRF = "invalid_csrf"
    NOT_FOUND = "account_not_found"
    DUPLICATE = "duplicate_identity"
    LAST_ADMIN = "last_active_admin"
    SELF_REMOVE = "self_removal"
    CURRENT_MISMATCH = "current_verification_failed"
    UNCHANGED = "unchanged_credential"


@dataclass(frozen=True, slots=True)
class AuditIdentity:
    """A stored-account snapshot suitable for audit."""

    account_id: UUID
    username: str
    role: AdminRole

    @classmethod
    def from_account(cls, account: AdminUser) -> "AuditIdentity":
        """Build a snapshot only from an already resolved account."""
        return cls(account.id, account.username, account.role)


class AccountDenied(Exception):
    """An expected refusal, carrying only a fixed reason and trusted target."""

    def __init__(self, reason: Reason, target: AuditIdentity | None = None) -> None:
        """Record the refusal code and optional persisted target."""
        super().__init__(reason.value)
        self.reason = reason
        self.target = target


class AccountSecurity:
    """Credential admission state shared by an admin application."""

    def __init__(self) -> None:
        """Initialize bounded in-process attempt and worker limits."""
        self.attempts = AttemptBudget()
        self.workers = CredentialWorkers()


class AccountStorageUnavailable(Exception):
    """The account operation could not safely access storage."""


def _rollback_connection(connection: Connection) -> None:
    """Discard uncommitted SQL even if a failed commit deactivated the ORM transaction."""
    if not connection.closed and not connection.invalidated:
        try:
            connection.connection.rollback()
        except SQLiteError:
            connection.invalidate()


def account_write[T](
    engine: Engine,
    mutate: Callable[[Session], T],
    *,
    finalize: Callable[[Session, T], None] | None = None,
) -> T:
    """Take the SQLite writer before deciding and committing an audited mutation.

    The optional finalizer owns the commit and may serialize it with session
    state. The callback and any finalizer run entirely on the owning worker.
    """
    try:
        with Session(engine, expire_on_commit=False) as db:
            connection = db.connection()
            try:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                result = mutate(db)
                db.flush()
                if finalize is None:
                    db.commit()
                else:
                    finalize(db, result)
                return result
            except Exception:
                _rollback_connection(connection)
                raise
    except SQLAlchemyError:
        raise AccountStorageUnavailable("Account storage unavailable") from None


def stage_account_event(
    db: Session,
    action: AccountAction,
    *,
    actor: AuditIdentity | None,
    target: AuditIdentity | None,
    reason: Reason | None = None,
) -> None:
    """Stage an attributable event built solely from approved audit fields."""
    meta = {}
    if actor is not None:
        meta["actor_id"] = str(actor.account_id)
    if target is not None:
        meta["target_username"] = target.username
    if reason is not None:
        meta["reason"] = reason.value
    AuditService(db).stage(
        AuditLog(
            actor=actor.username if actor else "unknown",
            role_snapshot=actor.role.value if actor else None,
            action=action,
            target_type="admin_account",
            target_id=str(target.account_id) if target else None,
            outcome="denied" if reason is not None else "success",
            meta=meta,
        )
    )


def record_account_denial(
    engine: Engine,
    action: AccountAction,
    reason: Reason,
    principal: StaffPrincipal | None,
    target: AuditIdentity | None,
) -> None:
    """Best-effort independent denial audit, never emitting raw diagnostics."""

    def stage(db: Session) -> None:
        """Resolve the actor by trusted request identity and stage the denial."""
        account = db.get(AdminUser, principal.account_id) if principal is not None else None
        actor = AuditIdentity.from_account(account) if account is not None else None
        stage_account_event(db, action, actor=actor, target=target, reason=reason)

    try:
        account_write(engine, stage)
    except Exception as exc:  # noqa: BLE001 - No inputs or SQL bindings in diagnostics.
        logger.error("Account denial audit unavailable (%s)", type(exc).__name__)


async def new_password_hash(
    security: AccountSecurity, password: str, *, username: str, email: str
) -> str:
    """Validate a new credential and hash its exact value on a bounded worker."""
    if not password_allowed(password, username=username, email=email):
        raise AccountDenied(Reason.POLICY)
    return await hash_admin_password(security.workers, password)


async def bootstrap_account(
    engine: Engine, security: AccountSecurity, username: str, email: str, password: str
) -> AdminUser:
    """Create the first account once, with its setup audit event."""
    if await run_db_work(_has_accounts, engine):
        raise AccountDenied(Reason.SETUP_COMPLETE)
    password_hash = await new_password_hash(security, password, username=username, email=email)

    def create(db: Session) -> AdminUser:
        """Check first-run state under the writer and stage the new admin."""
        if db.exec(select(AdminUser.id).limit(1)).first() is not None:
            raise AccountDenied(Reason.SETUP_COMPLETE)
        account = AdminUser(
            username=username, email=email, password_hash=password_hash, role=AdminRole.ADMIN
        )
        db.add(account)
        identity = AuditIdentity.from_account(account)
        stage_account_event(db, "admin.bootstrap", actor=identity, target=identity)
        return account

    return await run_db_work(account_write, engine, create)


def _has_accounts(engine: Engine) -> bool:
    """Skip credential work when bootstrap is unavailable, with a locked recheck on write."""
    try:
        with Session(engine) as db:
            return db.exec(select(AdminUser.id).limit(1)).first() is not None
    except SQLAlchemyError:
        raise AccountStorageUnavailable("Account storage unavailable") from None


def _read_login_account(engine: Engine, username: str) -> AdminUser | None:
    """Read the exact identity without retaining a reader while performing Argon2."""
    try:
        username.encode("utf-8")
        with Session(engine) as db:
            return AdminUserRepository(db).get_by_username(username)
    except UnicodeEncodeError:
        return None
    except SQLAlchemyError:
        raise AccountStorageUnavailable("Account storage unavailable") from None


async def _verify_login(
    engine: Engine, security: AccountSecurity, username: str, password: str
) -> AdminUser:
    """Admit and verify one credential or reject using a uniform public reason."""
    reservation = security.attempts.reserve("login", username)
    failed = False
    try:
        account = await run_db_work(_read_login_account, engine, username)
        phc = account.password_hash if account is not None and account.active else _DUMMY_PHC
        try:
            valid = await verify_admin_password(security.workers, password, phc)
        except ValueError as exc:
            if not isinstance(exc.__cause__, UnicodeError):
                raise AccountStorageUnavailable("Credential verification unavailable") from None
            valid = False
        if not valid or account is None or not account.active:
            failed = True
            identity = AuditIdentity.from_account(account) if account is not None else None
            raise AccountDenied(Reason.INVALID_CREDENTIALS, identity)
        return account
    finally:
        security.attempts.finish(reservation, failed=failed)


async def sign_in(
    engine: Engine,
    security: AccountSecurity,
    store: SessionStore,
    config: SessionConfig,
    username: str,
    password: str,
) -> tuple[AdminUser, str]:
    """Verify outside SQLite, then commit history/audit before publishing a cookie."""
    verified = await _verify_login(engine, security, username, password)
    published: str | None = None

    def update(db: Session) -> AdminUser:
        """Reject a stale verification and advance login history monotonically."""
        account = db.get(AdminUser, verified.id)
        if (
            account is None
            or not account.active
            or account.session_generation != verified.session_generation
            or account.password_hash != verified.password_hash
        ):
            raise AccountDenied(Reason.INVALID_CREDENTIALS, AuditIdentity.from_account(verified))
        now = utc_now()
        previous = account.last_login_utc
        account.last_login_utc = max(as_utc(previous), now) if previous is not None else now
        identity = AuditIdentity.from_account(account)
        stage_account_event(db, "admin.login", actor=identity, target=identity)
        return account

    def finalize(db: Session, account: AdminUser) -> None:
        """Publish the new generation under the gate only after a successful commit."""
        nonlocal published
        with store.finalization_gate:
            db.commit()
            published = store.create(account.id, config, generation=account.session_generation)

    try:
        account = await run_db_work(account_write, engine, update, finalize=finalize)
    except asyncio.CancelledError:
        if published is not None:
            await store.discard(published)
        raise
    assert published is not None
    return account, published
