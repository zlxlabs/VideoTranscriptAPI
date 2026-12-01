import fcntl
import sqlite3
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from loguru import logger

from video_transcript_api.api.context import install_api_error_handlers
from video_transcript_api.api.routes import task_status_view, tasks
from video_transcript_api.api.services import llm_ops, transcription
from video_transcript_api.api.services.terminal_status import finalize_terminal_status_and_notify
from video_transcript_api.cache import CacheManager
from video_transcript_api.utils.busy_lock import acquire_for_task, release_for_task

URL = "https://example.test/video"


@pytest.fixture
def task(tmp_path):
    cm = CacheManager(tmp_path / "cache")
    yield cm, cm.create_task(URL, notify_targets={})["task_id"]
    cm.close()


def deny_task_read(conn, *, after_commit=False, on_deny=lambda: None):
    armed = not after_commit

    def authorize(action, name, *_):
        nonlocal armed
        if after_commit and action == sqlite3.SQLITE_TRANSACTION and name == "COMMIT":
            armed = True
        if armed and action == sqlite3.SQLITE_READ and name == "task_status":
            armed = False
            on_deny()
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorize)


@pytest.mark.parametrize("closed", [False, True], ids=["select", "connection"])
def test_get_task_by_id_raises_with_task_id(task, closed):
    cm, task_id = task
    assert cm.get_task_by_id(task_id)["task_id"] == task_id
    assert cm.get_task_by_id("absent") is None
    conn = cm._get_connection()
    if closed:
        conn.close()
    else:
        deny_task_read(conn)
    messages = []
    sink = logger.add(messages.append, level="ERROR")
    try:
        with pytest.raises(sqlite3.DatabaseError):
            cm.get_task_by_id(task_id)
    finally:
        logger.remove(sink)
    assert any(f"TASK-READ-FAILED task_id={task_id}" in msg for msg in messages)


@pytest.mark.asyncio
async def test_task_status_read_error_and_missing_row(task, monkeypatch):
    cm, task_id = task
    conn = cm._get_connection()
    app = FastAPI()
    install_api_error_handlers(app)
    app.include_router(tasks.router)
    app.dependency_overrides[transcription.verify_token] = lambda: {}
    monkeypatch.setattr(task_status_view, "cache_manager", cm)
    audit = Mock()
    monkeypatch.setattr(task_status_view, "audit_logger", audit)

    async def remove_row(_delay):
        with conn:
            assert conn.execute("DELETE FROM task_status WHERE task_id = ?", (task_id,)).rowcount == 1

    monkeypatch.setattr(task_status_view, "asyncio", SimpleNamespace(sleep=remove_row))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path = f"/api/task/{task_id}"
        deny_task_read(conn)
        assert (await client.get(path)).status_code == 500
        assert (await client.get("/api/task/absent")).status_code == 404
        assert (await client.get(path + "?wait=1")).status_code == 404
    assert [call.kwargs["status_code"] for call in audit.log_api_call.call_args_list] == [500, 404, 404]


def test_terminal_write_survives_post_commit_read_error(task):
    cm, task_id = task
    conn = cm._get_connection()
    denied, messages = [], []
    deny_task_read(conn, after_commit=True, on_deny=lambda: denied.append(conn.in_transaction))
    sink = logger.add(messages.append, level="ERROR")
    try:
        assert cm.update_task_status(task_id, "success") is True
    finally:
        logger.remove(sink)
    assert denied == [False]
    assert any(msg.record["exception"] and task_id in msg.record["message"] for msg in messages)
    conn.set_authorizer(None)
    assert cm.get_task_by_id(task_id)["status"] == "success"
    assert [(row["task_id"], row["status"]) for row in cm.list_unattempted_terminal_notifications()] == [
        (task_id, "success"),
    ]


def test_terminal_cas_loss_unlocks_before_diagnostic_read(task, tmp_path):
    cm, task_id = task
    assert cm.update_task_status(task_id, "success", skip_archive=True)
    lock_path = tmp_path / "busy.lock"
    lock_path.touch()
    assert acquire_for_task(task_id, str(lock_path))
    try:
        with lock_path.open("rb") as lock_file:
            lock_ex = lambda: fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(BlockingIOError):
                lock_ex()
            unlocked = []

            def probe():
                lock_ex()
                unlocked.append(True)

            deny_task_read(cm._get_connection(), after_commit=True, on_deny=probe)
            with pytest.raises(sqlite3.DatabaseError):
                finalize_terminal_status_and_notify(task_id, "failed", cache_manager=cm)
            assert unlocked == [True]
    finally:
        release_for_task(task_id)


@pytest.mark.parametrize("worker", [transcription, llm_ops], ids=["transcription", "llm"])
def test_get_task_error_converges_worker(task, monkeypatch, worker):
    cm, task_id = task
    monkeypatch.setattr(worker, "cache_manager", cm)
    monkeypatch.setattr(worker, "get_notification_router", Mock())
    deny_task_read(cm._get_connection())
    if worker is transcription:
        monkeypatch.setattr(worker, "get_temp_manager", Mock())
        monkeypatch.setattr(worker, "_resolve_view_url", Mock(side_effect=pytest.fail.Exception("Continued after read error")))
        worker.process_transcription(task_id, URL)
    else:
        monkeypatch.setattr(worker, "normalize_processing_options", Mock(side_effect=pytest.fail.Exception("Continued after read error")))
        queue = Queue()
        queue.put(None)
        monkeypatch.setattr(worker, "llm_task_queue", queue)
        worker._handle_llm_task(dict(task_id=task_id, url=URL, video_title="Test", transcript="Text"))
        assert queue.unfinished_tasks == 0
    row = cm.get_task_by_id(task_id)
    assert row["status"] == "failed"
    assert "prohibited" in row["error_message"]
