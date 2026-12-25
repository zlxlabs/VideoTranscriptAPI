"""统一错误分类体系

提供项目级别的错误基类和分类函数，覆盖网络、下载、转录等场景。
LLM 相关错误保留在 llm/core/errors.py 中，此处不重复定义。
"""

from .base import TranscriptAPIError
from .network import (
    NetworkError,
    DownloadTimeoutError,
    HTTPForbiddenError,
    ResolverAuthError,
    ResolverServerError,
)
from .transcription import ASRConnectionError, EmptyTranscriptError
from .download import (
    DownloadFailedError,
    InvalidMediaError,
    InvalidURLError,
    NonVideoContentError,
    ResolverResolveError,
    ResolverResponseError,
)

class StorageReadError(TranscriptAPIError):
    """Read failure, distinct from a successful lookup with no matching row."""

    def __init__(self, *, retryable: bool):
        super().__init__("STORAGE_READ_FAILED", retryable=retryable)

    @property
    def status_code(self) -> int:
        return 503 if self.retryable else 500


__all__ = [
    "TranscriptAPIError",
    "StorageReadError",
    "NetworkError",
    "DownloadTimeoutError",
    "HTTPForbiddenError",
    "ResolverAuthError",
    "ResolverServerError",
    "ASRConnectionError",
    "EmptyTranscriptError",
    "DownloadFailedError",
    "InvalidMediaError",
    "InvalidURLError",
    "NonVideoContentError",
    "ResolverResolveError",
    "ResolverResponseError",
]
