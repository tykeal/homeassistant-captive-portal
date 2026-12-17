# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Durable, expiry-only copy of the configuration preceding Disable."""

from sqlmodel import Field, SQLModel


class OmadaExpirySettings(SQLModel, table=True):
    """Keep the original settings ciphertext available after editing or restart."""

    __tablename__ = "omada_expiry_settings"

    id: int = Field(default=1, primary_key=True)
    config_json: str = Field(repr=False)
