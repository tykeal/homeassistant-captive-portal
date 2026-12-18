# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Account transaction and audit primitives shared by the admin workflows."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from sqlite3 import Error as SQLiteError
from typing import Literal
from uuid import UUID

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.models.audit_log import AuditLog
from captive_portal.security.session_middleware import SessionConfig, SessionStore, StaffPrincipal
from captive_portal.services.audit_service import AuditService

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
    role: AdminRole | None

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


class AccountStorageUnavailable(Exception):
    """The account operation could not safely access storage."""


@dataclass(frozen=True, slots=True)
class AccountAuthority:
    """Request principal and live-store information for locked writer rechecks."""

    principal: StaffPrincipal
    store: SessionStore
    config: SessionConfig
    session_id: str

    def check_membership(self) -> None:
        """Deny a revoked, missing or expired initiating session."""
        live = self.store.eligible(self.session_id, self.config)
        if (
            live is None
            or live.admin_id != self.principal.account_id
            or live.generation != self.principal.generation
        ):
            raise AccountDenied(Reason.SESSION)

    def current_account(self, db: Session, *, admin_only: bool) -> AdminUser:
        """Recheck the active account and revision against the locked row."""
        user = db.get(AdminUser, self.principal.account_id)
        if user is None or not user.active or user.session_generation != self.principal.generation:
            raise AccountDenied(Reason.SESSION)
        if admin_only and user.role != AdminRole.ADMIN:
            raise AccountDenied(Reason.ROLE)
        if user.version != self.principal.version or user.role != self.principal.role:
            raise AccountDenied(Reason.STALE)
        self.check_membership()
        return user


@dataclass(frozen=True, slots=True)
class AuditChanges:
    """Allowlisted field names and before/after values, never email or credentials."""

    fields: tuple[Literal["email", "role", "active", "password"], ...] = ()
    old_role: AdminRole | None = None
    new_role: AdminRole | None = None
    old_active: bool | None = None
    new_active: bool | None = None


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
    changes: AuditChanges | None = None,
) -> None:
    """Stage an attributable event built solely from approved audit fields."""
    meta: dict[str, str | bool | list[str]] = {}
    if actor is not None:
        meta["actor_id"] = str(actor.account_id)
    if target is not None:
        meta["target_username"] = target.username
    if reason is not None:
        meta["reason"] = reason.value
    if changes is not None:
        meta["changed_fields"] = list(changes.fields)
        for field in ("old_role", "new_role", "old_active", "new_active"):
            value = getattr(changes, field)
            if value is not None:
                meta[field] = value
    AuditService(db).stage(
        AuditLog(
            actor=actor.username if actor else "unknown",
            role_snapshot=actor.role.value
            if actor is not None and actor.role is not None
            else None,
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
    target_id: UUID | None = None,
) -> None:
    """Best-effort independent denial audit, never emitting raw diagnostics."""

    def stage(db: Session) -> None:
        """Resolve the actor by trusted request identity and stage the denial."""
        account = db.get(AdminUser, principal.account_id) if principal is not None else None
        actor = AuditIdentity.from_account(account) if account is not None else None
        if actor is None and principal is not None:
            actor = AuditIdentity(principal.account_id, "unknown", None)
        known_target = target
        if known_target is None and target_id is not None:
            known_row = db.get(AdminUser, target_id)
            if known_row is not None:
                known_target = AuditIdentity.from_account(known_row)
        stage_account_event(db, action, actor=actor, target=known_target, reason=reason)

    try:
        account_write(engine, stage)
    except Exception as exc:  # noqa: BLE001 - No inputs or SQL bindings in diagnostics.
        logger.error("Account denial audit unavailable (%s)", type(exc).__name__)


def staff_write[T](
    engine: Engine,
    authority: AccountAuthority,
    mutate: Callable[[Session, AdminUser], T],
    *,
    admin_only: bool = True,
    revoke: Callable[[T], UUID | None] | None = None,
) -> T:
    """Own the writer first, then hold the gate through check, commit and local purge."""

    def write(db: Session) -> T:
        """Resolve the actor before allowing target reads or changes."""
        return mutate(db, authority.current_account(db, admin_only=admin_only))

    def finalize(db: Session, result: T) -> None:
        """Deny expired or logged-out initiators before publication."""
        with authority.store.finalization_gate:
            authority.check_membership()
            db.commit()
            if revoke is not None and (account_id := revoke(result)) is not None:
                authority.store.purge_account(account_id)

    return account_write(engine, write, finalize=finalize)
