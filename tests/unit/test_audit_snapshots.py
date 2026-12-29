import sqlite3
from contextlib import closing

import pytest

from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.logging.audit_logger import AuditLogger


@pytest.fixture
def cache(tmp_path):
    manager = CacheManager(str(tmp_path / "cache"))
    yield manager
    manager.close()


@pytest.fixture
def audit(cache):
    logger = AuditLogger(cache.db_path)
    yield logger
    logger.close()


def test_history_status_rejects_non_terminal_values():
    from fastapi import HTTPException
    from video_transcript_api.api.routes.audit import _normalize_history_status

    assert _normalize_history_status(None) == "success"
    assert _normalize_history_status("all") == "all"
    with pytest.raises(HTTPException) as exc_info:
        _normalize_history_status("processing")
    assert exc_info.value.status_code == 422


def _task(task_id="task-1", **overrides):
    value = {
        "task_id": task_id,
        "view_token": "view-live",
        "title": "Title",
        "author": "Author",
        "platform": "youtube",
        "status": "success",
        "calibration_status": "full",
        "summary_status": "generated",
        "submitted_by": "user-1",
        "processing_options": {"calibrate": True},
        "completed_at": "2026-07-15 10:00:00",
    }
    value.update(overrides)
    return value


def test_schema_migration_is_idempotent(tmp_path):
    from video_transcript_api.utils.logging.audit_logger import CURRENT_SCHEMA_VERSION

    path = tmp_path / "audit.db"
    first = AuditLogger(path)
    first.close()
    second = AuditLogger(path)
    with second._get_cursor() as cursor:
        assert cursor.execute("SELECT version FROM schema_version").fetchall() == [(CURRENT_SCHEMA_VERSION,)]
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(task_audit_snapshots)")}
    assert {"task_id", "view_token", "content_expired", "processing_options", "chapters_status"} <= columns
    second.close()


def test_archive_upsert_and_expire_are_idempotent(audit):
    audit.archive_task_snapshot(_task(title="First"))
    audit.archive_task_snapshot(_task(title="Updated"))
    snapshot = audit.get_task_snapshot("task-1")
    assert snapshot["title"] == "Updated"
    assert snapshot["view_token"] == "view-live"

    assert audit.expire_task_snapshot("task-1") is True
    assert audit.expire_task_snapshot("task-1") is False
    snapshot = audit.get_task_snapshot("task-1")
    assert snapshot["view_token"] is None
    assert snapshot["content_expired"] is True


def test_rearchive_does_not_revive_expired_capability(audit):
    audit.archive_task_snapshot(_task(title="Before"))
    audit.expire_task_snapshot("task-1")

    audit.archive_task_snapshot(_task(title="After"))

    snapshot = audit.get_task_snapshot("task-1")
    assert snapshot["title"] == "After"
    assert snapshot["content_expired"] is True
    assert snapshot["view_token"] is None


def _old_task(cache, **kwargs):
    created = cache.create_task("https://example.com/old", **kwargs)
    assert cache.update_task_status(created["task_id"], "success", title="Original")
    with cache._get_cursor() as cursor:
        cursor.execute(
            "UPDATE task_status SET completed_at='2020-01-01 00:00:00', title='Updated' WHERE task_id=?",
            (created["task_id"],),
        )
    return created


@pytest.mark.parametrize("snapshot_state", ["live", "already_expired", "absent"])
def test_cleanup_rolls_back_task_snapshot_and_pending_notification(cache, audit, snapshot_state):
    task_id = _old_task(cache)["task_id"]
    if snapshot_state == "already_expired":
        assert audit.expire_task_snapshot(task_id)
    elif snapshot_state == "absent":
        with cache._get_cursor() as cursor:
            cursor.execute("DELETE FROM task_audit_snapshots WHERE task_id=?", (task_id,))
    with cache._get_cursor() as cursor:
        cursor.execute('''
            CREATE TRIGGER fail_after_task_delete BEFORE DELETE ON task_terminal_notifications
            BEGIN
                SELECT CASE WHEN EXISTS (SELECT 1 FROM task_status WHERE task_id=OLD.task_id)
                    THEN RAISE(ABORT, 'task not retired yet') END;
                SELECT CASE WHEN NOT EXISTS (
                    SELECT 1 FROM task_audit_snapshots WHERE task_id=OLD.task_id
                    AND content_expired=1 AND view_token IS NULL AND title='Updated'
                ) THEN RAISE(ABORT, 'expired snapshot missing') END;
                SELECT RAISE(ABORT, 'notification delete failed');
            END
        ''')

    queries = [f"SELECT * FROM {table} WHERE task_id=?" for table in (
        "task_status", "task_audit_snapshots", "task_terminal_notifications",
    )]
    with closing(sqlite3.connect(cache.db_path)) as reader:
        before = [reader.execute(query, (task_id,)).fetchall() for query in queries]
        assert len(before[0]) == len(before[2]) == 1
        assert len(before[1]) == (snapshot_state != "absent")
        with pytest.raises(sqlite3.IntegrityError, match="notification delete failed"):
            cache.cleanup_task_status(30)
        assert [reader.execute(query, (task_id,)).fetchall() for query in queries] == before

    with cache._get_cursor() as cursor:
        cursor.execute("DROP TRIGGER fail_after_task_delete")
    assert cache.cleanup_task_status(30) == 1
    assert cache.get_task_by_id(task_id) is None
    snapshot = audit.get_task_snapshot(task_id)
    assert snapshot["title"] == "Updated"
    assert snapshot["content_expired"] is True
    assert snapshot["view_token"] is None


