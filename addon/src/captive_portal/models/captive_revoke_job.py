# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Durable revocation work for captive writes and confirmed grant expiry."""

from datetime import datetime
from uuid import UUID

from sqlmodel import Field, SQLModel


class CaptiveRevokeJob(SQLModel, table=True):
    """Track a possible controller grant separately from local guest eligibility."""

    __tablename__ = "captive_revoke_job"

    id: UUID = Field(primary_key=True)
    mac: str = Field(index=True)
    target_json: str = Field(repr=False)
    due_utc: datetime = Field(index=True)
    expiry: bool = Field(default=False)
    claim: UUID | None = Field(default=None)
    claim_until: datetime | None = Field(default=None)
    confirmed_utc: datetime | None = Field(default=None)
