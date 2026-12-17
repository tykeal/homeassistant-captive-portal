# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Guarded administrative account and credential workflows."""

import asyncio
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.persistence.admin_repositories import AdminUserRepository
from captive_portal.persistence.database import run_db_work
from captive_portal.security.admin_credential_limits import AttemptBudget, CredentialWorkers
from captive_portal.security.password_hashing import hash_admin_password, verify_admin_password
from captive_portal.security.password_policy import password_allowed
from captive_portal.security.session_middleware import SessionConfig, SessionStore
from captive_portal.services.account_audit import (
    AccountAction,
    AccountAuthority,
    AccountDenied,
    AccountStorageUnavailable,
    AuditChanges,
    AuditIdentity,
    Reason,
    account_write,
    staff_write,
    stage_account_event,
)
from captive_portal.utils.time_utils import as_utc, utc_now

# Deliberately never matched to an account; only supplies equivalent Argon2 work.
_DUMMY_PHC = (
    "$argon2id$v=19$m=65536,t=3,p=4$AAAAAAAAAAAAAAAAAAAAAA$"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
)


class AccountSecurity:
    """Credential admission state shared by an admin application."""

    def __init__(self) -> None:
        """Initialize bounded in-process attempt and worker limits."""
        self.attempts = AttemptBudget()
        self.workers = CredentialWorkers()


@dataclass(frozen=True, slots=True)
class AccountEdit:
    """Proposed profile state; None represents an omitted field, never an explicit null."""

    email: str | None = None
    role: AdminRole | None = None
    active: bool | None = None


@dataclass(frozen=True, slots=True)
class NewAccount:
    """Validated identity and explicit role submitted for account creation."""

    username: str
    email: str
    role: AdminRole
    password: str = field(repr=False)


async def new_password_hash(
    security: AccountSecurity, password: str, *, username: str, email: str
) -> str:
    """Validate a new credential and hash its exact value on a bounded worker."""
    if not await run_db_work(password_allowed, password, username=username, email=email):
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
    try:
        account = await run_db_work(_read_login_account, engine, username)
    except BaseException:
        security.attempts.finish(reservation, failed=False)
        raise
    eligible = account is not None and account.active
    phc = account.password_hash if account is not None and account.active else _DUMMY_PHC

    def complete(task: asyncio.Task[bool] | None) -> None:
        """Settle the reservation when worker admission or verification ends."""
        security.attempts.finish_verification(reservation, task, eligible=eligible)

    try:
        valid = await verify_admin_password(security.workers, password, phc, on_complete=complete)
    except ValueError as exc:
        if not isinstance(exc.__cause__, UnicodeError):
            raise AccountStorageUnavailable("Credential verification unavailable") from None
        valid = False
    if not valid or account is None or not account.active:
        identity = AuditIdentity.from_account(account) if account is not None else None
        raise AccountDenied(Reason.INVALID_CREDENTIALS, identity)
    return account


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


def read_accounts(engine: Engine) -> list[AdminUser]:
    """Read account records in the exact stored username order."""
    try:
        with Session(engine) as db:
            return list(db.exec(select(AdminUser).order_by(AdminUser.username)).all())
    except SQLAlchemyError:
        raise AccountStorageUnavailable("Account storage unavailable") from None


async def create_account(
    engine: Engine,
    authority: AccountAuthority,
    security: AccountSecurity,
    new: NewAccount,
) -> AdminUser:
    """Create an explicitly assigned active account with checked unique identity."""
    hashed = await new_password_hash(security, new.password, username=new.username, email=new.email)

    def create(db: Session, actor: AdminUser) -> AdminUser:
        """Check username and email atomically with account creation."""
        repo = AdminUserRepository(db)
        duplicate = repo.get_by_username(new.username)
        if duplicate is not None:
            raise AccountDenied(Reason.DUPLICATE, AuditIdentity.from_account(duplicate))
        if repo.email_in_use(new.email):
            raise AccountDenied(Reason.DUPLICATE)
        account = AdminUser(
            username=new.username, email=new.email, role=new.role, password_hash=hashed
        )
        db.add(account)
        stage_account_event(
            db,
            "admin.account.create",
            actor=AuditIdentity.from_account(actor),
            target=AuditIdentity.from_account(account),
            changes=AuditChanges(new_active=True, new_role=new.role),
        )
        return account

    return await run_db_work(staff_write, engine, authority, create)


