"""Exact cache-variant and generation selection for write paths."""
import hashlib
from pathlib import Path
from typing import Any, Optional

from ..utils.logging import setup_logger

logger = setup_logger("variant_isolation")

DOWNLOAD_SOURCE_NAMESPACE = "download_source"


def resolve_media_storage_identity(
    platform: Optional[str],
    media_id: Optional[str],
    *,
    download_url: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve the durable (platform, media_id) storage identity.

    Native link submissions keep their parsed (platform, media_id). Local
    uploads stay in their ``local_upload`` namespace. Requests carrying a
    separate ``download_url`` are isolated into ``DOWNLOAD_SOURCE_NAMESPACE``
    with a deterministic, path-safe, non-plaintext media_id derived from the
    normalized download URL.
    """
    if platform == "local_upload":
        return platform, media_id
    if download_url is None:
        return platform, media_id
    if not isinstance(download_url, str):
        raise TypeError("download_url must be a string or None")
    normalized_download_url = download_url.strip()
    if not normalized_download_url:
        return platform, media_id

    digest = hashlib.sha256(
        normalized_download_url.encode("utf-8")
    ).hexdigest()[:32]
    storage_media_id = f"dl_{digest}"
    if platform != DOWNLOAD_SOURCE_NAMESPACE or media_id != storage_media_id:
        logger.info(
            "download-source-namespace-isolated: source_platform={} "
            "storage_platform={} storage_media_id={}",
            platform or "unknown",
            DOWNLOAD_SOURCE_NAMESPACE,
            storage_media_id,
        )
    return DOWNLOAD_SOURCE_NAMESPACE, storage_media_id


class CacheGenerationMismatch(RuntimeError):
    """A writer has no generation or no longer targets the published one."""


def generation_from_exact_snapshot(cache_data: Optional[dict]) -> Optional[str]:
    """Keep the generation of the content already read by ViewTokenResolver.

    The resolver uses get_cache(exact_variant=True) first, then may return a
    sibling for display. Reject that sibling for writes. A second lookup here
    could instead attach a new generation to the old transcript.
    """
    if cache_data and bool(cache_data.get("use_speaker_recognition")) == bool(
        cache_data.get("task_info", {}).get("use_speaker_recognition")
    ):
        return cache_data.get("files_loc")
    return None


def require_cache_generation(
    expected_files_loc: Optional[str], platform: str, media_id: str, *, caller: str,
) -> str:
    """Reject a missing generation before reading or modifying cache state."""
    if not expected_files_loc:
        error = f"CACHE-GENERATION-REQUIRED: {platform}/{media_id} caller={caller}"
        logger.error(error)
        raise CacheGenerationMismatch(error)
    return expected_files_loc


def resolve_variant_artifact_dir(
    cache_manager: Any,
    platform: str,
    media_id: str,
    use_speaker_recognition: bool,
    *,
    expected_files_loc: str,
    caller: Optional[str] = None,
) -> Optional[Path]:
    """Resolve only the exact variant and reject stale generation handoffs."""
    if caller is not None:
        require_cache_generation(expected_files_loc, platform, media_id, caller=caller)
    variant = int(bool(use_speaker_recognition))
    with cache_manager._get_cursor() as cursor:
        cursor.execute(
            "SELECT files_loc FROM video_cache "
            "WHERE platform = ? AND media_id = ? AND use_speaker_recognition = ?",
            (platform, media_id, variant),
        )
        row = cursor.fetchone()
    if row is None:
        return None
    files_loc = row["files_loc"]
    if files_loc != expected_files_loc:
        error = (
            f"CACHE-GENERATION-MISMATCH: cache generation superseded for {platform}/{media_id} "
            f"variant={variant} expected={expected_files_loc!r} current={files_loc!r}"
        )
        if caller is not None:
            error = f"{error} caller={caller}"
            logger.error(error)
        raise CacheGenerationMismatch(error)
    return cache_manager.cache_dir / Path(files_loc)
