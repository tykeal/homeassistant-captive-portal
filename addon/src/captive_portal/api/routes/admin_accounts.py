# SPDX-FileCopyrightText: 2025 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Administrator-only account management API."""

from datetime import datetime
from typing import Self
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from pydantic.json_schema import SkipJsonSchema

from captive_portal.api.routes.account_boundary import (
    AccountEmail,
    AccountRoute,
    AccountUsername,
    account_authority,
    account_engine,
    account_responses,
    account_security,
    clear_account_cookies,
)
from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.persistence.database import run_db_work
from captive_portal.services.admin_account_service import (
    AccountEdit,
    NewAccount,
    create_account,
    edit_account,
    read_accounts,
    remove_account,
)
from captive_portal.utils.time_utils import as_utc

router = APIRouter(prefix="/api/admin/accounts", tags=["admin-accounts"], route_class=AccountRoute)


class AdminAccountCreate(BaseModel):
    """Create an active account with an explicit role and initial credential."""

    model_config = ConfigDict(extra="forbid")

    username: AccountUsername
    email: AccountEmail
    role: AdminRole
    password: str = Field(repr=False)


def _omitted() -> None:
    """Represent an omitted edit field without a JSON-schema default."""
    return


class AdminAccountUpdate(BaseModel):
    """All edit fields are optional but non-null when provided."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"minProperties": 1})
    email: AccountEmail | SkipJsonSchema[None] = Field(default_factory=_omitted)
    role: AdminRole | SkipJsonSchema[None] = Field(default_factory=_omitted)
    active: StrictBool | SkipJsonSchema[None] = Field(default_factory=_omitted)

    @model_validator(mode="after")
    def require_changes(self) -> Self:
        """Require at least one supplied field and disallow explicit null values."""
        if not self.model_fields_set or any(
            getattr(self, field) is None for field in self.model_fields_set
        ):
            raise ValueError("Empty or null account edit")
        return self


class AdminAccountResponse(BaseModel):
    """Public staff record without credentials or internal revision counters."""

    id: UUID
    username: str
    email: str
    role: AdminRole
    active: bool
    last_login_utc: datetime | None

    @classmethod
    def from_account(cls, account: AdminUser) -> "AdminAccountResponse":
        """Construct only public fields and normalize SQLite dates to UTC."""
        return cls(
            id=account.id,
            username=account.username,
            email=account.email,
            role=account.role,
            active=account.active,
            last_login_utc=as_utc(account.last_login_utc) if account.last_login_utc else None,
        )


@router.get("", responses=account_responses(200, 401, 403, 503))
async def list_admin_accounts(request: Request) -> list[AdminAccountResponse]:
    """List sorted account records for the active administrator."""
    accounts = await run_db_work(read_accounts, account_engine(request))
    return [AdminAccountResponse.from_account(account) for account in accounts]


@router.post("", status_code=201, responses=account_responses(201, 401, 403, 409, 413, 422, 503))
async def create_admin_account(
    request: Request,
    account: AdminAccountCreate,
) -> AdminAccountResponse:
    """Create an active account as an administrator with matching CSRF."""
    created = await create_account(
        account_engine(request),
        account_authority(request),
        account_security(request),
        NewAccount(account.username, account.email, account.role, account.password),
    )
    return AdminAccountResponse.from_account(created)


@router.patch("/{admin_id}", responses=account_responses(200, 401, 403, 404, 409, 422, 503))
async def update_admin_account(
    request: Request,
    response: Response,
    admin_id: UUID,
    updates: AdminAccountUpdate,
) -> AdminAccountResponse:
    """Edit profile fields as an administrator with matching CSRF."""
    updated, clear = await edit_account(
        account_engine(request),
        account_authority(request),
        admin_id,
        AccountEdit(email=updates.email, role=updates.role, active=updates.active),
    )
    if clear:
        clear_account_cookies(request, response)
    return AdminAccountResponse.from_account(updated)


@router.delete(
    "/{admin_id}", status_code=204, responses=account_responses(204, 401, 403, 404, 409, 422, 503)
)
async def delete_admin_account(request: Request, admin_id: UUID) -> Response:
    """Remove another account as an administrator with matching CSRF."""
    await remove_account(account_engine(request), account_authority(request), admin_id)
    return Response(status_code=204)
