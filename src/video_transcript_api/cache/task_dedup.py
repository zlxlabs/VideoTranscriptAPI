"""Task deduplication coordinated through an existing CacheManager."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Optional

from .variant_isolation import (
    DOWNLOAD_SOURCE_NAMESPACE,
    resolve_media_storage_identity,
)
from ..utils.logging import setup_logger

if TYPE_CHECKING:
    from .cache_manager import CacheManager


logger = setup_logger("task_dedup")

# Ordinary link rows only. Upload roots record the caller source address with
# platform='local_upload' and an empty view_token; matching them would hand a
# later link submission that blank token.
_LINK_NAMESPACE_SQL = (
    "COALESCE(platform, '') != 'local_upload' "
    "AND view_token IS NOT NULL AND view_token != ''"
)
_NATIVE_LINK_NAMESPACE_SQL = (
    f"{_LINK_NAMESPACE_SQL} "
    f"AND COALESCE(platform, '') != '{DOWNLOAD_SOURCE_NAMESPACE}' "
    "AND COALESCE(TRIM(download_url), '') = ''"
)


class TaskDedup:
    """Find existing tasks without owning database connections or state."""

    def __init__(self, cache_manager: CacheManager):
        """Use the application's existing CacheManager instance."""
        self._cache_manager = cache_manager

    def get_existing_task_by_url(
        self,
        url: str,
        use_speaker_recognition: bool = False,
        download_url: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find an existing task with the same URL, speaker setting, and namespace."""
        storage_platform, storage_media_id = resolve_media_storage_identity(
            None, None, download_url=download_url
        )
        if storage_platform == DOWNLOAD_SOURCE_NAMESPACE:
            namespace_sql = f"platform = ? AND media_id = ? AND {_LINK_NAMESPACE_SQL}"
            params: tuple[Any, ...] = (
                url,
                use_speaker_recognition,
                storage_platform,
                storage_media_id,
            )
        else:
            namespace_sql = _NATIVE_LINK_NAMESPACE_SQL
            params = (url, use_speaker_recognition)

        try:
            with self._cache_manager._get_cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id, view_token, url, download_url, use_speaker_recognition, status,
                           title, author, platform, media_id, cache_id, created_at
                    FROM task_status
                    WHERE url = ? AND use_speaker_recognition = ?
                      AND {namespace_sql}
                    ORDER BY
                        {self._cache_manager._TASK_STATUS_PRIORITY_ORDER_BY}
                    LIMIT 1
                    """,
                    params,
                )

                row = cursor.fetchone()
                if row:
                    task_info = {
                        "task_id": row[0],
                        "view_token": row[1],
                        "url": row[2],
                        "download_url": row[3],
                        "use_speaker_recognition": bool(row[4]),
                        "status": row[5],
                        "title": row[6],
                        "author": row[7],
                        "platform": row[8],
                        "media_id": row[9],
                        "cache_id": row[10],
                        "created_at": row[11],
                    }
                    logger.debug(
                        f"找到现有任务: {task_info['task_id']}, "
                        f"状态: {task_info['status']}, URL: {url}"
                    )
                    return task_info

                logger.debug(
                    f"未找到现有任务: URL={url}, "
                    f"use_speaker_recognition={use_speaker_recognition}"
                )
                return None
        except Exception as exc:
            logger.error("TASK-DEDUP-READ-FAILED lookup=url: {}", exc)
            raise

    def get_existing_task_by_media(
        self,
        platform: str,
        media_id: str,
        use_speaker_recognition: bool = False,
        download_url: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find an existing task with the same storage identity and speaker setting."""
        storage_platform, storage_media_id = resolve_media_storage_identity(
            platform, media_id, download_url=download_url
        )
        if not storage_platform or not storage_media_id:
            return None

        namespace_sql = (
            _LINK_NAMESPACE_SQL
            if storage_platform == DOWNLOAD_SOURCE_NAMESPACE
            else _NATIVE_LINK_NAMESPACE_SQL
        )

        try:
            with self._cache_manager._get_cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id, view_token, url, download_url, use_speaker_recognition, status,
                           title, author, platform, media_id, cache_id, created_at
                    FROM task_status
                    WHERE platform = ? AND media_id = ? AND use_speaker_recognition = ?
                      AND {namespace_sql}
                    ORDER BY
                        {self._cache_manager._TASK_STATUS_PRIORITY_ORDER_BY}
                    LIMIT 1
                    """,
                    (storage_platform, storage_media_id, use_speaker_recognition),
                )

                row = cursor.fetchone()
                if row:
                    task_info = {
                        "task_id": row[0],
                        "view_token": row[1],
                        "url": row[2],
                        "download_url": row[3],
                        "use_speaker_recognition": bool(row[4]),
                        "status": row[5],
                        "title": row[6],
                        "author": row[7],
                        "platform": row[8],
                        "media_id": row[9],
                        "cache_id": row[10],
                        "created_at": row[11],
                    }
                    logger.debug(
                        f"通过平台+媒体ID找到现有任务: {task_info['task_id']}, "
                        f"状态: {task_info['status']}, "
                        f"platform={storage_platform}, media_id={storage_media_id}"
                    )
                    return task_info

                logger.debug(
                    "未通过平台+媒体ID找到现有任务: "
                    f"platform={storage_platform}, media_id={storage_media_id}"
                )
                return None
        except Exception as exc:
            logger.error("TASK-DEDUP-READ-FAILED lookup=media: {}", exc)
            raise
