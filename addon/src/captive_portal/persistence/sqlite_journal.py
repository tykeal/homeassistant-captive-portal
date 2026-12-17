# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Use durable WAL on file databases shared by both listeners."""

import logging
import sqlite3
from contextlib import closing

from sqlalchemy import event
from sqlalchemy.engine import Engine

logger = logging.getLogger("captive_portal.persistence")


def configure_listener_journal(engine: Engine) -> Engine:
    """Configure each physical connection without opening a transaction."""
    event.listen(engine, "connect", _use_durable_journal)
    return engine


def _use_durable_journal(connection: sqlite3.Connection, _record: object) -> None:
    """Allow coherent readers to coexist with synchronously durable writes."""
    with closing(connection.cursor()) as cursor:
        cursor.execute("PRAGMA synchronous=FULL")
        try:
            cursor.execute("PRAGMA journal_mode=WAL").fetchone()
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise
            # Another process can already be opening or migrating the file.
            # This connection keeps FULL durability; future connections retry WAL.
            logger.warning("SQLite WAL initialization deferred (%s)", exc.sqlite_errorcode)
