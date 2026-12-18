# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""SQLite migration connection management and schema upgrades."""

import logging
from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy import inspect
from sqlalchemy.engine import Connection, Engine


@contextmanager
def migration_connection(bind: Engine | Connection) -> Generator[Connection, None, None]:
    """Use the schema upgrade transaction, or open one for a standalone migration."""
    if isinstance(bind, Connection):
        yield bind
    else:
        with bind.begin() as conn:
            yield conn


def migrate_omada_openapi_fields(bind: Engine | Connection) -> None:
    """Add OpenAPI credential and mode columns with legacy-compatible defaults."""
    logger = logging.getLogger("captive_portal.persistence")
    new_columns = {
        "client_id": "VARCHAR(255) DEFAULT ''",
        "encrypted_client_secret": "VARCHAR(1024) DEFAULT ''",
        "openapi_mode": "VARCHAR(16) DEFAULT 'auto'",
    }

    with migration_connection(bind) as conn:
        inspector = inspect(conn)
        if not inspector.has_table("omada_config"):
            return
        columns = {column["name"] for column in inspector.get_columns("omada_config")}
        for column, definition in new_columns.items():
            if column not in columns:
                conn.exec_driver_sql(f"ALTER TABLE omada_config ADD COLUMN {column} {definition}")
                logger.info("Migrated omada_config table: added %s column.", column)
        conn.exec_driver_sql(
            "UPDATE omada_config "
            "SET client_id = COALESCE(client_id, ''), "
            "encrypted_client_secret = COALESCE(encrypted_client_secret, ''), "
            "openapi_mode = COALESCE(NULLIF(openapi_mode, ''), 'auto')"
        )


def migrate_omada_reload_fields(conn: Connection) -> None:
    """Distinguish empty and partial upgrade rows without guessing disablement."""
    columns = {column["name"] for column in inspect(conn).get_columns("omada_config")}
    additions = {
        "settings_revision": "INTEGER NOT NULL DEFAULT 0",
        "accepted_utc": "DATETIME",
        "intent": "VARCHAR(16) NOT NULL DEFAULT 'unset'",
    }
    for column, definition in additions.items():
        if column not in columns:
            conn.exec_driver_sql(f"ALTER TABLE omada_config ADD COLUMN {column} {definition}")
    if "intent" not in columns:
        conn.exec_driver_sql(
            "UPDATE omada_config SET intent = 'enabled' WHERE "
            "trim(controller_url) <> '' OR trim(username) <> '' OR "
            "trim(encrypted_password) <> '' OR trim(client_id) <> '' OR "
            "trim(encrypted_client_secret) <> '' OR trim(controller_id) <> '' OR "
            "trim(site_name) NOT IN ('', 'Default') OR openapi_mode <> 'auto' OR verify_ssl = 0"
        )


def migrate_admin_account_fields(conn: Connection) -> None:
    """Fence live sessions and redact only legacy sign-in audit rows."""
    columns = {column["name"] for column in inspect(conn).get_columns("adminuser")}
    if "session_generation" not in columns:
        conn.exec_driver_sql(
            "ALTER TABLE adminuser ADD COLUMN session_generation INTEGER NOT NULL DEFAULT 1"
        )
    conn.exec_driver_sql(
        "UPDATE audit_log SET actor = CASE WHEN outcome = 'failure' THEN 'unknown' "
        "ELSE actor END, target_id = NULL "
        "WHERE action = 'admin.login' AND target_type = 'session' "
        "AND (target_id IS NOT NULL OR (outcome = 'failure' AND actor <> 'unknown'))"
    )
