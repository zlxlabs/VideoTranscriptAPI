"""Integration tests for the on-demand detailed-notes route.

All console output must stay ASCII-only.
"""

import asyncio
import queue
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from video_transcript_api.api.context import _InflightTaskRegistry
from video_transcript_api.api.routes import task_convergence
from video_transcript_api.api.services.transcription import GenerateNotesRequest
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.llm_status import ChaptersStatus, NotesStatus
from video_transcript_api.utils.task_status import TaskStatus


@pytest.fixture
def notes_cache(tmp_path):
    manager = CacheManager(str(tmp_path / "cache"))
    yield manager
    manager.close()


def _deploy_lock_blocked(path) -> bool:
    """Cross-process probe: True when a shared holder exists on ``path``."""
    import fcntl
    import os

    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _seed_notes_source(
    cache_manager,
    *,
    chapters_status=ChaptersStatus.GENERATED,
    notes_status=None,
):
    task = cache_manager.create_task(
        url="https://example.com/notes",
        platform="youtube",
        media_id="notes-media",
        submitted_by="notes-owner",
        notify_targets={"wechat": "parent-notes-target"},
    )
    generation = cache_manager.save_cache(
        platform="youtube",
        url="https://example.com/notes",
        media_id="notes-media",
        use_speaker_recognition=False,
        transcript_data="source transcript",
        transcript_type="capswriter",
        title="Notes demo",
        author="Owner",
        description="Demo description",
    )["files_loc"]
    cache_manager.save_llm_result(
        platform="youtube",
        media_id="notes-media",
        use_speaker_recognition=False,
        expected_files_loc=generation,
        llm_type="chapters",
        content={
            "format_version": "v1",
            "source": {
                "kind": "segments",
                "segment_count": 1,
                "fingerprint": "fingerprint",
            },
            "chapters": [
                {
                    "title": "Chapter",
                    "gist": "Gist",
                    "start_seg": 0,
                    "end_seg": 0,
                }
            ],
        },
    )
    cache_manager.save_llm_status(
        platform="youtube",
        media_id="notes-media",
        use_speaker_recognition=False,
        expected_files_loc=generation,
        chapters_status=chapters_status,
        notes_status=notes_status,
    )
    if notes_status == NotesStatus.GENERATED:
        cache_manager.save_llm_result(
            platform="youtube",
            media_id="notes-media",
            use_speaker_recognition=False,
            expected_files_loc=generation,
            llm_type="notes",
            content="existing notes",
        )
    return task


def _configure_notes_route(
    cache_manager,
    monkeypatch,
    *,
    owned=True,
    permission=True,
    inflight_registry=None,
):
    from video_transcript_api.api.routes import tasks as tasks_route
    import video_transcript_api.api.context as context_module

    llm_queue = queue.Queue(maxsize=10)
    monkeypatch.setattr(context_module, "get_llm_queue", lambda: llm_queue)
    if inflight_registry is not None:
        monkeypatch.setattr(
            context_module, "get_inflight_registry", lambda: inflight_registry
        )
    monkeypatch.setattr(
        tasks_route,
        "check_view_token_ownership",
        MagicMock(return_value=owned),
    )

    async def _inline_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(tasks_route.asyncio, "to_thread", _inline_to_thread)
    user_manager = MagicMock()
    user_manager.check_permission.return_value = permission
    monkeypatch.setattr(tasks_route, "user_manager", user_manager)
    monkeypatch.setattr(tasks_route, "cache_manager", cache_manager)
    monkeypatch.setattr(tasks_route, "audit_logger", MagicMock())
    return tasks_route, llm_queue


def _call_generate_notes(tasks_route, view_token, **request_fields):
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/generate_notes",
            "headers": [],
            "client": ("127.0.0.1", 12345),
        }
    )
    return asyncio.run(
        tasks_route.generate_notes(
            request_body=GenerateNotesRequest(view_token=view_token, **request_fields),
            request=request,
            user_info={
                "user_id": "notes-owner",
                "api_key": "sk-notes",
                "wechat_webhook": None,
            },
        )
    )


