# SPDX-FileCopyrightText: 2025 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0

"""Admin session cookies, current staff identity, and configurable expiry."""

import logging
import secrets
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from threading import RLock
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import bindparam, inspect, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.types import ASGIApp

from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.persistence.database import run_db_work

logger = logging.getLogger(__name__)

_ACCOUNT_COLUMNS = inspect(AdminUser).local_table.c
_PRINCIPAL_QUERY = select(
    _ACCOUNT_COLUMNS.id,
    _ACCOUNT_COLUMNS.role,
    _ACCOUNT_COLUMNS.version,
    _ACCOUNT_COLUMNS.session_generation,
).where(
    _ACCOUNT_COLUMNS.id == bindparam("account_id"),
    _ACCOUNT_COLUMNS.active.is_(True),
    _ACCOUNT_COLUMNS.session_generation == bindparam("generation"),
)


@dataclass(frozen=True, slots=True)
class StaffPrincipal:
    """Hash-free account identity tied to a specific authorization revision."""

    account_id: UUID
    role: AdminRole
    version: int
    generation: int


class SessionConfig(BaseModel):
    """Session configuration parameters."""

    idle_minutes: int = 30
    max_hours: int = 8
    cookie_name: str = "session_id"
    cookie_secure: bool = True
    cookie_httponly: bool = True
    cookie_samesite: Literal["strict", "lax", "none"] = "strict"


def refresh_runtime_session_config(
    app_state: Any,
    idle_minutes: int,
    max_hours: int,
    *,
    revision: int = 0,
) -> SessionConfig:
    """Apply persisted session timeout settings to app state.

    Args:
        app_state: FastAPI application state that stores session_config.
        idle_minutes: Saved session idle timeout in minutes.
        max_hours: Saved absolute session timeout in hours.
        revision: Publication order assigned by the listener's request loop.

    Returns:
        Refreshed SessionConfig instance used by runtime session handling.
    """
    current_config = getattr(app_state, "session_config", None)
    if current_config is None:
        current_config = SessionConfig()

    saved_config = SessionConfig(
        idle_minutes=idle_minutes,
        max_hours=max_hours,
        cookie_name=current_config.cookie_name,
        cookie_secure=current_config.cookie_secure,
        cookie_httponly=current_config.cookie_httponly,
        cookie_samesite=current_config.cookie_samesite,
    )
    session_store = getattr(app_state, "session_store", None)
    with session_store.finalization_gate if session_store is not None else nullcontext():
        if session_store is not None:
            if revision and revision <= session_store.applied_config_revision:
                return current_config
            session_store.cleanup_expired(current_config)
            for session in session_store._sessions.values():
                session.expires_utc = min(
                    session.expires_utc,
                    session.created_utc + timedelta(hours=saved_config.max_hours),
                )
            session_store.cleanup_expired(saved_config)
            if revision:
                session_store.applied_config_revision = revision

        current_config.idle_minutes = saved_config.idle_minutes
        current_config.max_hours = saved_config.max_hours
        app_state.session_config = current_config
    return current_config


async def apply_runtime_session_config(
    app_state: Any, idle_minutes: int, max_hours: int
) -> SessionConfig:
    """Refresh session settings without acquiring the gate on the request loop."""
    # Both settings handlers call this directly after synchronous persistence,
    # before they yield. Workers can acquire the gate in a different order.
    store = getattr(app_state, "session_store", None)
    revision = next(store.config_revisions) if store is not None else 0
    return await run_db_work(
        refresh_runtime_session_config, app_state, idle_minutes, max_hours, revision=revision
    )


def _is_session_data_expired(
    session: "SessionData",
    config: SessionConfig,
    now: datetime,
) -> bool:
    """Check whether session data is expired for the active config.

    Args:
        session: Stored session data.
        config: Current session timeout configuration.
        now: Current UTC timestamp.

    Returns:
        True when idle or absolute timeout has elapsed.
    """
    idle_threshold = now - timedelta(minutes=config.idle_minutes)
    configured_expires_utc = session.created_utc + timedelta(hours=config.max_hours)
    absolute_expires_utc = min(session.expires_utc, configured_expires_utc)
    return session.last_activity_utc <= idle_threshold or absolute_expires_utc <= now


