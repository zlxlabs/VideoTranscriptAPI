"""Storage failures must not be treated as a missing record."""

from .base import TranscriptAPIError


class StorageReadError(TranscriptAPIError):
    """A failed storage read, either transient or due to corrupt data."""

    @property
    def status_code(self) -> int:
        return 503 if self.retryable else 500