def test_generate_notes_entry_holds_and_releases_the_deploy_busy_lock(
    notes_cache, monkeypatch, tmp_path,
):
    """#428: the notes entry shares the transcription flock contract: a deploy
    window denies admission without enqueuing, an accepted task blocks the
    deploy exclusive lock, and the terminal write releases it."""
    import fcntl
    import os

    from video_transcript_api.api.services.terminal_status import (
        finalize_terminal_status_and_notify,
    )
    from video_transcript_api.utils.busy_lock import (
        configure_busy_lock,
        reset_busy_lock_for_testing,
    )
    from video_transcript_api.utils.task_status import TaskStatus

    lock_path = tmp_path / "busy.lock"
    lock_path.touch()
    reset_busy_lock_for_testing()
    configure_busy_lock(str(lock_path))
    task = _seed_notes_source(notes_cache)
    tasks_route, llm_queue = _configure_notes_route(notes_cache, monkeypatch)

    holder = os.open(lock_path, os.O_RDONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(HTTPException) as exc_info:
            _call_generate_notes(tasks_route, task["view_token"])
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)
    assert exc_info.value.status_code == 503
    assert exc_info.value.error_code == "service_busy"
    assert llm_queue.empty()

    response = _call_generate_notes(tasks_route, task["view_token"])
    assert response.code == 202
    assert _deploy_lock_blocked(lock_path)

    finalize_terminal_status_and_notify(
        response.data["task_id"],
        TaskStatus.SUCCESS,
        cache_manager=notes_cache,
        suppress_terminal_notification=True,
    )
    assert not _deploy_lock_blocked(lock_path)


def test_generate_notes_enqueues_notes_only_task(notes_cache, monkeypatch):
    task = _seed_notes_source(notes_cache)
    tasks_route, llm_queue = _configure_notes_route(notes_cache, monkeypatch)
    child_feishu = "https://open.feishu.cn/open-apis/bot/v2/hook/notes-fixture"

    response = _call_generate_notes(
        tasks_route, task["view_token"], feishu_webhook=child_feishu,
    )

    assert response.code == 202
    queued = llm_queue.get_nowait()
    assert queued["processing_options"] == {
        "calibrate": False,
        "summarize": False,
        "infer_speaker_names": False,
        "chapters": False,
        "notes": True,
    }
    assert queued["platform"] == "youtube"
    assert queued["media_id"] == "notes-media"
    assert queued["cache_dir"]

    created = notes_cache.get_task_by_id(response.data["task_id"])
    assert created["submitted_by"] == "notes-owner"
    assert created["processing_options"] == queued["processing_options"]
    assert created["notify_targets"] == {"feishu": child_feishu}


def test_generate_notes_requires_generated_chapters(notes_cache, monkeypatch):
    task = _seed_notes_source(
        notes_cache,
        chapters_status=ChaptersStatus.FAILED,
    )
    tasks_route, llm_queue = _configure_notes_route(notes_cache, monkeypatch)

    with pytest.raises(HTTPException) as exc_info:
        _call_generate_notes(tasks_route, task["view_token"])

    assert exc_info.value.status_code == 409
    assert "详细笔记依赖已生成的章节层" in exc_info.value.detail
    assert llm_queue.empty()


def test_generate_notes_converges_when_notes_already_generated(notes_cache, monkeypatch):
    task = _seed_notes_source(
        notes_cache,
        notes_status=NotesStatus.GENERATED,
    )
    full_registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
    assert full_registry.try_register("llm", "occupied-slot") is True
    tasks_route, llm_queue = _configure_notes_route(
        notes_cache, monkeypatch, inflight_registry=full_registry
    )

    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
            (task["view_token"],),
        )
        task_count_before = cursor.fetchone()[0]

    response = _call_generate_notes(tasks_route, task["view_token"])

    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
            (task["view_token"],),
        )
        task_count_after = cursor.fetchone()[0]

    assert response.code == 200
    assert response.data == {
        "view_token": task["view_token"],
        "status": "already_exists",
    }
    assert task_count_after == task_count_before
    assert llm_queue.empty()
    audit_calls = tasks_route.audit_logger.log_api_call.call_args_list
    assert audit_calls[-1].kwargs["status_code"] == 200
    assert audit_calls[-1].kwargs["endpoint"] == "/api/generate_notes"


def test_generate_notes_rejects_cross_user(notes_cache, monkeypatch):
    task = _seed_notes_source(notes_cache)
    tasks_route, llm_queue = _configure_notes_route(
        notes_cache,
        monkeypatch,
        owned=False,
    )

    with pytest.raises(HTTPException) as exc_info:
        _call_generate_notes(tasks_route, task["view_token"])

    assert exc_info.value.status_code == 403
    assert llm_queue.empty()