class SessionData(BaseModel):
    """In-memory session data."""

    admin_id: UUID
    generation: int = 1
    created_utc: datetime
    last_activity_utc: datetime
    expires_utc: datetime


class SessionStore:
    """In-memory session store (future: Redis/DB)."""

    def __init__(self) -> None:
        """Initialize empty session store."""
        self._sessions: dict[str, SessionData] = {}
        self.finalization_gate = RLock()
        self.config_revisions = count(1)
        self.applied_config_revision = 0

    def create(
        self,
        admin_id: UUID,
        config: SessionConfig,
        ip_address: str | None = None,
        user_agent: str | None = None,
        *,
        generation: int = 1,
    ) -> str:
        """Create a new session and return session ID."""
        session_id = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        expires = now + timedelta(hours=config.max_hours)

        with self.finalization_gate:
            self.cleanup_expired(config)
            self._sessions[session_id] = SessionData(
                admin_id=admin_id,
                generation=generation,
                created_utc=now,
                last_activity_utc=now,
                expires_utc=expires,
            )
        return session_id

    def get(self, session_id: str) -> SessionData | None:
        """Retrieve session data by ID."""
        with self.finalization_gate:
            return self._sessions.get(session_id)

    def update_activity(self, session_id: str, config: SessionConfig) -> bool:
        """Update last activity timestamp. Returns True if successful."""
        with self.finalization_gate:
            session = self._sessions.get(session_id)
            if not session:
                return False

            now = datetime.now(UTC)
            session.last_activity_utc = now
            return True

    def delete(self, session_id: str) -> bool:
        """Delete a session. Returns True if session existed."""
        with self.finalization_gate:
            return self._sessions.pop(session_id, None) is not None

    async def discard(self, session_id: str) -> bool:
        """Delete a session under the gate without blocking the request loop."""
        return await run_db_work(self.delete, session_id)

    def purge_account(self, account_id: UUID) -> None:
        """Drop all local sessions for an account after its revocation commits."""
        with self.finalization_gate:
            sessions = [
                key for key, value in self._sessions.items() if value.admin_id == account_id
            ]
            for key in sessions:
                self.delete(key)

    def eligible(self, session_id: str, config: SessionConfig) -> SessionData | None:
        """Check store membership and expiry, deleting an expired session."""
        with self.finalization_gate:
            session = self._sessions.get(session_id)
            if session is not None and self._is_expired(session, config, datetime.now(UTC)):
                self.delete(session_id)
                return None
            return session

    def cleanup_expired(self, config: SessionConfig) -> int:
        """Remove expired sessions. Returns number of sessions removed."""
        with self.finalization_gate:
            now = datetime.now(UTC)
            expired = [
                sid
                for sid, session in self._sessions.items()
                if self._is_expired(session, config, now)
            ]
            for sid in expired:
                del self._sessions[sid]
            return len(expired)

    def _is_expired(self, session: SessionData, config: SessionConfig, now: datetime) -> bool:
        """Check if session is expired (idle or absolute timeout)."""
        return _is_session_data_expired(session, config, now)


