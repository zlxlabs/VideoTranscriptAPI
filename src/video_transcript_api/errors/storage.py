"""Read failures, distinct from a successful lookup with no matching row."""

from .base import TranscriptAPIError


class StorageReadError(TranscriptAPIError):
    def __init__(self, *, retryable: bool):
        super().__init__("STORAGE_READ_FAILED", retryable=retryable)

    @property
    def status_code(self) -> int:
        return 503 if self.retryable else 500
