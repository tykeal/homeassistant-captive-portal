# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Transactions for administrative account mutations."""

from collections.abc import Callable
from sqlite3 import Error as SQLiteError

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session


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