def test_generate_notes_allows_failed_retry(notes_cache, monkeypatch):
    task = _seed_notes_source(
        notes_cache,
        notes_status=NotesStatus.FAILED,
    )
    tasks_route, llm_queue = _configure_notes_route(notes_cache, monkeypatch)

    response = _call_generate_notes(tasks_route, task["view_token"])

    assert response.code == 202
    assert llm_queue.qsize() == 1


def test_generate_notes_coalesces_inflight_notes_task(notes_cache, monkeypatch):
    task = _seed_notes_source(notes_cache)
    registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
    tasks_route, llm_queue = _configure_notes_route(
        notes_cache, monkeypatch, inflight_registry=registry
    )

    first_response = _call_generate_notes(tasks_route, task["view_token"])
    # Registry is now at capacity (1/1); coalescing must succeed without needing a new slot.
    second_response = _call_generate_notes(tasks_route, task["view_token"])

    assert first_response.code == 202
    assert second_response.code == 202
    assert second_response.data == {
        "task_id": first_response.data["task_id"],
        "view_token": task["view_token"],
        "coalesced": True,
    }
    assert llm_queue.qsize() == 1
    audit_calls = tasks_route.audit_logger.log_api_call.call_args_list
    assert audit_calls[-1].kwargs["status_code"] == 202
    assert audit_calls[-1].kwargs["task_id"] == first_response.data["task_id"]


def test_generate_notes_rechecks_status_after_inflight_task_completes(
    notes_cache,
    monkeypatch,
):
    task = _seed_notes_source(notes_cache)
    registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
    tasks_route, llm_queue = _configure_notes_route(
        notes_cache, monkeypatch, inflight_registry=registry
    )
    first_response = _call_generate_notes(tasks_route, task["view_token"])
    llm_queue.get_nowait()
    registry.release("llm", first_response.data["task_id"])

    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
            (task["view_token"],),
        )
        task_count_before = cursor.fetchone()[0]

    original_find = task_convergence.find_inflight_notes_task
    completion_injected = False

    def _complete_during_admission(cursor, view_token):
        nonlocal completion_injected
        inflight_task_id = original_find(cursor, view_token)
        if not completion_injected:
            assert inflight_task_id == first_response.data["task_id"]
            files_loc = notes_cache.get_cache(
                "youtube", "notes-media", exact_variant=True
            )["files_loc"]
            notes_cache.save_llm_result(
                platform="youtube",
                media_id="notes-media",
                use_speaker_recognition=False,
                expected_files_loc=files_loc,
                llm_type="notes",
                content="notes completed during admission",
            )
            notes_cache.save_llm_status(
                platform="youtube",
                media_id="notes-media",
                use_speaker_recognition=False,
                expected_files_loc=files_loc,
                notes_status=NotesStatus.GENERATED,
            )
            notes_cache.update_task_status(
                inflight_task_id,
                TaskStatus.SUCCESS,
                platform="youtube",
                media_id="notes-media",
            )
            completion_injected = True
            return None
        return inflight_task_id

    monkeypatch.setattr(
        task_convergence,
        "find_inflight_notes_task",
        _complete_during_admission,
    )

    response = _call_generate_notes(tasks_route, task["view_token"])

    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
            (task["view_token"],),
        )
        task_count_after = cursor.fetchone()[0]

    assert completion_injected is True
    assert response.code == 200
    assert response.data == {
        "view_token": task["view_token"],
        "status": "already_exists",
    }
    assert task_count_after == task_count_before
    assert llm_queue.empty()
    # Pre-registered slot must have been released after admission convergence.
    assert registry.try_register("llm", "probe-after-already-exists") is True
    audit_calls = tasks_route.audit_logger.log_api_call.call_args_list
    assert audit_calls[-1].kwargs["status_code"] == 200


