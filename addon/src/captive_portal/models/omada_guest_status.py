# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Private evidence published by the guest listener."""

from datetime import datetime

from sqlmodel import Field, SQLModel


class OmadaGuestStatus(SQLModel, table=True):
    """Singleton report for a checked runtime; contains no controller credentials."""

    __tablename__ = "omada_guest_status"

    id: int = Field(default=1, primary_key=True)
    settings_revision: int
    runtime_generation: str = Field(max_length=32)
    state: str = Field(max_length=16)
    last_checked_utc: datetime | None = Field(default=None)
    access_confirmed: bool = Field(default=False)