def test_cleanup_does_not_revive_old_expiry_when_snapshot_update_fails(cache, audit):
    task_id = _old_task(cache)["task_id"]
    assert audit.expire_task_snapshot(task_id)
    before = audit.get_task_snapshot(task_id)
    with cache._get_cursor() as cursor:
        cursor.execute('''CREATE TRIGGER deny_expiry BEFORE UPDATE ON task_audit_snapshots
                          BEGIN SELECT RAISE(ABORT, 'expire unavailable'); END''')

    with pytest.raises(sqlite3.IntegrityError, match="expire unavailable"):
        cache.cleanup_task_status(30)
    assert audit.get_task_snapshot(task_id) == before
    assert cache.get_task_by_id(task_id) is not None


def test_archive_failure_prevents_task_deletion(cache, audit):
    task_id = _old_task(cache)["task_id"]
    with cache._get_cursor() as cursor:
        cursor.execute("DELETE FROM task_audit_snapshots WHERE task_id=?", (task_id,))
        cursor.execute('''CREATE TRIGGER deny_snapshot BEFORE INSERT ON task_audit_snapshots
                          BEGIN SELECT RAISE(ABORT, 'archive unavailable'); END''')
    with pytest.raises(sqlite3.IntegrityError, match="archive unavailable"):
        cache.cleanup_task_status(30)
    assert cache.get_task_by_id(task_id) is not None
    assert audit.get_task_snapshot(task_id) is None


def test_cleanup_without_separate_logger_still_archives_legacy_task(cache):
    task_id = _old_task(cache)["task_id"]
    with cache._get_cursor() as cursor:
        cursor.execute("DELETE FROM task_audit_snapshots WHERE task_id=?", (task_id,))
    assert cache.cleanup_task_status(30) == 1
    assert cache.get_task_by_id(task_id) is None
    with cache._get_cursor() as cursor:
        row = cursor.execute(
            "SELECT content_expired, view_token FROM task_audit_snapshots WHERE task_id=?", (task_id,),
        ).fetchone()
        assert tuple(row) == (1, None)


def test_cleanup_write_lock_serializes_cutoff_refresh(cache, audit, monkeypatch):
    task_id = _old_task(cache)["task_id"]
    write_snapshot = AuditLogger.write_task_snapshot
    calls = []

    with closing(sqlite3.connect(cache.db_path, timeout=0)) as competing_writer:
        def refresh_during_archive(cursor, task, **kwargs):
            assert task["task_id"] == task_id
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                competing_writer.execute(
                    "UPDATE task_status SET completed_at=CURRENT_TIMESTAMP WHERE task_id=?", (task_id,),
                )
            assert competing_writer.execute(
                "SELECT content_expired FROM task_audit_snapshots WHERE task_id=?", (task_id,),
            ).fetchone() == (0,)
            competing_writer.rollback()
            write_snapshot(cursor, task, **kwargs)
            calls.append(task_id)

        monkeypatch.setattr(AuditLogger, "write_task_snapshot", staticmethod(refresh_during_archive))
        assert cache.cleanup_task_status(30) == 1
        assert calls == [task_id]
        assert competing_writer.execute(
            "SELECT content_expired, view_token FROM task_audit_snapshots WHERE task_id=?", (task_id,),
        ).fetchone() == (1, None)
    assert cache.get_task_by_id(task_id) is None
    assert audit.get_task_snapshot(task_id)["content_expired"] is True


def test_expired_snapshot_revokes_view_even_if_legacy_task_delete_was_interrupted(cache, audit):
    created = cache.create_task("https://example.com/interrupted-delete")
    task = cache.get_task_by_id(created["task_id"])
    audit.archive_task_snapshot(task)
    audit.expire_task_snapshot(created["task_id"])

    assert cache.get_task_by_view_token(created["view_token"]) is None


def test_terminal_update_archives_snapshot(cache, audit):
    task_id = cache.create_task(
        "https://example.com/live", processing_options={"summarize": False}, submitted_by="user-1",
    )["task_id"]

    assert cache.update_task_status(task_id, "success", title="Live", platform="youtube")
    snapshot = audit.get_task_snapshot(task_id)
    assert snapshot["title"] == "Live"
    assert snapshot["submitted_by"] == "user-1"
    assert snapshot["processing_options"] == {
        "calibrate": True,
        "infer_speaker_names": True,
        "summarize": False,
        "chapters": False,
    }


