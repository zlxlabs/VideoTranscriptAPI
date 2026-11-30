"""A failed dedup read must not become a new task."""

import sqlite3
from contextlib import closing

import pytest

from src.video_transcript_api.api.services.task_dedup import logger
from src.video_transcript_api.cache.cache_manager import CacheManager


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


@pytest.mark.parametrize("lookup", ["url", "media"])
def test_create_task_propagates_dedup_read_failure_without_inserting(cm, monkeypatch, lookup):
    url = "https://youtu.be/existing"
    media = {"platform": "youtube", "media_id": "existing"}
    cm.create_task(url, **media)

    failing_call = 1 if lookup == "url" else 2
    request_url = url if lookup == "url" else "https://www.youtube.com/watch?v=existing"
    original_get_cursor = cm._get_cursor
    read_error = sqlite3.OperationalError("database is locked")
    cursor_calls = 0

    def fail_target_read():
        nonlocal cursor_calls
        cursor_calls += 1
        # Fail only this read; later cursor calls could still insert a row.
        if cursor_calls == failing_call:
            raise read_error
        return original_get_cursor()

    with closing(sqlite3.connect(cm.db_path)) as reader:
        count_sql = "SELECT COUNT(*) FROM task_status"
        before = reader.execute(count_sql).fetchone()[0]
        assert before == 1
        monkeypatch.setattr(cm, "_get_cursor", fail_target_read)
        messages = []
        sink_id = logger.add(messages.append, level="ERROR")
        try:
            with pytest.raises(sqlite3.OperationalError) as caught:
                cm.create_task(request_url, **media)
        finally:
            logger.remove(sink_id)

        assert reader.execute(count_sql).fetchone()[0] == before

    assert caught.value is read_error
    assert cursor_calls == failing_call
    failures = [m.record for m in messages if "TASK-DEDUP-READ-FAILED" in m]
    assert len(failures) == 1
    assert failures[0]["level"].name == "ERROR"
    assert f"lookup={lookup}" in failures[0]["message"]
    assert str(read_error) in failures[0]["message"]
