"""Unit tests for TaskDedup extracted from CacheManager contracts."""

import pytest

from loguru import logger as loguru_logger

from src.video_transcript_api.api.services.task_dedup import TaskDedup
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.utils.task_status import TaskStatus


@pytest.fixture
def cm(tmp_path):
    """Create an isolated CacheManager with its normal connection lifecycle."""
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


@pytest.fixture
def dedup(cm):
    """Create TaskDedup with the existing CacheManager instance."""
    return TaskDedup(cm)


def _create_task_at_time(cm, url, platform, media_id, status, timestamp):
    """Insert a task and make ordering deterministic for dedup assertions."""
    task = cm.create_task(url=url, platform=platform, media_id=media_id)
    cm.update_task_status(task["task_id"], status, platform=platform, media_id=media_id)
    with cm._get_cursor() as cursor:
        cursor.execute(
            "UPDATE task_status SET created_at = ? WHERE task_id = ?",
            (timestamp, task["task_id"]),
        )
    return task


class TestTaskDedup:
    """Contracts moved from CacheManager's URL and media dedup methods."""

    def test_url_lookup_returns_existing_task_fields(self, cm, dedup):
        url = "https://example.com/url-match"
        task = _create_task_at_time(
            cm, url, "youtube", "url-match", TaskStatus.QUEUED, "2026-01-01 00:00:00"
        )

        result = dedup.get_existing_task_by_url(url)

        assert result is not None
        assert result["task_id"] == task["task_id"]
        assert result["view_token"] == task["view_token"]
        assert result["platform"] == "youtube"
        assert result["media_id"] == "url-match"

    def test_url_lookup_prioritizes_success_over_later_processing(self, cm, dedup):
        url = "https://example.com/url-priority"
        success_task = _create_task_at_time(
            cm, url, "youtube", "url-priority", TaskStatus.SUCCESS, "2026-01-01 00:00:00"
        )
        _create_task_at_time(
            cm, url, "youtube", "url-priority", TaskStatus.PROCESSING, "2026-01-01 01:00:00"
        )

        result = dedup.get_existing_task_by_url(url)

        assert result is not None
        assert result["task_id"] == success_task["task_id"]

    def test_url_lookup_returns_none_when_missing(self, dedup):
        assert dedup.get_existing_task_by_url("https://example.com/missing") is None

    def test_media_lookup_returns_existing_task_fields(self, cm, dedup):
        task = _create_task_at_time(
            cm,
            "https://youtu.be/media-match",
            "youtube",
            "media-match",
            TaskStatus.QUEUED,
            "2026-01-01 00:00:00",
        )

        result = dedup.get_existing_task_by_media("youtube", "media-match")

        assert result is not None
        assert result["task_id"] == task["task_id"]
        assert result["view_token"] == task["view_token"]
        assert result["url"] == "https://youtu.be/media-match"

    def test_media_lookup_prioritizes_calibrating_over_earlier_failed(self, cm, dedup):
        _create_task_at_time(
            cm,
            "https://example.com/media-priority/failed",
            "youtube",
            "media-priority",
            TaskStatus.FAILED,
            "2026-01-01 00:00:00",
        )
        calibrating_task = _create_task_at_time(
            cm,
            "https://example.com/media-priority/calibrating",
            "youtube",
            "media-priority",
            TaskStatus.CALIBRATING,
            "2026-01-01 01:00:00",
        )

        result = dedup.get_existing_task_by_media("youtube", "media-priority")

        assert result is not None
        assert result["task_id"] == calibrating_task["task_id"]

    @pytest.mark.parametrize(
        ("platform", "media_id"),
        [(None, "id"), ("youtube", None), ("", "id"), ("youtube", "")],
    )
    def test_media_lookup_returns_none_for_empty_key(self, dedup, platform, media_id):
        assert dedup.get_existing_task_by_media(platform, media_id) is None

    def test_media_lookup_respects_speaker_recognition(self, cm, dedup):
        cm.create_task(
            url="https://example.com/speaker-match",
            platform="youtube",
            media_id="speaker-match",
            use_speaker_recognition=True,
        )

        assert (
            dedup.get_existing_task_by_media(
                "youtube", "speaker-match", use_speaker_recognition=False
            )
            is None
        )