def test_generate_notes_coalesces_inflight_task_created_during_admission(
    notes_cache,
    monkeypatch,
):
    task = _seed_notes_source(notes_cache)
    registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
    tasks_route, llm_queue = _configure_notes_route(
        notes_cache, monkeypatch, inflight_registry=registry
    )
    racing_task_id = "task-notes-racing-winner"

    def _simulate_concurrent_enqueue(cursor, view_token):
        return racing_task_id

    monkeypatch.setattr(
        task_convergence,
        "find_inflight_notes_task",
        _simulate_concurrent_enqueue,
    )

    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
            (task["view_token"],),
        )
        task_count_before = cursor.fetchone()[0]

    response = _call_generate_notes(tasks_route, task["view_token"])

    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
            (task["view_token"],),
        )
        task_count_after = cursor.fetchone()[0]

    assert response.code == 202
    assert response.data == {
        "task_id": racing_task_id,
        "view_token": task["view_token"],
        "coalesced": True,
    }
    assert task_count_after == task_count_before
    assert llm_queue.empty()
    assert registry.try_register("llm", "probe-after-coalesce") is True
    audit_calls = tasks_route.audit_logger.log_api_call.call_args_list
    assert audit_calls[-1].kwargs["status_code"] == 202
    assert audit_calls[-1].kwargs["task_id"] == racing_task_id


@pytest.mark.parametrize("artifact_text", [None, "", "   \n\t"])
def test_generate_notes_regenerates_when_notes_artifact_missing_or_blank(
    notes_cache, monkeypatch, artifact_text,
):
    """generated status without a non-empty llm_notes.txt must enqueue a retry."""
    task = _seed_notes_source(notes_cache, notes_status=NotesStatus.GENERATED)
    generation = notes_cache.get_cache(
        "youtube", "notes-media", exact_variant=True
    )["files_loc"]
    notes_path = Path(notes_cache.cache_dir) / generation / "llm_notes.txt"
    assert notes_path.is_file()
    if artifact_text is None:
        notes_path.unlink()
    else:
        notes_path.write_text(artifact_text, encoding="utf-8")

    tasks_route, llm_queue = _configure_notes_route(notes_cache, monkeypatch)
    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
            (task["view_token"],),
        )
        task_count_before = cursor.fetchone()[0]

    response = _call_generate_notes(tasks_route, task["view_token"])

    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
            (task["view_token"],),
        )
        task_count_after = cursor.fetchone()[0]

    assert response.code == 202
    assert response.data.get("status") != "already_exists"
    assert response.data.get("coalesced") is not True
    assert response.data["task_id"]
    assert task_count_after == task_count_before + 1
    assert llm_queue.qsize() == 1


def test_generate_notes_attaches_inflight_task_ahead_of_existing_notes(
    notes_cache, monkeypatch,
):
    """A live notes task wins over an already-written llm_notes.txt."""
    task = _seed_notes_source(notes_cache)
    tasks_route, llm_queue = _configure_notes_route(notes_cache, monkeypatch)
    first_response = _call_generate_notes(tasks_route, task["view_token"])
    assert first_response.code == 202

    generation = notes_cache.get_cache(
        "youtube", "notes-media", exact_variant=True
    )["files_loc"]
    notes_cache.save_llm_result(
        platform="youtube",
        media_id="notes-media",
        use_speaker_recognition=False,
        expected_files_loc=generation,
        llm_type="notes",
        content="stale notes still on disk",
    )
    notes_cache.save_llm_status(
        platform="youtube",
        media_id="notes-media",
        use_speaker_recognition=False,
        expected_files_loc=generation,
        notes_status=NotesStatus.GENERATED,
    )

    second_response = _call_generate_notes(tasks_route, task["view_token"])

    assert second_response.code == 202
    assert second_response.data == {
        "task_id": first_response.data["task_id"],
        "view_token": task["view_token"],
        "coalesced": True,
    }
    assert llm_queue.qsize() == 1


