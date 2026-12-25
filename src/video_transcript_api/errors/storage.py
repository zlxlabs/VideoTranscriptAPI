"""Strict storage read errors shared by cache and view-token readers."""

import sqlite3

from .base import TranscriptAPIError


class StorageReadError(TranscriptAPIError):
    """An unsuccessful read, distinct from a confirmed missing record.

    SQLite database failures and filesystem I/O failures can be retried by the
    caller; malformed data and unexpected exceptions are not marked retryable.
    The original exception is preserved via exception chaining.
    """

    def __init__(self, operation: str, cause: Exception):
        super().__init__(operation, retryable=self.is_retryable(cause))

    @staticmethod
    def is_retryable(exc: Exception) -> bool:
        if isinstance(exc, StorageReadError):
            return exc.retryable
        return isinstance(exc, (sqlite3.DatabaseError, OSError))