class TestDownloadSourceTaskDedup:
    """Download-source namespace isolation for task dedup and token binding."""

    def test_native_then_download_url_dedup_and_token_are_isolated(self, cm, dedup):
        url = "https://www.youtube.com/watch?v=vid_order_1"
        dl_url = "https://cdn.example.com/media/a.mp4?token=secret_order_1"

        native = cm.create_task(url=url, platform="youtube", media_id="vid_order_1")

        assert dedup.get_existing_task_by_url(url, download_url=dl_url) is None
        assert (
            dedup.get_existing_task_by_media(
                "youtube", "vid_order_1", download_url=dl_url
            )
            is None
        )

        dl_task = cm.create_task(
            url=url,
            platform="youtube",
            media_id="vid_order_1",
            download_url=dl_url,
        )

        assert dl_task["view_token"] != native["view_token"]
        stored_dl = cm.get_task_by_id(dl_task["task_id"])
        assert stored_dl["platform"] == "download_source"
        assert stored_dl["media_id"].startswith("dl_")
        assert dedup.get_existing_task_by_url(url)["task_id"] == native["task_id"]
        assert (
            dedup.get_existing_task_by_url(url, download_url=dl_url)["task_id"]
            == dl_task["task_id"]
        )
        assert (
            dedup.get_existing_task_by_media("youtube", "vid_order_1")["task_id"]
            == native["task_id"]
        )
        assert (
            dedup.get_existing_task_by_media(
                "youtube", "vid_order_1", download_url=dl_url
            )["task_id"]
            == dl_task["task_id"]
        )

    def test_download_url_then_native_dedup_and_token_are_isolated(self, cm, dedup):
        url = "https://www.youtube.com/watch?v=vid_order_2"
        dl_url = "https://cdn.example.com/media/b.mp4?token=secret_order_2"

        dl_task = cm.create_task(
            url=url,
            platform="youtube",
            media_id="vid_order_2",
            download_url=dl_url,
        )

        assert dedup.get_existing_task_by_url(url) is None
        assert dedup.get_existing_task_by_media("youtube", "vid_order_2") is None

        native = cm.create_task(url=url, platform="youtube", media_id="vid_order_2")

        assert native["view_token"] != dl_task["view_token"]
        assert dedup.get_existing_task_by_url(url)["task_id"] == native["task_id"]
        assert (
            dedup.get_existing_task_by_media("youtube", "vid_order_2")["task_id"]
            == native["task_id"]
        )
        assert (
            dedup.get_existing_task_by_url(url, download_url=dl_url)["task_id"]
            == dl_task["task_id"]
        )

    def test_two_different_download_urls_for_same_url_are_isolated(self, cm, dedup):
        url = "https://www.youtube.com/watch?v=vid_two_dl"
        dl_a = "https://cdn.example.com/media.mp4?token=secret_dl_a"
        dl_b = "https://cdn.example.com/media.mp4?token=secret_dl_b"

        task_a = cm.create_task(
            url=url,
            platform="youtube",
            media_id="vid_two_dl",
            download_url=dl_a,
        )
        assert dedup.get_existing_task_by_url(url, download_url=dl_b) is None
        assert (
            dedup.get_existing_task_by_media(
                "youtube", "vid_two_dl", download_url=dl_b
            )
            is None
        )

        task_b = cm.create_task(
            url=url,
            platform="youtube",
            media_id="vid_two_dl",
            download_url=dl_b,
        )
        task_a_repeat = cm.create_task(
            url=url,
            platform="youtube",
            media_id="vid_two_dl",
            download_url=dl_a,
        )
        task_a_speaker = cm.create_task(
            url=url,
            platform="youtube",
            media_id="vid_two_dl",
            download_url=dl_a,
            use_speaker_recognition=True,
        )

        assert task_a["view_token"] != task_b["view_token"]
        assert task_a_repeat["view_token"] == task_a["view_token"]
        assert task_a_speaker["view_token"] != task_a["view_token"]
        assert (
            cm.get_task_by_id(task_a["task_id"])["media_id"]
            != cm.get_task_by_id(task_b["task_id"])["media_id"]
        )

    def test_legacy_and_child_rows_never_cross_match_namespaces(self, cm, dedup):
        url = "https://www.youtube.com/watch?v=vid_legacy_ns"
        legacy_dl = "https://cdn.example.com/legacy.mp4?sig=legacy_query_marker"

        with cm._get_cursor() as cursor:
            cursor.execute(
                """INSERT INTO task_status
                   (task_id, view_token, url, download_url, use_speaker_recognition,
                    status, platform, media_id)
                   VALUES (?, ?, ?, ?, 0, 'success', 'youtube', 'vid_legacy_ns')""",
                ("task_legacy_dl", "view_legacy_dl", url, legacy_dl),
            )

        assert dedup.get_existing_task_by_url(url) is None
        assert dedup.get_existing_task_by_media("youtube", "vid_legacy_ns") is None
        assert dedup.get_existing_task_by_url(url, download_url=legacy_dl) is None
        assert (
            dedup.get_existing_task_by_media(
                "youtube", "vid_legacy_ns", download_url=legacy_dl
            )
            is None
        )

        new_dl = cm.create_task(
            url=url,
            platform="youtube",
            media_id="vid_legacy_ns",
            download_url=legacy_dl,
        )
        new_dl_row = cm.get_task_by_id(new_dl["task_id"])
        assert new_dl["view_token"] != "view_legacy_dl"

        # Simulate a recalibrate/resummarize child row whose download_url column is NULL.
        with cm._get_cursor() as cursor:
            cursor.execute(
                """INSERT INTO task_status
                   (task_id, view_token, url, download_url, use_speaker_recognition,
                    status, platform, media_id)
                   VALUES (?, ?, ?, NULL, 0, 'processing', ?, ?)""",
                (
                    "task_recal_child",
                    new_dl["view_token"],
                    url,
                    new_dl_row["platform"],
                    new_dl_row["media_id"],
                ),
            )

        assert dedup.get_existing_task_by_url(url) is None
        assert dedup.get_existing_task_by_media("youtube", "vid_legacy_ns") is None

    def test_download_source_isolation_emits_visibility_log_without_raw_url(self, cm):
        query_marker = "private_query_marker_999"
        dl_url = f"https://cdn.example.com/private/audio.mp3?sig={query_marker}"
        messages = []
        sink_id = loguru_logger.add(lambda msg: messages.append(str(msg)), level="DEBUG")
        try:
            cm.create_task(
                url="https://www.youtube.com/watch?v=vid_vis_log",
                platform="youtube",
                media_id="vid_vis_log",
                download_url=dl_url,
            )
        finally:
            loguru_logger.remove(sink_id)

        assert any(
            "download-source-namespace-isolated" in message for message in messages
        ), f"Expected visibility log, got: {messages}"
        assert all(query_marker not in message for message in messages)
        assert all("cdn.example.com/private/audio.mp3" not in message for message in messages)