def test_generate_notes_full_registry_still_converges_without_503(
    notes_cache, monkeypatch,
):
    """A full LLM bucket must not hide already_exists or an in-flight attach."""
    ready = _seed_notes_source(notes_cache, notes_status=NotesStatus.GENERATED)
    full_registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
    assert full_registry.try_register("llm", "occupied-slot") is True
    tasks_route, llm_queue = _configure_notes_route(
        notes_cache, monkeypatch, inflight_registry=full_registry
    )

    ready_response = _call_generate_notes(tasks_route, ready["view_token"])

    assert ready_response.code == 200
    assert ready_response.data["status"] == "already_exists"
    assert llm_queue.empty()
    assert full_registry.try_register("llm", "still-full-after-ready") is False

    pending = notes_cache.create_task(
        url="https://example.com/notes-inflight-capacity",
        platform="youtube",
        media_id="notes-inflight-capacity",
        submitted_by="notes-owner",
    )
    generation = notes_cache.save_cache(
        platform="youtube",
        url="https://example.com/notes-inflight-capacity",
        media_id="notes-inflight-capacity",
        use_speaker_recognition=False,
        transcript_data="source transcript",
        transcript_type="capswriter",
        title="Notes inflight",
        author="Owner",
        description="Demo description",
    )["files_loc"]
    notes_cache.save_llm_result(
        platform="youtube",
        media_id="notes-inflight-capacity",
        use_speaker_recognition=False,
        expected_files_loc=generation,
        llm_type="chapters",
        content={
            "format_version": "v1",
            "source": {"kind": "segments", "segment_count": 1, "fingerprint": "fp"},
            "chapters": [{"title": "Chapter", "gist": "Gist", "start_seg": 0, "end_seg": 0}],
        },
    )
    notes_cache.save_llm_status(
        platform="youtube",
        media_id="notes-inflight-capacity",
        use_speaker_recognition=False,
        expected_files_loc=generation,
        chapters_status=ChaptersStatus.GENERATED,
    )
    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            """INSERT INTO task_status
               (task_id, view_token, url, platform, media_id, status, processing_options)
               VALUES (?, ?, ?, 'youtube', ?, 'processing', ?)""",
            (
                "task-notes-already-running",
                pending["view_token"],
                "https://example.com/notes-inflight-capacity",
                "notes-inflight-capacity",
                '{"notes": true}',
            ),
        )

    attached = _call_generate_notes(tasks_route, pending["view_token"])

    assert attached.code == 202
    assert attached.data == {
        "task_id": "task-notes-already-running",
        "view_token": pending["view_token"],
        "coalesced": True,
    }
    assert llm_queue.empty()
    assert full_registry.try_register("llm", "still-full-after-attach") is False


def test_generate_notes_releases_slot_when_insert_fails(notes_cache, monkeypatch):
    """A slot taken inside the transaction is released if INSERT then fails."""
    task = _seed_notes_source(notes_cache)
    registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
    tasks_route, llm_queue = _configure_notes_route(
        notes_cache, monkeypatch, inflight_registry=registry
    )

    class _FailingCursor(sqlite3.Cursor):
        def execute(self, sql, *args):
            statement = sql if isinstance(sql, str) else ""
            if statement.lstrip().upper().startswith("INSERT INTO TASK_STATUS"):
                raise RuntimeError("injected notes insert failure")
            return sqlite3.Cursor.execute(self, sql, *args)

    class _FailingConnection(sqlite3.Connection):
        def cursor(self, *args, **kwargs):
            return sqlite3.Connection.cursor(self, factory=_FailingCursor)

    def _failing_connection():
        connection = sqlite3.connect(
            str(notes_cache.db_path), factory=_FailingConnection
        )
        connection.row_factory = sqlite3.Row
        return connection

    monkeypatch.setattr(notes_cache, "_get_connection", _failing_connection)

    with pytest.raises(HTTPException) as exc_info:
        _call_generate_notes(tasks_route, task["view_token"])

    assert exc_info.value.status_code == 500
    assert llm_queue.empty()
    assert registry.try_register("llm", "probe-after-insert-failure") is True


