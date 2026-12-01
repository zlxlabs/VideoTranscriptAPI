"""Exact cache-variant and generation selection for write paths."""
from pathlib import Path
from typing import Any, Optional

from ..utils.logging import setup_logger

logger = setup_logger("variant_isolation")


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