def _get_target(db: Session, account_id: UUID) -> AdminUser:
    """Resolve the mutation target only after validating the locked actor."""
    target = db.get(AdminUser, account_id)
    if target is None:
        raise AccountDenied(Reason.NOT_FOUND)
    return target


def _protect_last_admin(db: Session, target: AdminUser, *, retains_admin: bool) -> None:
    """Leave at least one active administrator if the proposed state removes one."""
    if (
        target.active
        and target.role == AdminRole.ADMIN
        and not retains_admin
        and not AdminUserRepository(db).has_other_active_admin(target.id)
    ):
        raise AccountDenied(Reason.LAST_ADMIN, AuditIdentity.from_account(target))


def _stage_profile_edit(
    db: Session, actor: AuditIdentity, target: AdminUser, edit: AccountEdit
) -> bool:
    """Apply one proposed final state and stage separate profile/status audit if needed."""
    role = target.role if edit.role is None else edit.role
    active = target.active if edit.active is None else edit.active
    _protect_last_admin(db, target, retains_admin=active and role == AdminRole.ADMIN)
    profile_fields: list[Literal["email", "role", "active", "password"]] = []
    before_role = target.role
    before_active = target.active
    if edit.email is not None and edit.email != target.email:
        if AdminUserRepository(db).email_in_use(edit.email, excluding=target.id):
            raise AccountDenied(Reason.DUPLICATE, AuditIdentity.from_account(target))
        target.email = edit.email
        profile_fields.append("email")
    if role != before_role:
        target.role = role
        profile_fields.append("role")
    revoked = before_active and not active
    target.active = active
    status_changed = active != before_active
    if status_changed or role != before_role:
        target.version += 1
    if revoked:
        target.session_generation += 1
    _stage_edit_events(db, actor, target, tuple(profile_fields), before_role, before_active)
    return revoked


def _stage_edit_events(
    db: Session,
    actor: AuditIdentity,
    target: AdminUser,
    fields: tuple[Literal["email", "role", "active", "password"], ...],
    previous_role: AdminRole,
    previous_active: bool,
) -> None:
    """Record a profile edit, an active-state edit, or a successful no-op."""
    identity = AuditIdentity.from_account(target)
    status_changed = previous_active != target.active
    if fields or not status_changed:
        role_changed = previous_role != target.role
        stage_account_event(
            db,
            "admin.account.update",
            actor=actor,
            target=identity,
            changes=AuditChanges(
                fields,
                old_role=previous_role if role_changed else None,
                new_role=target.role if role_changed else None,
            ),
        )
    if status_changed:
        action: AccountAction = (
            "admin.account.reactivate" if target.active else "admin.account.deactivate"
        )
        stage_account_event(
            db,
            action,
            actor=actor,
            target=identity,
            changes=AuditChanges(("active",), old_active=previous_active, new_active=target.active),
        )


async def edit_account(
    engine: Engine, authority: AccountAuthority, account_id: UUID, edit: AccountEdit
) -> tuple[AdminUser, bool]:
    """Edit profile and authorization state; indicate whether to clear initiating cookies."""

    def update(db: Session, actor: AdminUser) -> tuple[AdminUser, bool]:
        """Snapshot the actor before applying a possibly self-directed change."""
        identity = AuditIdentity.from_account(actor)
        target = _get_target(db, account_id)
        return target, _stage_profile_edit(db, identity, target, edit)

    account, revoked = await run_db_work(
        staff_write,
        engine,
        authority,
        update,
        revoke=lambda result: result[0].id if result[1] else None,
    )
    return account, revoked and authority.principal.account_id == account_id


async def remove_account(engine: Engine, authority: AccountAuthority, account_id: UUID) -> None:
    """Permanently remove a target without removing the actor or the last active admin."""

    def delete(db: Session, actor: AdminUser) -> UUID:
        """Protect the last active admin and retain audit identity after deletion."""
        target = _get_target(db, account_id)
        identity = AuditIdentity.from_account(target)
        if actor.id == target.id:
            raise AccountDenied(Reason.SELF_REMOVE, identity)
        _protect_last_admin(db, target, retains_admin=False)
        stage_account_event(
            db, "admin.account.delete", actor=AuditIdentity.from_account(actor), target=identity
        )
        db.delete(target)
        return account_id

    await run_db_work(staff_write, engine, authority, delete, revoke=lambda removed: removed)