def test_generate_notes_rejects_with_409_when_calibration_backfill_is_inflight(
    notes_cache, monkeypatch,
):
    """#424: an active inflight calibration backfill blocks /api/generate_notes with
    409 + notes-blocked-by-pending-backfill warning; once backfill finishes,
    notes generation succeeds."""
    from loguru import logger as loguru_logger

    from video_transcript_api.utils.llm_status import (
        CALIBRATION_PENDING_TASK_ID_KEY,
        CalibrationStatus,
        calibration_backfill_inflight_id,
    )

    task = _seed_notes_source(notes_cache)
    generation = notes_cache.get_cache(
        "youtube", "notes-media", exact_variant=True
    )["files_loc"]
    backfill_task_id = "task-backfill-inflight-424"
    notes_cache.invalidate_llm_status(
        platform="youtube",
        media_id="notes-media",
        use_speaker_recognition=False,
        expected_files_loc=generation,
    )
    notes_cache.save_llm_status(
        platform="youtube",
        media_id="notes-media",
        use_speaker_recognition=False,
        expected_files_loc=generation,
        chapters_status=ChaptersStatus.GENERATED,
        calibration_status=CalibrationStatus.PENDING,
        base_status={CALIBRATION_PENDING_TASK_ID_KEY: backfill_task_id},
    )
    registry = _InflightTaskRegistry({"transcription": 4, "llm": 4})
    inflight_id = calibration_backfill_inflight_id(backfill_task_id, generation)
    assert inflight_id is not None
    registry.register_internal("llm", inflight_id)
    tasks_route, llm_queue = _configure_notes_route(
        notes_cache, monkeypatch, inflight_registry=registry
    )

    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
            (task["view_token"],),
        )
        task_count_before = cursor.fetchone()[0]

    warnings = []
    sink_id = loguru_logger.add(lambda msg: warnings.append(str(msg)), level="WARNING")
    try:
        with pytest.raises(HTTPException) as exc_info:
            _call_generate_notes(tasks_route, task["view_token"])
    finally:
        loguru_logger.remove(sink_id)

    assert exc_info.value.status_code == 409
    assert exc_info.value.error_code == "notes_pending_backfill"
    assert "notes-blocked-by-pending-backfill" in exc_info.value.detail
    assert any("notes-blocked-by-pending-backfill" in line for line in warnings)
    assert llm_queue.empty()

    with notes_cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
            (task["view_token"],),
        )
        task_count_after = cursor.fetchone()[0]
    assert task_count_after == task_count_before

    # Simulate stale PENDING without an active inflight slot (REDO, not INFLIGHT):
    # must NOT deadlock /api/generate_notes.
    registry.release("llm", inflight_id)
    stale_response = _call_generate_notes(tasks_route, task["view_token"])
    assert stale_response.code == 202
    assert llm_queue.qsize() == 1
    llm_queue.get_nowait()
    registry.release("llm", stale_response.data["task_id"])
    notes_cache.update_task_status(
        stale_response.data["task_id"],
        TaskStatus.FAILED,
        platform="youtube",
        media_id="notes-media",
    )

    # Simulate backfill completion and verify notes generation proceeds cleanly.
    notes_cache.save_llm_status(
        platform="youtube",
        media_id="notes-media",
        use_speaker_recognition=False,
        expected_files_loc=generation,
        calibration_status=CalibrationStatus.FULL,
        clear_fields=(CALIBRATION_PENDING_TASK_ID_KEY,),
    )

    response = _call_generate_notes(tasks_route, task["view_token"])
    assert response.code == 202
    assert llm_queue.qsize() == 1
    llm_queue.get_nowait()
    registry.release("llm", response.data["task_id"])
    notes_cache.update_task_status(
        response.data["task_id"],
        TaskStatus.FAILED,
        platform="youtube",
        media_id="notes-media",
    )

    # Minimal stub without all_task_ids must work cleanly in both PENDING and FULL states.
    minimal_registry = SimpleNamespace(try_register=lambda *_args, **_kwargs: True)
    stub_route, stub_queue = _configure_notes_route(
        notes_cache, monkeypatch, inflight_registry=minimal_registry
    )
    stub_resp = _call_generate_notes(stub_route, task["view_token"])
    assert stub_resp.code == 202
    assert stub_queue.qsize() == 1
    stub_queue.get_nowait()
    notes_cache.update_task_status(
        stub_resp.data["task_id"],
        TaskStatus.FAILED,
        platform="youtube",
        media_id="notes-media",
    )

    notes_cache.invalidate_llm_status(
        platform="youtube",
        media_id="notes-media",
        use_speaker_recognition=False,
        expected_files_loc=generation,
    )
    notes_cache.save_llm_status(
        platform="youtube",
        media_id="notes-media",
        use_speaker_recognition=False,
        expected_files_loc=generation,
        chapters_status=ChaptersStatus.GENERATED,
        calibration_status=CalibrationStatus.PENDING,
        base_status={CALIBRATION_PENDING_TASK_ID_KEY: backfill_task_id},
    )
    stub_pending_resp = _call_generate_notes(stub_route, task["view_token"])
    assert stub_pending_resp.code == 202
    assert stub_queue.qsize() == 1
