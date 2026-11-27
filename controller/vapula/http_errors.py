"""Errors shared by Vapula HTTP route families."""

import errno
import sqlite3

STORAGE_FULL_MESSAGE = "controller storage is full; try again shortly"
STORAGE_FULL_RETRY_AFTER = 30


class BadInput(Exception):
    """A refused request body; the router answers 400 {"error": message, "field": field}."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field, self.message = field, message


def is_storage_full(exc: BaseException) -> bool:
    """True when *exc* indicates the controller filesystem or SQLite database is out of space."""
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return "database or disk is full" in msg or "disk i/o error" in msg
    if isinstance(exc, OSError):
        return exc.errno == errno.ENOSPC
    return False