def test_terminal_update_rolls_back_when_snapshot_write_fails(cache, audit):
    task_id = cache.create_task("https://example.com/terminal-without-archive")["task_id"]
    before = cache.get_task_by_id(task_id)
    with cache._get_cursor() as cursor:
        cursor.execute('''CREATE TRIGGER deny_terminal_snapshot BEFORE INSERT ON task_audit_snapshots
                          BEGIN SELECT RAISE(ABORT, 'snapshot write failed'); END''')
    with pytest.raises(sqlite3.IntegrityError, match="snapshot write failed"):
        cache.update_task_status(task_id, "success", title="Must not commit")
    assert cache.get_task_by_id(task_id) == before
    assert audit.get_task_snapshot(task_id) is None
    with cache._get_cursor() as cursor:
        assert cursor.execute("SELECT 1 FROM task_terminal_notifications").fetchone() is None


def test_shutdown_drain_archives_its_terminal_writes(cache, audit):
    task_id = cache.create_task("https://example.com/stuck-at-shutdown", submitted_by="user-1")["task_id"]

    assert cache.drain_non_terminal_tasks_on_shutdown() == 1
    assert cache.get_task_by_id(task_id)["status"] == "failed"
    snapshot = audit.get_task_snapshot(task_id)
    assert snapshot["status"] == "failed"
    assert snapshot["submitted_by"] == "user-1"


def _backdate_snapshot_archived_at(audit, task_id):
    with audit._get_cursor() as cursor:
        cursor.execute("UPDATE task_audit_snapshots SET archived_at='2020-01-01 00:00:00' WHERE task_id=?", (task_id,))


def test_cleanup_removes_aged_snapshot_with_aged_audit_reference(audit):
    audit.archive_task_snapshot(_task())
    audit.log_api_call(api_key="secret-key", user_id="user-1", endpoint="/api/transcribe",
                       status_code=202, task_id="task-1")
    with audit._get_cursor() as cursor:
        cursor.execute("UPDATE api_audit_logs SET request_time='2020-01-01 00:00:00'")
    audit.expire_task_snapshot("task-1")
    _backdate_snapshot_archived_at(audit, "task-1")

    assert audit.cleanup_old_logs(days=1) == 2
    assert audit.get_task_snapshot("task-1") is None


def test_cleanup_keeps_unexpired_snapshot_without_current_audit_reference(tmp_path):
    logger = AuditLogger(tmp_path / "standalone-audit.db")
    logger.archive_task_snapshot(_task())
    assert logger.cleanup_old_logs(days=1) == 0
    assert logger.get_task_snapshot("task-1") is not None
    logger.close()


def test_cleanup_keeps_expired_tombstone_while_task_row_exists(cache, audit):
    task_id = _old_task(cache)["task_id"]
    audit.expire_task_snapshot(task_id)
    _backdate_snapshot_archived_at(audit, task_id)

    assert audit.cleanup_old_logs(days=1) == 0
    assert audit.get_task_snapshot(task_id)["content_expired"] is True


def test_cleanup_removes_aged_out_snapshot_even_when_content_not_expired(audit):
    audit.archive_task_snapshot(_task())
    _backdate_snapshot_archived_at(audit, "task-1")
    assert audit.cleanup_old_logs(days=1) == 1
    assert audit.get_task_snapshot("task-1") is None


def test_cleanup_keeps_aged_out_snapshot_when_task_still_exists(cache, audit):
    task_id = _old_task(cache)["task_id"]
    _backdate_snapshot_archived_at(audit, task_id)
    assert audit.cleanup_old_logs(days=1) == 0
    snapshot = audit.get_task_snapshot(task_id)
    assert snapshot is not None
    assert snapshot["content_expired"] is False


def test_cleanup_keeps_snapshot_within_retention_even_when_task_deleted(audit):
    audit.archive_task_snapshot(_task())
    assert audit.cleanup_old_logs(days=1) == 0
    assert audit.get_task_snapshot("task-1") is not None


def test_cleanup_keeps_tombstone_within_retention_even_without_audit_reference(audit):
    audit.archive_task_snapshot(_task())
    audit.expire_task_snapshot("task-1")
    assert audit.cleanup_old_logs(days=1) == 0
    assert audit.get_task_snapshot("task-1") is not None


def test_cleanup_removes_tombstone_past_retention_without_audit_reference(audit):
    audit.archive_task_snapshot(_task())
    audit.expire_task_snapshot("task-1")
    _backdate_snapshot_archived_at(audit, "task-1")
    assert audit.cleanup_old_logs(days=1) == 1
    assert audit.get_task_snapshot("task-1") is None