class SessionMiddleware(BaseHTTPMiddleware):
    """FastAPI middleware for session management."""

    def __init__(
        self,
        app: ASGIApp,
        config: SessionConfig | None = None,
        store: SessionStore | None = None,
        *,
        resolve_current_account: bool = False,
    ) -> None:
        """Initialize session middleware."""
        super().__init__(app)
        self.config = config or SessionConfig()
        self.store = store or SessionStore()
        self.resolve_current_account = resolve_current_account

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        """Process request and validate session."""
        session_id = request.cookies.get(self.config.cookie_name)
        request.state.session_id = None
        request.state.admin_id = None
        request.state.staff_principal = None

        if session_id and self.resolve_current_account:
            engine = getattr(request.app.state, "db_engine", None)
            if engine is not None:
                principal = await run_db_work(
                    self._resolve, engine, session_id, _renews_activity(request)
                )
                if principal is not None:
                    request.state.staff_principal = principal
                    request.state.session_id = session_id
                    request.state.admin_id = principal.account_id
        elif session_id:
            session = self.store.get(session_id)
            if session:
                if self._is_session_expired(session):
                    self.store.delete(session_id)
                else:
                    self.store.update_activity(session_id, self.config)
                    request.state.session_id = session_id
                    request.state.admin_id = session.admin_id

        response = await call_next(request)
        return response

    def _resolve(self, engine: Engine, session_id: str, renew: bool) -> StaffPrincipal | None:
        """Resolve one live cookie by indexed ID lookup and recheck local membership."""
        current = self.store.eligible(session_id, self.config)
        if current is None:
            return None
        try:
            principal = _read_principal(engine, current.admin_id, current.generation)
        except SQLAlchemyError:
            logger.error("Staff session eligibility storage unavailable")
            return None
        with self.store.finalization_gate:
            if self.store.eligible(session_id, self.config) is not current:
                return None
            if principal is None:
                self.store.delete(session_id)
            elif renew:
                self.store.update_activity(session_id, self.config)
            return principal

    def _is_session_expired(self, session: SessionData) -> bool:
        """Check if session has expired."""
        now = datetime.now(UTC)
        return _is_session_data_expired(session, self.config, now)

    def create_session(
        self,
        response: Response,
        admin_id: UUID,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> str:
        """Create a session and set cookie."""
        session_id = self.store.create(admin_id, self.config, ip_address, user_agent)
        response.set_cookie(
            key=self.config.cookie_name,
            value=session_id,
            httponly=self.config.cookie_httponly,
            secure=self.config.cookie_secure,
            samesite=self.config.cookie_samesite,
            max_age=self.config.max_hours * 3600,
        )
        return session_id

    def delete_session(self, response: Response, session_id: str) -> bool:
        """Delete a session and clear cookie."""
        response.delete_cookie(key=self.config.cookie_name)
        return self.store.delete(session_id)


def _read_principal(engine: Engine, account_id: UUID, generation: int) -> StaffPrincipal | None:
    """Run a fresh primary-key projection without constructing an ORM session."""
    with engine.connect() as connection:
        row = connection.execute(
            _PRINCIPAL_QUERY, {"account_id": account_id, "generation": generation}
        ).first()
    if row is None:
        return None
    user_id, role, version, current_generation = row
    return StaffPrincipal(user_id, AdminRole(role), version, current_generation)


def _renews_activity(request: Request) -> bool:
    """Exclude password rotation and account write admission from session renewal."""
    path = request.scope["path"].removeprefix(request.scope.get("root_path", "")).rstrip("/")
    return not (
        path == "/api/admin/auth/password"
        or (request.method != "GET" and path.startswith("/api/admin/accounts"))
    )


def require_staff_principal(request: Request) -> StaffPrincipal:
    """Return the active database-backed staff identity or a generic 401."""
    principal: StaffPrincipal | None = getattr(request.state, "staff_principal", None)
    if principal is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return principal


def require_current_admin(request: Request) -> StaffPrincipal:
    """Require the current database-backed administrator role."""
    principal = require_staff_principal(request)
    if principal.role != AdminRole.ADMIN:
        raise HTTPException(status_code=403, detail="Administrator access required")
    return principal


async def require_admin(request: Request) -> UUID:
    """FastAPI dependency to require admin authentication.

    Args:
        request: FastAPI request

    Returns:
        Admin user ID (UUID)

    Raises:
        HTTPException: 401 if not authenticated
    """
    admin_id: UUID | None = getattr(request.state, "admin_id", None)
    if not admin_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return admin_id
