"""Cross-route local-upload lifecycle contracts backed by real SQLite/cache files."""

import asyncio
import base64
import concurrent.futures
from contextlib import contextmanager, nullcontext
import datetime
import hashlib
import json
import queue
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api.routes import audit as audit_routes
from video_transcript_api.api.routes import tasks as tasks_routes
from video_transcript_api.api.routes import uploads as uploads_routes
from video_transcript_api.api.routes import views as views_routes
from video_transcript_api.api.services import llm_ops, transcription
from video_transcript_api.api.services.transcription import verify_token
from video_transcript_api.api.context import bind_runtime, unbind_runtime
from video_transcript_api.api.services.view_token_resolver import ViewTokenResolver
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.llm.processors.notes_processor import compute_notes_anchor_fingerprint
from video_transcript_api.transcriber.segments import normalize_segments
from video_transcript_api.utils.llm_status import ChaptersStatus, NotesStatus, SummaryStatus
from video_transcript_api.utils.tempfile_manager import TempFileManager


OWNER = {"user_id": "alice", "api_key": "sk-alice", "is_legacy": True}


@pytest.fixture
def lifecycle_client(tmp_path, monkeypatch):
    monkeypatch.setenv("VTA_UPLOADS_ENABLED", "true")
    cache = CacheManager(str(tmp_path / "cache"))
    user = dict(OWNER)
    llm_queue = queue.Queue()
    registry = SimpleNamespace(
        try_register=lambda *_args: True,
        release=lambda *_args: None,
    )
    audit_stub = SimpleNamespace(
        _mask_api_key=lambda _key: "sk-***",
        log_api_call=lambda **_kwargs: True,
    )
    monkeypatch.setattr(tasks_routes, "cache_manager", cache)
    monkeypatch.setattr(tasks_routes, "user_manager", SimpleNamespace(check_permission=lambda *_args: True))
    monkeypatch.setattr(tasks_routes, "audit_logger", audit_stub)
    monkeypatch.setattr(tasks_routes, "config", {})
    monkeypatch.setattr(audit_routes, "get_cache_manager", lambda: cache)
    monkeypatch.setattr(audit_routes, "audit_logger", audit_stub)
    monkeypatch.setattr(views_routes, "cache_manager", cache)
    import video_transcript_api.api.context as context
    monkeypatch.setattr(context, "get_llm_queue", lambda: llm_queue)
    monkeypatch.setattr(context, "get_inflight_registry", lambda: registry)

    async def current_user():
        return dict(user)

    app = FastAPI()
    app.include_router(tasks_routes.router)
    app.include_router(audit_routes.router)
    app.include_router(views_routes.router)
    app.dependency_overrides[verify_token] = current_user
    with TestClient(app) as client:
        yield client, cache, llm_queue, user
    cache.close()


def _make_upload(
    cache, *, owner="alice", media_name=None, title="上传标题",
    include_summary=True, retention="never", complete=True,
):
    now = datetime.datetime.now(datetime.timezone.utc)
    key = f"{int(now.timestamp() * 1000)}-{uuid.uuid4()}"
    intent = cache.register_local_upload(
        owner_user_id=owner,
        idempotency_key=key,
        retention=retention,
        intent_metadata={"filename": "clip.mp4", "title": title},
    )
    media_id = media_name or f"upload_{uuid.uuid4().hex}"
    upload = cache.accept_local_upload(
        intent["upload_id"],
        media_id=media_id,
        task_id=cache.generate_task_id(),
        filename="clip.mp4",
        title=title,
        source_url="https://source.example.test/media?id=7",
        request_metadata={"filename": "clip.mp4", "title": title},
        media_path="/tmp/never-return-this-path/source.mp4",
        byte_size=128,
        sha256="c" * 64,
    )
    transcript = "actual transcript body"
    timeline = {"segments": [{"text": transcript, "start": 0, "end": 1000}]}
    published = cache.save_cache(
        platform="local_upload",
        url="https://source.example.test/media?id=7",
        media_id=media_id,
        use_speaker_recognition=False,
        transcript_data=transcript,
        transcript_type="capswriter",
        extra_json_data=timeline,
        title=title,
        author="",
        description="",
    )
    assert cache.save_llm_result(
        platform="local_upload",
        media_id=media_id,
        use_speaker_recognition=False,
        llm_type="chapters",
        expected_files_loc=published["files_loc"],
        content={
            "source": {
                "kind": "segments",
                "fingerprint": compute_notes_anchor_fingerprint(normalize_segments(timeline)),
            },
            "chapters": [{"index": 0, "title": "Intro", "start_seg": 0, "end_seg": 0}],
        },
    )
    if include_summary:
        cache.save_llm_result(
            platform="local_upload",
            media_id=media_id,
            use_speaker_recognition=False,
            llm_type="summary",
            expected_files_loc=published["files_loc"],
            content="A real public summary.",
        )
    cache.save_llm_status(
        platform="local_upload",
        media_id=media_id,
        use_speaker_recognition=False,
        expected_files_loc=published["files_loc"],
        summary_status=(
            SummaryStatus.GENERATED if include_summary else SummaryStatus.FAILED
        ),
        chapters_status=ChaptersStatus.GENERATED,
        notes_status=NotesStatus.FAILED,
    )
    if complete:
        cache.update_task_status(
            upload["root_task_id"],
            "success",
            platform="local_upload",
            media_id=media_id,
            title=title,
        )
    return {**cache.get_local_upload_by_id(upload["upload_id"]), "files_loc": published["files_loc"]}


def _make_expired_upload(cache, *, title):
    now = datetime.datetime.now(datetime.timezone.utc)
    intent = cache.register_local_upload(
        owner_user_id="alice",
        idempotency_key=f"{int(now.timestamp() * 1000)}-{uuid.uuid4()}",
        retention="30d",
        intent_metadata={"filename": "old.mp4", "title": title},
    )
    upload = cache.accept_local_upload(
        intent["upload_id"],
        media_id=f"upload_{uuid.uuid4().hex}",
        task_id=cache.generate_task_id(),
        filename="old.mp4",
        title=title,
        request_metadata={"filename": "old.mp4", "title": title},
    )
    expired_at = "2000-01-01 00:00:00"
    with cache._get_cursor() as cursor:
        cursor.execute(
            "UPDATE task_status SET status = 'failed', completed_at = ? WHERE task_id = ?",
            (expired_at, upload["root_task_id"]),
        )
        cursor.execute(
            "UPDATE local_uploads SET terminal_at = ?, expires_at = ? WHERE upload_id = ?",
            (expired_at, expired_at, upload["upload_id"]),
        )
    return cache.get_local_upload_by_id(upload["upload_id"])


def test_http_upload_acceptance_notifies_independent_public_capability(lifecycle_client, monkeypatch):
    _client, cache, _llm_queue, _user = lifecycle_client
    """The actual raw-body producer must put only upload identity on accepted notices."""
    temp_manager = TempFileManager(str(cache.cache_dir.parent / "accepted-temp"))
    task_queue = asyncio.Queue(maxsize=2)
    registry = SimpleNamespace(
        try_register=lambda *_args: True,
        release=lambda *_args: None,
    )
    reservations = []
    notifications = []
    notification_errors = []
    monkeypatch.setattr(
        uploads_routes.logger,
        "error",
        lambda *args: notification_errors.append(args),
    )

    class ReadyProcessor:
        done = lambda _self: False
        get_coro = staticmethod(lambda: transcription.process_task_queue)

    runtime = SimpleNamespace(
        started=True,
        upload_receiver_slots=threading.BoundedSemaphore(1),
        reserve_upload_temp=lambda _task, size, budget, _dir: (
            reservations.append(size) or size <= budget
        ),
        release_upload_temp=lambda _task: None,
    )
    config = {
        "storage": {
            "temp_dir": str(temp_manager.base_dir),
            "upload_limits": {
                "max_file_mib": 1,
                "max_media_hours": 1,
                "receive_concurrency": 1,
                "upload_temp_budget_mib": 4,
            },
        }
    }
    monkeypatch.setenv("VTA_UPLOADS_ENABLED", "true")
    monkeypatch.setattr(uploads_routes, "get_cache_manager", lambda: cache)
    monkeypatch.setattr(uploads_routes, "get_config", lambda: config)
    monkeypatch.setattr(uploads_routes, "get_task_queue", lambda: task_queue)
    monkeypatch.setattr(uploads_routes, "get_temp_manager", lambda: temp_manager)
    monkeypatch.setattr(uploads_routes, "get_inflight_registry", lambda: registry)
    monkeypatch.setattr(
        uploads_routes,
        "get_notification_router",
        lambda: SimpleNamespace(
            send_view_link=lambda **kwargs: notifications.append(kwargs) or {"test": False}
        ),
    )
    app = FastAPI()
    app.state.runtime = runtime
    app.state.queue_processor = ReadyProcessor()
    app.include_router(uploads_routes.router)
    app.dependency_overrides[verify_token] = lambda: OWNER
    with TestClient(app) as client:
        raw = b"real accepted producer bytes\x00"
        metadata = {
            "filename": "user-file.mp4",
            "byte_size": len(raw),
            "title": None,
            "source_url": "https://source.example.test/watch?id=9",
            "retention": "30d",
            "processing_options": {"calibrate": False, "summarize": False},
        }
        key = f"{int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)}-{uuid.uuid4()}"
        response = client.post(
            "/api/uploads",
            content=raw,
            headers={
                "Authorization": "Bearer test-owner",
                "Content-Type": "application/octet-stream",
                "Idempotency-Key": key,
                "X-Upload-Metadata": base64.urlsafe_b64encode(
                    json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode()
                ).decode().rstrip("="),
            },
        )
    assert response.status_code == 202, response.text
    receipt = response.json()
    assert reservations == [len(raw), len(raw)]
    assert notification_errors == [
        (
            "UPLOAD_ACCEPTED_NOTIFICATION_FAILED task_id={} result={}",
            receipt["task_id"],
            {"test": False},
        )
    ]
    assert len(notifications) == 1
    assert notifications[0] == {
        "title": "user-file.mp4",
        "view_token": receipt["view_token"],
        "original_url": "https://source.example.test/watch?id=9",
        "source_label": "本地上传",
        "task_id": receipt["task_id"],
        "webhooks": {},
    }
    assert notifications[0]["view_token"].startswith("upload_")
    assert "user-file.mp4" not in notifications[0]["view_token"]
    assert "/accepted-temp/" not in json.dumps(notifications[0])
    assert task_queue.get_nowait()["id"] == receipt["task_id"]


def test_upload_notification_exception_keeps_acceptance_and_receipt(
    lifecycle_client, monkeypatch
):
    _client, cache, _llm_queue, _user = lifecycle_client
    temp_manager = TempFileManager(str(cache.cache_dir.parent / "notification-failure-temp"))
    task_queue = asyncio.Queue(maxsize=2)
    registry = SimpleNamespace(
        try_register=lambda *_args: True,
        release=lambda *_args: None,
    )
    runtime = SimpleNamespace(
        started=True,
        upload_receiver_slots=threading.BoundedSemaphore(1),
        reserve_upload_temp=lambda _task, size, budget, _dir: size <= budget,
        release_upload_temp=lambda _task: None,
    )
    config = {
        "storage": {
            "temp_dir": str(temp_manager.base_dir),
            "upload_limits": {
                "max_file_mib": 1,
                "max_media_hours": 1,
                "receive_concurrency": 1,
                "upload_temp_budget_mib": 4,
            },
        }
    }

    class ReadyProcessor:
        done = lambda _self: False
        get_coro = staticmethod(lambda: transcription.process_task_queue)

    def fail_notification(**_kwargs):
        raise RuntimeError("notification formatter failure")

    exception_logs = []
    error_logs = []
    monkeypatch.setenv("VTA_UPLOADS_ENABLED", "true")
    monkeypatch.setattr(uploads_routes, "get_cache_manager", lambda: cache)
    monkeypatch.setattr(uploads_routes, "get_config", lambda: config)
    monkeypatch.setattr(uploads_routes, "get_task_queue", lambda: task_queue)
    monkeypatch.setattr(uploads_routes, "get_temp_manager", lambda: temp_manager)
    monkeypatch.setattr(uploads_routes, "get_inflight_registry", lambda: registry)
    monkeypatch.setattr(
        uploads_routes.logger,
        "exception",
        lambda *args: exception_logs.append(args),
    )
    monkeypatch.setattr(
        uploads_routes.logger,
        "error",
        lambda *args: error_logs.append(args),
    )
    monkeypatch.setattr(
        uploads_routes,
        "get_notification_router",
        lambda: SimpleNamespace(send_view_link=fail_notification),
    )

    raw = b"accepted despite notification failure"
    metadata = {
        "filename": "notification.mp4",
        "byte_size": len(raw),
        "title": "Notification failure",
        "source_url": None,
        "retention": "never",
        "processing_options": {},
    }
    key = f"{int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)}-{uuid.uuid4()}"
    headers = {
        "Authorization": "Bearer test-owner",
        "Content-Type": "application/octet-stream",
        "Idempotency-Key": key,
        "X-Upload-Metadata": base64.urlsafe_b64encode(
            json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode()
        ).decode().rstrip("="),
    }

    app = FastAPI()
    app.state.runtime = runtime
    app.state.queue_processor = ReadyProcessor()
    app.include_router(uploads_routes.router)
    app.dependency_overrides[verify_token] = lambda: OWNER
    with TestClient(app) as client:
        response = client.post("/api/uploads", content=raw, headers=headers)
        duplicate = client.post("/api/uploads", content=b"wrong body", headers=headers)

    assert response.status_code == 202, response.text
    receipt = response.json()
    accepted = cache.get_local_upload_by_owner_key("alice", key)
    assert accepted["state"] == "accepted"
    assert accepted["root_task_id"]
    assert receipt["upload_id"] == accepted["upload_id"]
    assert receipt["state"] == "accepted"
    assert receipt["task_id"] == accepted["root_task_id"]
    assert receipt["view_token"] == accepted["view_token"]
    assert receipt["error_code"] is None
    assert duplicate.status_code == 200
    assert duplicate.json() == receipt
    assert task_queue.qsize() == 1
    assert len(exception_logs) == 1
    assert "upload_background_notification_failed" in exception_logs[0][0]
    assert exception_logs[0][1] == accepted["root_task_id"]
    assert exception_logs[0][2] == accepted["upload_id"]
    assert isinstance(exception_logs[0][3], RuntimeError)
    assert error_logs == []


def test_http_upload_acceptance_normal_notification_emits_no_failure_logs(
    lifecycle_client, monkeypatch
):
    _client, cache, _llm_queue, _user = lifecycle_client
    temp_manager = TempFileManager(str(cache.cache_dir.parent / "notification-ok-temp"))
    task_queue = asyncio.Queue(maxsize=2)
    registry = SimpleNamespace(
        try_register=lambda *_args: True,
        release=lambda *_args: None,
    )
    notifications = []
    exception_logs = []
    error_logs = []
    runtime = SimpleNamespace(
        started=True,
        upload_receiver_slots=threading.BoundedSemaphore(1),
        reserve_upload_temp=lambda _task, size, budget, _dir: size <= budget,
        release_upload_temp=lambda _task: None,
    )
    config = {
        "storage": {
            "temp_dir": str(temp_manager.base_dir),
            "upload_limits": {
                "max_file_mib": 1,
                "max_media_hours": 1,
                "receive_concurrency": 1,
                "upload_temp_budget_mib": 4,
            },
        }
    }

    class ReadyProcessor:
        done = lambda _self: False
        get_coro = staticmethod(lambda: transcription.process_task_queue)

    monkeypatch.setenv("VTA_UPLOADS_ENABLED", "true")
    monkeypatch.setattr(uploads_routes, "get_cache_manager", lambda: cache)
    monkeypatch.setattr(uploads_routes, "get_config", lambda: config)
    monkeypatch.setattr(uploads_routes, "get_task_queue", lambda: task_queue)
    monkeypatch.setattr(uploads_routes, "get_temp_manager", lambda: temp_manager)
    monkeypatch.setattr(uploads_routes, "get_inflight_registry", lambda: registry)
    monkeypatch.setattr(uploads_routes.logger, "exception", lambda *args: exception_logs.append(args))
    monkeypatch.setattr(uploads_routes.logger, "error", lambda *args: error_logs.append(args))
    monkeypatch.setattr(
        uploads_routes,
        "get_notification_router",
        lambda: SimpleNamespace(
            send_view_link=lambda **kwargs: notifications.append(kwargs) or {"test": True}
        ),
    )

    raw = b"accepted with successful notification"
    metadata = {
        "filename": "ok.mp4",
        "byte_size": len(raw),
        "title": "OK notice",
        "source_url": None,
        "retention": "30d",
        "processing_options": {},
    }
    key = f"{int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)}-{uuid.uuid4()}"
    app = FastAPI()
    app.state.runtime = runtime
    app.state.queue_processor = ReadyProcessor()
    app.include_router(uploads_routes.router)
    app.dependency_overrides[verify_token] = lambda: OWNER
    with TestClient(app) as client:
        response = client.post(
            "/api/uploads",
            content=raw,
            headers={
                "Authorization": "Bearer test-owner",
                "Content-Type": "application/octet-stream",
                "Idempotency-Key": key,
                "X-Upload-Metadata": base64.urlsafe_b64encode(
                    json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode()
                ).decode().rstrip("="),
            },
        )

    assert response.status_code == 202, response.text
    assert len(notifications) == 1
    assert exception_logs == []
    assert error_logs == []
    assert task_queue.get_nowait()["id"] == response.json()["task_id"]


def test_upload_reprocess_routes_use_owner_gate_and_never_persist_legacy_token(
    lifecycle_client,
):
    client, cache, llm_queue, user = lifecycle_client
    endpoints = ("/api/recalibrate", "/api/resummarize", "/api/generate_notes")
    uploads = [
        _make_upload(
            cache,
            title=f"Owner title {index}",
            include_summary=index not in (1, 4),
        )
        for index in range(5)
    ]
    child_ids = []

    for endpoint, upload in zip(endpoints, uploads):
        response = client.post(endpoint, json={"view_token": upload["view_token"]})
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["code"] == 202
        assert payload["data"]["view_token"] == upload["view_token"]
        child_id = payload["data"]["task_id"]
        child_ids.append(child_id)
        child = cache.get_task_by_id(child_id)
        assert child["platform"] == "local_upload"
        assert child["media_id"] == upload["media_id"]
        assert child["view_token"] == ""
        assert child["submitted_by"] == "alice"
        assert llm_queue.get_nowait()["task_id"] == child_id

    repeated_resummarize = client.post(
        "/api/resummarize", json={"view_token": uploads[1]["view_token"]}
    )
    assert repeated_resummarize.status_code == 200, repeated_resummarize.text
    assert repeated_resummarize.json()["code"] == 202
    assert repeated_resummarize.json()["data"] == {
        "task_id": child_ids[1],
        "view_token": uploads[1]["view_token"],
        "coalesced": True,
    }
    assert llm_queue.empty()

    distinct_resummarize = client.post(
        "/api/resummarize", json={"view_token": uploads[4]["view_token"]}
    )
    assert distinct_resummarize.status_code == 200, distinct_resummarize.text
    distinct_resum_payload = distinct_resummarize.json()
    assert distinct_resum_payload["code"] == 202
    assert distinct_resum_payload["data"].get("coalesced") is not True
    distinct_resum_child = cache.get_task_by_id(distinct_resum_payload["data"]["task_id"])
    assert distinct_resum_child["media_id"] == uploads[4]["media_id"]
    assert llm_queue.get_nowait()["task_id"] == distinct_resum_child["task_id"]

    repeated_notes = client.post(
        "/api/generate_notes", json={"view_token": uploads[2]["view_token"]}
    )
    assert repeated_notes.status_code == 200, repeated_notes.text
    assert repeated_notes.json()["code"] == 202
    assert repeated_notes.json()["data"] == {
        "task_id": child_ids[2],
        "view_token": uploads[2]["view_token"],
        "coalesced": True,
    }
    assert llm_queue.empty()

    distinct_notes = client.post(
        "/api/generate_notes", json={"view_token": uploads[3]["view_token"]}
    )
    assert distinct_notes.status_code == 200, distinct_notes.text
    assert distinct_notes.json()["data"].get("coalesced") is not True
    distinct_child = cache.get_task_by_id(distinct_notes.json()["data"]["task_id"])
    assert distinct_child["media_id"] == uploads[3]["media_id"]
    assert llm_queue.get_nowait()["task_id"] == distinct_child["task_id"]

    user.update(user_id="bob", api_key="sk-bob")
    for endpoint, upload in zip(endpoints, uploads):
        response = client.post(endpoint, json={"view_token": upload["view_token"]})
        assert response.status_code == 404
    assert llm_queue.empty()

    root_before = cache.get_local_upload_by_id(uploads[0]["upload_id"])
    revoked = cache.revoke_local_upload(uploads[0]["upload_id"])
    cache.update_task_status(
        child_ids[0], "success", platform="local_upload", media_id=uploads[0]["media_id"]
    )
    cache.update_task_status(
        uploads[0]["root_task_id"], "failed", error_message="late root completion"
    )
    root_after = cache.get_local_upload_by_id(uploads[0]["upload_id"])
    assert root_after["revoked_at"] == revoked["revoked_at"]
    assert root_after["terminal_at"] == root_before["terminal_at"]
    assert root_after["expires_at"] == root_before["expires_at"]
    assert ViewTokenResolver(cache).get_view_data_by_token(uploads[0]["view_token"]) is None


def test_public_read_summary_exports_and_owner_history_close_without_content_bypass(
    lifecycle_client,
):
    client, cache, _llm_queue, user = lifecycle_client
    upload = _make_upload(cache, title="Private owner title")
    token = upload["view_token"]
    cache.save_llm_result(
        platform="local_upload", media_id=upload["media_id"],
        use_speaker_recognition=False, llm_type="calibrated",
        expected_files_loc=upload["files_loc"],
        content="A calibrated public body.",
    )
    cache.save_llm_result(
        platform="local_upload", media_id=upload["media_id"],
        use_speaker_recognition=False, llm_type="notes",
        expected_files_loc=upload["files_loc"],
        content="A detailed public note.",
    )
    cache.save_llm_status(
        platform="local_upload", media_id=upload["media_id"],
        use_speaker_recognition=False, notes_status=NotesStatus.GENERATED,
        expected_files_loc=upload["files_loc"],
    )
    content_by_type = {
        "calibrated": "A calibrated public body.",
        "summary": "A real public summary.",
        "notes": "A detailed public note.",
        "transcript": "actual transcript body",
    }
    default_view = client.get(f"/view/{token}")
    assert default_view.status_code == 200
    assert "A calibrated public body." in default_view.text
    for export_type, content in content_by_type.items():
        raw = client.get(f"/view/{token}?raw={export_type}")
        page = client.get(f"/view/{token}?page={export_type}")
        export = client.get(f"/export/{token}/{export_type}")
        assert raw.status_code == 200 and content in raw.text
        assert page.status_code == 200 and content in page.text
        assert export.status_code == 200 and content in export.text
    summary = client.get(f"/api/audit/summary?view_token={token}")
    assert summary.status_code == 200
    assert summary.json()["data"]["summary"] == "A real public summary."

    history = client.get("/api/audit/history?source=upload&status=all&limit=1&offset=0")
    item = history.json()["data"]["items"][0]
    assert history.status_code == 200
    assert history.json()["data"]["total"] == 1
    assert item["source"] == "upload"
    assert item["upload_id"] == upload["upload_id"]
    assert item["share_active"] is True
    assert "summary" not in item and "transcript" not in item
    assert item["view_token"] is None

    user.update(user_id="bob", api_key="sk-bob")
    assert client.get(f"/api/audit/summary?view_token={token}").status_code == 200
    user.update(user_id="alice", api_key="sk-alice")
    revoked = cache.revoke_local_upload(upload["upload_id"])
    assert revoked["revoked_at"]

    expired = _make_expired_upload(
        cache, title="Expired owner title"
    )
    closed_history = client.get("/api/audit/history?source=upload&status=all")
    closed_items = closed_history.json()["data"]["items"]
    closed_item = next(item for item in closed_items if item["upload_id"] == upload["upload_id"])
    expired_item = next(item for item in closed_items if item["upload_id"] == expired["upload_id"])
    assert closed_item["share_active"] is False
    assert closed_item["share_inactive_reason"] == "revoked"
    assert closed_item["title"] == "Private owner title"
    assert expired_item["share_active"] is False
    assert expired_item["share_inactive_reason"] == "expired"
    assert "summary" not in closed_item and "transcript" not in closed_item
    for export_type, content in content_by_type.items():
        for selector in ("raw", "page"):
            denied = client.get(f"/view/{token}?{selector}={export_type}")
            assert denied.status_code == 404
            assert content not in denied.text
        denied_export = client.get(f"/export/{token}/{export_type}")
        assert denied_export.status_code == 404
        assert content not in denied_export.text
    closed_default = client.get(f"/view/{token}")
    assert closed_default.status_code == 404
    assert closed_default.headers["X-VTA-Error-Code"] == "view_token_not_found"
    assert "A calibrated public body." not in closed_default.text
    assert client.get(f"/api/audit/summary?view_token={token}").status_code == 404
    for endpoint in ("/api/recalibrate", "/api/resummarize", "/api/generate_notes"):
        assert client.post(endpoint, json={"view_token": token}).status_code == 404


@pytest.mark.parametrize(
    "endpoint", ["/api/recalibrate", "/api/resummarize", "/api/generate_notes"]
)
def test_reprocess_admission_holds_sqlite_order_against_concurrent_close(
    lifecycle_client, monkeypatch, endpoint,
):
    client, cache, llm_queue, _user = lifecycle_client
    upload = _make_upload(
        cache, title="Concurrent close source", include_summary=False
    )
    original_admit = tasks_routes._admit_upload_reprocess
    admission_paused = threading.Event()
    release_admission = threading.Event()
    revoke_started = threading.Event()
    revoke_done = threading.Event()
    call_count = 0

    def pause_transaction_admission(cursor, view_token, user_id, cache_data):
        nonlocal call_count
        record = original_admit(cursor, view_token, user_id, cache_data)
        call_count += 1
        if call_count == 2:
            admission_paused.set()
            if not release_admission.wait(timeout=5):
                raise TimeoutError("controlled reprocess admission pause expired")
        return record

    monkeypatch.setattr(
        tasks_routes, "_admit_upload_reprocess", pause_transaction_admission
    )
    from concurrent.futures import ThreadPoolExecutor

    executor = ThreadPoolExecutor(max_workers=2)
    try:
        admission = executor.submit(
            client.post,
            endpoint,
            json={"view_token": upload["view_token"]},
        )
        assert admission_paused.wait(timeout=3)

        def close_share():
            revoke_started.set()
            try:
                cache.revoke_local_upload(upload["upload_id"])
            finally:
                revoke_done.set()

        revoke = executor.submit(close_share)
        assert revoke_started.wait(timeout=3)
        assert revoke_done.wait(timeout=0.1) is False
        release_admission.set()
        response = admission.result(timeout=3)
        revoke.result(timeout=3)
    finally:
        release_admission.set()
        executor.shutdown(wait=True)

    assert response.status_code == 200, response.text
    child = cache.get_task_by_id(response.json()["data"]["task_id"])
    assert child["view_token"] == ""
    assert child["media_id"] == upload["media_id"]
    assert cache.get_local_upload_by_id(upload["upload_id"])["revoked_at"] is not None
    assert llm_queue.qsize() == 1


@pytest.mark.parametrize(
    "endpoint", ["/api/recalibrate", "/api/resummarize", "/api/generate_notes"]
)
def test_reprocess_snapshot_before_close_is_rejected_by_fresh_transaction(
    lifecycle_client, monkeypatch, endpoint,
):
    client, cache, llm_queue, _user = lifecycle_client
    upload = _make_upload(
        cache, title="Close before admission", include_summary=False
    )
    cache_loaded = threading.Event()
    release_request = threading.Event()
    original_resolve = ViewTokenResolver.get_cache_by_view_token_strict

    def pause_after_initial_resolution(resolver, view_token, **kwargs):
        data = original_resolve(resolver, view_token, **kwargs)
        if data and data.get("platform") == "local_upload":
            cache_loaded.set()
            if not release_request.wait(timeout=5):
                raise TimeoutError("test did not release the pre-admission snapshot")
        return data

    monkeypatch.setattr(
        ViewTokenResolver,
        "get_cache_by_view_token_strict",
        pause_after_initial_resolution,
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(
            client.post,
            endpoint,
            json={"view_token": upload["view_token"]},
        )
        assert cache_loaded.wait(timeout=5)
        revoked = cache.revoke_local_upload(upload["upload_id"])
        release_request.set()
        response = pending.result(timeout=10)

    assert revoked["revoked_at"]
    assert response.status_code == 404
    with cache._get_cursor() as cursor:
        cursor.execute(
            """SELECT COUNT(*) FROM task_status
               WHERE platform = 'local_upload' AND media_id = ? AND task_id != ?""",
            (upload["media_id"], upload["root_task_id"]),
        )
        assert cursor.fetchone()[0] == 0
    assert llm_queue.empty()


@pytest.mark.parametrize("order", ["publish-before-revoke", "revoke-before-publish"])
def test_terminal_publish_and_revoke_are_both_write_once(
    lifecycle_client, monkeypatch, order,
):
    client, cache, _llm_queue, _user = lifecycle_client
    upload = _make_upload(
        cache,
        title="Terminal publication race",
        retention="30d",
        complete=False,
    )
    publish_reached_gate = threading.Event()
    release_publish = threading.Event()
    original_update = cache.update_task_status

    def controlled_terminal_publish(*args, **kwargs):
        if order == "revoke-before-publish":
            publish_reached_gate.set()
            if not release_publish.wait(timeout=5):
                raise TimeoutError("test did not release terminal publication")
            return original_update(*args, **kwargs)
        result = original_update(*args, **kwargs)
        publish_reached_gate.set()
        if not release_publish.wait(timeout=5):
            raise TimeoutError("test did not release terminal publication")
        return result

    monkeypatch.setattr(cache, "update_task_status", controlled_terminal_publish)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        publication = executor.submit(
            cache.update_task_status,
            upload["root_task_id"],
            "success",
            platform="local_upload",
            media_id=upload["media_id"],
            title="Terminal publication race",
        )
        assert publish_reached_gate.wait(timeout=5)
        revoked = cache.revoke_local_upload(upload["upload_id"])
        release_publish.set()
        assert publication.result(timeout=10) is True

    final = cache.get_local_upload_by_id(upload["upload_id"])
    assert final["revoked_at"] == revoked["revoked_at"]
    assert final["terminal_at"]
    assert final["expires_at"]
    assert cache.get_task_by_id(upload["root_task_id"])["status"] == "success"
    transcript = Path(cache.get_cache(
        platform="local_upload", media_id=upload["media_id"],
        use_speaker_recognition=False,
    )["file_path"]) / "transcript_capswriter.txt"
    assert transcript.read_text(encoding="utf-8") == "actual transcript body"
    denied = client.get(f"/view/{upload['view_token']}?raw=transcript")
    assert denied.status_code == 404
    assert "actual transcript body" not in denied.text


@pytest.mark.parametrize("order", ["publish-before-cleanup", "cleanup-before-publish"])
def test_active_upload_cleanup_and_cache_publish_preserve_body_in_both_orders(
    lifecycle_client, monkeypatch, order,
):
    _client, cache, _llm_queue, _user = lifecycle_client
    upload = _make_upload(
        cache, title="Cleanup publication race", retention="30d"
    )
    expiration_before = upload["expires_at"]
    old_updated_at = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)
    ).strftime("%Y-%m-%d %H:%M:%S")
    with cache._get_cursor() as cursor:
        cursor.execute(
            "UPDATE video_cache SET updated_at = ? WHERE platform = ? AND media_id = ?",
            (old_updated_at, "local_upload", upload["media_id"]),
        )

    role = threading.local()
    original_media_lock = cache.media_lock
    original_get_cursor = cache._get_cursor
    first_locked = threading.Event()
    release_first = threading.Event()
    candidate_snapshot = threading.Event()
    release_candidate_snapshot = threading.Event()
    publisher_started = threading.Event()

    @contextmanager
    def observe_cleanup_candidates():
        with original_get_cursor() as cursor:
            class CursorProxy:
                last_sql = ""

                def execute(self, sql, parameters=()):
                    self.last_sql = sql
                    return cursor.execute(sql, parameters)

                def fetchall(self):
                    rows = cursor.fetchall()
                    if (
                        getattr(role, "name", None) == "cleanup"
                        and "SELECT id, platform, media_id, files_loc" in self.last_sql
                    ):
                        candidate_snapshot.set()
                        if order == "publish-before-cleanup" and not release_candidate_snapshot.wait(timeout=5):
                            raise TimeoutError("test did not release the cleanup candidate snapshot")
                    return rows

                def __getattr__(self, name):
                    return getattr(cursor, name)

            yield CursorProxy()

    monkeypatch.setattr(cache, "_get_cursor", observe_cleanup_candidates)

    @contextmanager
    def controlled_media_lock(platform, media_id, timeout=None):
        current = getattr(role, "name", None)
        with original_media_lock(platform, media_id, timeout=timeout):
            if (order == "publish-before-cleanup" and current == "publisher") or (
                order == "cleanup-before-publish" and current == "cleanup"
            ):
                first_locked.set()
                if not release_first.wait(timeout=5):
                    raise TimeoutError("test did not release the first cache-lock owner")
            yield

    monkeypatch.setattr(cache, "media_lock", controlled_media_lock)

    def publish_cache():
        role.name = "publisher"
        publisher_started.set()
        return cache.save_cache(
            platform="local_upload",
            url="https://source.example.test/media?id=7",
            media_id=upload["media_id"],
            use_speaker_recognition=False,
            transcript_data="published after the cleanup candidate snapshot",
            transcript_type="capswriter",
            title="Cleanup publication race",
            author="",
            description="",
        )

    def clean_cache():
        role.name = "cleanup"
        return cache.cleanup_old_cache(days=1)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        first_operation = publish_cache if order == "publish-before-cleanup" else clean_cache
        second_operation = clean_cache if order == "publish-before-cleanup" else publish_cache
        first = executor.submit(first_operation)
        assert first_locked.wait(timeout=5)
        second = executor.submit(second_operation)
        if order == "publish-before-cleanup":
            assert candidate_snapshot.wait(timeout=5)
            release_candidate_snapshot.set()
        else:
            assert publisher_started.wait(timeout=5)
        release_first.set()
        results = (first.result(timeout=10), second.result(timeout=10))

    cleanup_count = next(result for result in results if isinstance(result, int))
    publish_result = next(result for result in results if isinstance(result, dict))
    assert cleanup_count == 0
    assert publish_result["media_id"] == upload["media_id"]
    transcript = Path(cache.get_cache(
        platform="local_upload", media_id=upload["media_id"],
        use_speaker_recognition=False,
    )["file_path"]) / "transcript_capswriter.txt"
    assert transcript.read_text(encoding="utf-8") == (
        "published after the cleanup candidate snapshot"
    )
    final = cache.get_local_upload_by_id(upload["upload_id"])
    assert final["root_task_id"] == upload["root_task_id"]
    assert final["media_id"] == upload["media_id"]
    assert final["expires_at"] == expiration_before


def test_upload_history_filters_owner_before_page_limit(lifecycle_client):
    client, cache, _llm_queue, _user = lifecycle_client
    older = _make_upload(cache, title="Alice older")
    newer = _make_upload(cache, title="Alice newer")
    outsider = _make_upload(cache, owner="bob", title="Bob newest")
    with cache._get_cursor() as cursor:
        for upload, timestamp in (
            (older, "2026-10-01 00:00:00"),
            (newer, "2026-10-02 00:00:00"),
            (outsider, "2026-10-03 00:00:00"),
        ):
            cursor.execute(
                "UPDATE task_status SET completed_at = ? WHERE task_id = ?",
                (timestamp, upload["root_task_id"]),
            )

    response = client.get(
        "/api/audit/history?source=upload&status=all&limit=1&offset=0"
    )
    data = response.json()["data"]
    assert response.status_code == 200
    assert data["total"] == 2
    assert [item["upload_id"] for item in data["items"]] == [newer["upload_id"]]
    assert data["items"][0]["title"] == "Alice newer"
    assert data["items"][0]["view_token"] is None
    assert data["items"][0]["upload_view_token"] == newer["view_token"]
    assert data["items"][0]["share_active"] is True
    root_task = cache.get_task_by_id(newer["root_task_id"])
    assert root_task["view_token"] == ""

    mismatched_platform = client.get(
        "/api/audit/history?source=upload&platform=youtube&status=all"
    )
    assert mismatched_platform.json()["data"]["total"] == 0

    cache.revoke_local_upload(newer["upload_id"])
    revoked_resp = client.get("/api/audit/history?source=upload&status=all&limit=1&offset=0")
    revoked_item = revoked_resp.json()["data"]["items"][0]
    assert revoked_item["share_active"] is False
    assert revoked_item["upload_view_token"] is None
    assert revoked_item["view_token"] is None
    assert revoked_item["share_inactive_reason"] == "revoked"


def test_dispatcher_uses_real_transcriber_then_cleans_owned_media_before_llm(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("VTA_UPLOADS_ENABLED", "true")
    cache = CacheManager(str(tmp_path / "cache"))
    temp_manager = TempFileManager(str(tmp_path / "temp"))
    task_queue = asyncio.Queue()
    llm_queue = queue.Queue()
    source_bytes = b"owned upload producer fixture bytes\x00\x01"
    options = {
        "calibrate": False,
        "summarize": False,
        "infer_speaker_names": False,
        "chapters": False,
    }
    now = datetime.datetime.now(datetime.timezone.utc)
    intent = cache.register_local_upload(
        owner_user_id="alice",
        idempotency_key=f"{int(now.timestamp() * 1000)}-{uuid.uuid4()}",
        retention="30d",
        intent_metadata={"filename": "fixture.mp4", "title": "Owned title"},
    )
    task_id = cache.generate_task_id()
    task_dir = temp_manager.create_task_dir(task_id)
    source_path = task_dir / "upload-source.bin"
    source_path.write_bytes(source_bytes)
    upload = cache.accept_local_upload(
        intent["upload_id"],
        media_id=f"upload_{uuid.uuid4().hex}",
        task_id=task_id,
        filename="fixture.mp4",
        title="Owned title",
        request_metadata={"filename": "fixture.mp4", "title": "Owned title"},
        media_path=str(source_path),
        byte_size=len(source_bytes),
        sha256=hashlib.sha256(source_bytes).hexdigest(),
        processing_options=options,
    )
    task_queue.put_nowait(
        {"id": task_id, "url": "", "platform": "local_upload", "processing_options": options}
    )

    from video_transcript_api.transcriber import capswriter_client as capswriter_module
    from video_transcript_api.transcriber import transcriber as transcriber_module
    from video_transcript_api.transcriber.transcriber import Transcriber

    workspace_dir = tmp_path / "workspace"
    monkeypatch.setattr(transcriber_module, "get_workspace_dir", lambda: str(workspace_dir))
    monkeypatch.setattr(capswriter_module.Config, "load_from_project_config", lambda: None)
    monkeypatch.setattr(capswriter_module.Config, "generate_funasr_compat", True)
    monkeypatch.setattr(
        capswriter_module,
        "load_config",
        lambda: {"capswriter": {"server_url": "ws://127.0.0.1:6006"}},
    )
    real_transcriber = Transcriber(
        config={"capswriter": {"server_url": "ws://127.0.0.1:6006", "max_retries": 0}}
    )
    transcript_bytes = "真实 CapsWriter 输出文本".encode("utf-8")
    asr_calls = []
    asr_output_paths = []
    reservations = []
    asr_peak_bytes = []
    llm_observation = {}
    llm_started = threading.Event()
    llm_done = threading.Event()

    # scope dlg-20261130-055819-43e931 seq=1：transcribe_file 新契约要求调用方
    # 传任务级 output_base（#341），fixture 原样转发给写盘路径，不改断言。
    def capswriter_fixture(audio_path, *, output_base, media_duration=None):
        asr_calls.append((str(audio_path), Path(audio_path).read_bytes(), media_duration))
        raw_result = {
            "task_id": "local-upload-fixture",
            "text_accu": transcript_bytes.decode("utf-8"),
            "tokens": list(transcript_bytes.decode("utf-8")),
            "timestamps": [
                round(index * 0.2, 2)
                for index in range(len(transcript_bytes.decode("utf-8")))
            ],
            "duration": 60.0,
            "time_start": 1.0,
            "time_complete": 2.0,
        }
        generated = asyncio.run(
            real_transcriber.capswriter_client._save_results(
                Path(audio_path), raw_result, output_base
            )
        )
        asr_output_paths.extend(generated)
        asr_peak_bytes.append(sum(path.stat().st_size for path in generated))
        return True, generated

    real_transcriber.capswriter_client.transcribe_file = capswriter_fixture

    def _build_local_upload_transcriber(output_dir=None):
        if output_dir is not None:
            real_transcriber.output_dir = str(output_dir)
            real_transcriber.capswriter_client.output_dir = str(output_dir)
        return real_transcriber

    monkeypatch.setattr(transcription, "Transcriber", _build_local_upload_transcriber)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(transcription, "cache_manager", cache)
    monkeypatch.setattr(transcription, "task_queue", task_queue)
    monkeypatch.setattr(transcription, "executor", executor)
    monkeypatch.setattr(transcription, "llm_task_queue", llm_queue)
    monkeypatch.setattr(transcription, "get_temp_manager", lambda: temp_manager)
    monkeypatch.setattr(
        transcription,
        "get_config",
        lambda: {"storage": {"upload_limits": {"max_media_hours": 1, "upload_temp_budget_mib": 8}}},
    )
    monkeypatch.setattr(transcription, "_ensure_audio_track", lambda _path: 60.0)
    monkeypatch.setattr(
        transcription,
        "create_downloader",
        lambda *_args, **_kwargs: pytest.fail("local upload reached URL downloader"),
    )
    from video_transcript_api.utils.url_parser import URLParser
    monkeypatch.setattr(
        URLParser, "parse", lambda *_args, **_kwargs: pytest.fail("local upload parsed a URL")
    )
    monkeypatch.setattr(transcription.slow_alert, "track_transcription", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(transcription.slow_alert, "duration_known", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(transcription.slow_alert, "cancel_all", lambda *_args, **_kwargs: None)

    delivered = []
    router = SimpleNamespace(
        notify_task_status=lambda **kwargs: delivered.append(kwargs) or {"fixture": True}
    )
    monkeypatch.setattr(transcription, "get_notification_router", lambda: router)
    monkeypatch.setattr(llm_ops, "cache_manager", cache)
    monkeypatch.setattr(llm_ops, "get_notification_router", lambda: router)
    monkeypatch.setattr(llm_ops.slow_alert, "track_llm", lambda *_args, **_kwargs: None)

    class NoModelWork:
        def process(self, **kwargs):
            llm_observation["source_exists"] = source_path.exists()
            llm_observation["task_dir_exists"] = task_dir.exists()
            llm_observation["asr_outputs_exist"] = [path.exists() for path in asr_output_paths]
            llm_started.set()
            assert kwargs["skip_calibration"] is True
            assert kwargs["skip_summary"] is True
            assert kwargs["skip_chapters"] is True
            return {
                "calibrated_text": "",
                "summary_text": None,
                "stats": {
                    "calibration_status": "disabled",
                    "summary_status": "disabled",
                    "chapters_status": "disabled",
                },
            }

    monkeypatch.setattr(llm_ops, "llm_coordinator", NoModelWork())
    loop_state = {}
    from loguru import logger as test_logger

    runtime = SimpleNamespace(
        inflight_registry=SimpleNamespace(
            release=lambda *_args: None,
            register_internal=lambda *_args: None,
            mark_started=lambda *_args: None,
        ),
        reserve_upload_temp=lambda _task, size, budget, _dir: (
            reservations.append(size) or size <= budget
        ),
        release_upload_temp=lambda _task: None,
        capswriter_slot=lambda _tracker=None: nullcontext(lambda: None),
        track_future=None,
        temp_manager=temp_manager,
        executor=executor,
        llm_queue=llm_queue,
        config={"llm": {"structured_calibration_for_plain": False}},
        logger=test_logger,
    )

    from video_transcript_api.api.context import run_with_runtime

    original_llm_put = llm_queue.put

    def put_before_cleanup(item, *args, **kwargs):
        original_llm_put(item, *args, **kwargs)
        if not llm_started.wait(timeout=5):
            raise TimeoutError("LLM consumer did not reach process before cleanup")

    llm_queue.put = put_before_cleanup

    def consume_llm_task():
        task = llm_queue.get()
        llm_observation["task"] = task
        try:
            run_with_runtime(runtime, llm_ops._handle_llm_task, task)
        finally:
            llm_done.set()

    llm_consumer = threading.Thread(target=consume_llm_task, name="upload-llm-consumer")
    llm_consumer.start()

    async def dispatch_and_wait():
        loop_state["loop"] = asyncio.get_running_loop()
        future_done = asyncio.Event()

        def track_future(future, *, kind="transcription", task_id=None):
            runtime.future = future
            future.add_done_callback(
                lambda _finished: loop_state["loop"].call_soon_threadsafe(future_done.set)
            )

        runtime.track_future = track_future
        bound = bind_runtime(runtime)
        dispatcher = asyncio.create_task(transcription.process_task_queue())
        try:
            await asyncio.wait_for(future_done.wait(), timeout=10)
            await asyncio.wait_for(asyncio.wrap_future(runtime.future), timeout=10)
        finally:
            dispatcher.cancel()
            try:
                await dispatcher
            except asyncio.CancelledError:
                pass
            unbind_runtime(bound)

    try:
        asyncio.run(dispatch_and_wait())
        assert llm_done.wait(timeout=5)
        llm_consumer.join(timeout=5)
    finally:
        executor.shutdown(wait=True)
    assert not llm_consumer.is_alive()
    assert len(asr_calls) == 1
    assert asr_calls[0] == (str(source_path), source_bytes, 60.0)
    expected_text_bytes = len(transcript_bytes)
    assert reservations[0] == len(source_bytes) + expected_text_bytes
    assert reservations[-2:] == [
        len(source_bytes) + asr_peak_bytes[0],
        len(source_bytes) + asr_peak_bytes[0],
    ]
    assert llm_queue.empty()
    llm_task = llm_observation["task"]
    assert llm_task["task_id"] == task_id
    assert llm_task["media_id"] == upload["media_id"]
    assert llm_task["processing_options"] == options
    assert llm_observation["source_exists"] is False
    assert llm_observation["task_dir_exists"] is False
    assert llm_observation["asr_outputs_exist"] == [False] * len(asr_output_paths)
    assert not source_path.exists()
    assert not task_dir.exists()
    root = cache.get_task_by_id(task_id)
    assert root["status"] == "success"
    assert root["view_token"] == ""
    stored = cache.get_local_upload_by_id(upload["upload_id"])
    assert stored["terminal_at"] == root["completed_at"]
    assert stored["expires_at"] is not None
    public_view = ViewTokenResolver(cache).get_view_data_by_token(upload["view_token"])
    assert public_view["status"] == "success"
    assert public_view["transcript"] == "真实 CapsWriter 输出文本"
    assert any(
        item.get("view_url", "").endswith(f"/view/{upload['view_token']}")
        and item.get("title") == "Owned title"
        for item in delivered
    )
    cache.close()


def test_local_upload_funasr_branch_observes_source_only_before_llm(
    tmp_path, monkeypatch
):
    cache = CacheManager(str(tmp_path / "cache"))
    temp_manager = TempFileManager(str(tmp_path / "temp"))
    llm_queue = queue.Queue()
    source_bytes = b"funasr upload source"
    options = {
        "calibrate": False,
        "summarize": False,
        "infer_speaker_names": False,
        "chapters": False,
    }
    now = datetime.datetime.now(datetime.timezone.utc)
    intent = cache.register_local_upload(
        owner_user_id="alice",
        idempotency_key=f"{int(now.timestamp() * 1000)}-{uuid.uuid4()}",
        retention="never",
        intent_metadata={"filename": "speaker.mp4", "title": "Speaker title"},
    )
    task_id = cache.generate_task_id()
    task_dir = temp_manager.create_task_dir(task_id)
    source_path = task_dir / "upload-source.bin"
    source_path.write_bytes(source_bytes)
    upload = cache.accept_local_upload(
        intent["upload_id"],
        media_id=f"upload_{uuid.uuid4().hex}",
        task_id=task_id,
        filename="speaker.mp4",
        title="Speaker title",
        request_metadata={"filename": "speaker.mp4", "title": "Speaker title"},
        media_path=str(source_path),
        byte_size=len(source_bytes),
        sha256=hashlib.sha256(source_bytes).hexdigest(),
        processing_options=options,
    )
    cache.update_task_status(task_id, "processing")
    reservations = []
    runtime = SimpleNamespace(
        reserve_upload_temp=lambda _task, size, budget, _dir: (
            reservations.append(size) or size <= budget
        ),
        release_upload_temp=lambda _task: None,
        inflight_registry=SimpleNamespace(
            register_internal=lambda *_args: None,
            release=lambda *_args: None,
        ),
    )

    class FakeFunASR:
        def transcribe_sync(self, audio_path):
            assert Path(audio_path).read_bytes() == source_bytes
            assert sorted(path.name for path in task_dir.iterdir()) == [
                "upload-source.bin"
            ]
            return {
                "formatted_text": "Speaker A: spoken words",
                "transcription_result": {
                    "segments": [
                        {"speaker": "A", "text": "spoken words"},
                    ]
                },
            }

    router = SimpleNamespace(
        notify_task_status=lambda **_kwargs: {"fixture": True}
    )
    monkeypatch.setattr(transcription, "cache_manager", cache)
    monkeypatch.setattr(transcription, "llm_task_queue", llm_queue)
    monkeypatch.setattr(transcription, "get_temp_manager", lambda: temp_manager)
    monkeypatch.setattr(transcription, "get_runtime", lambda: runtime)
    monkeypatch.setattr(
        transcription,
        "get_inflight_registry",
        lambda: runtime.inflight_registry,
    )
    monkeypatch.setattr(
        transcription,
        "get_config",
        lambda: {"storage": {"upload_limits": {
            "max_media_hours": 1,
            "upload_temp_budget_mib": 8,
        }}},
    )
    monkeypatch.setattr(transcription, "FunASRSpeakerClient", FakeFunASR)
    monkeypatch.setattr(transcription, "_ensure_audio_track", lambda _path: 60.0)
    monkeypatch.setattr(transcription, "get_notification_router", lambda: router)
    monkeypatch.setattr(
        transcription.slow_alert,
        "track_transcription",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        transcription.slow_alert,
        "duration_known",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        transcription.slow_alert,
        "cancel_all",
        lambda *_args, **_kwargs: None,
    )

    try:
        result = transcription.process_transcription(
            task_id,
            "",
            use_speaker_recognition=True,
            metadata_override={"title": "Speaker title"},
            processing_options=options,
            local_media_path=str(source_path),
            local_media_id=upload["media_id"],
        )
        assert result["status"] == "success"
        assert reservations == [len(source_bytes)]
        assert not source_path.exists()
        assert not task_dir.exists()
        assert llm_queue.qsize() == 1
        assert llm_queue.get_nowait()["transcription_data"]["segments"]
    finally:
        cache.close()


@pytest.mark.parametrize(("page_status", "http_status"), [
    ("processing", 202), ("failed", 500), ("file_cleaned", 410),
])
def test_public_status_pages_keep_language_switch(lifecycle_client, page_status, http_status):
    client, cache, _, _ = lifecycle_client
    upload = _make_upload(cache, include_summary=False, complete=False)
    if page_status != "processing":
        # Simulate completed cache cleanup, not a dangling row with lost files.
        with cache._get_cursor() as cursor:
            cursor.execute(
                "DELETE FROM video_cache WHERE platform = 'local_upload' AND media_id = ?",
                (upload["media_id"],),
            )
    root_status = "success" if page_status == "file_cleaned" else page_status
    cache.update_task_status(
        upload["root_task_id"], root_status,
        platform="local_upload", media_id=upload["media_id"],
    )
    stored = cache.get_local_upload_by_id(upload["upload_id"])
    assert stored["root_status"] == root_status
    view_data = ViewTokenResolver(cache).get_view_data_by_token(upload["view_token"])
    assert view_data["status"] == page_status
    assert "view_token" not in view_data

    response = client.get(f"/view/{upload['view_token']}?lang=en&source=keep")
    assert response.status_code == http_status
    assert f'href="/view/{upload["view_token"]}?source=keep&amp;lang=zh-CN"' in response.text
    assert f'href="/view/{upload["view_token"]}?source=keep&amp;lang=en"' in response.text


def test_public_view_language_isolated_across_concurrent_requests(lifecycle_client):
    client, cache, _llm_queue, _user = lifecycle_client
    from video_transcript_api.utils.logging.logger import load_config

    config = load_config()
    old_language = config.get("language")
    old_web = config.get("web")
    config["language"] = "zh-CN"
    config["web"] = {"deep_read_prompts": []}
    try:
        upload = _make_upload(cache, title="中文原始标题")
        cache.save_llm_result(
            platform="local_upload",
            media_id=upload["media_id"],
            use_speaker_recognition=False,
            llm_type="calibrated",
            expected_files_loc=upload["files_loc"],
            content="中文校对正文，原样保留。",
        )
        cache.save_llm_result(
            platform="local_upload",
            media_id=upload["media_id"],
            use_speaker_recognition=False,
            llm_type="summary",
            expected_files_loc=upload["files_loc"],
            content="原始摘要保持中文。",
        )
        token = upload["view_token"]
        view_data = ViewTokenResolver(cache).get_view_data_by_token(token)
        cache_dir = Path(view_data["cache_dir"])
        (cache_dir / "llm_processed.json").write_text(
            json.dumps(
                {
                    "dialogs": [
                        {
                            "segment_id": "seg_1", "speaker": "说话人1",
                            "speaker_id": "S1", "text": "中文校对正文，原样保留。",
                        },
                    ],
                    "speaker_inference_meta": {"S1": {"applied": False}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        card_path = cache_dir / "llm_share_card.json"
        card_path.write_text(json.dumps({
            "version": 1,
            "headline": "分享卡标题",
            "points": ["分享卡要点"],
            "generated_at": "2026-10-15T12:00:00+00:00",
        }), encoding="utf-8")
        for language, image_bytes in (("zh-CN", b"zh-card-bytes"), ("en", b"en-card-bytes")):
            (cache_dir / f"og_card.{language}.png").write_bytes(image_bytes)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            english_future = pool.submit(client.get, f"/view/{token}?lang=en&source=keep")
            chinese_future = pool.submit(client.get, f"/view/{token}?lang=zh-CN")
            english = english_future.result()
            chinese = chinese_future.result()

        assert english.status_code == chinese.status_code == 200
        assert 'lang="en"' in english.text
        assert "Summary" in english.text
        assert "中文原始标题" in english.text
        assert "中文校对正文，原样保留。" in english.text
        assert 'data-speaker-status="pending">Unconfirmed</span>' in english.text
        assert "说话人1" in english.text
        assert "Copy deep-read prompt" in english.text
        assert r"\u8bf7\u8bfb\u53d6\u4e0b\u9762 URL" in english.text
        assert f"/view/{token}?source=keep&amp;lang=zh-CN" in english.text
        assert f"/og/{token}.png?v=" in english.text and "&amp;lang=en" in english.text
        assert chinese.status_code == 200 and 'lang="zh-CN"' in chinese.text

        og_english = client.get(f"/og/{token}.png?lang=en")
        og_chinese = client.get(f"/og/{token}.png")
        assert og_english.content == b"en-card-bytes"
        assert og_chinese.content == b"zh-card-bytes"
        assert og_english.headers["Cache-Control"] == "private, no-store"

        raw = client.get(f"/view/{token}?raw=calibrated&lang=en")
        raw_bytes = raw.content
        assert raw.status_code == 200
        assert raw.headers["Cache-Control"] == "private, no-store"
        assert "中文原始标题".encode() in raw_bytes
        assert "中文校对正文，原样保留。".encode() in raw_bytes

        page = client.get(f"/view/{token}?page=summary&lang=en")
        page_bytes = page.content
        assert page.status_code == 200
        assert page.headers["Cache-Control"] == "private, no-store"
        assert b'<html lang="en">' in page_bytes
        assert b'property="og:locale" content="en"' in page_bytes
        assert "原始摘要保持中文。".encode() in page_bytes

        invalid_empty = client.get(f"/view/{token}?lang=")
        invalid_tag = client.get(f"/view/{token}?lang=fr")
        invalid_og = client.get(f"/og/{token}.png?lang=fr")
        assert invalid_empty.status_code == invalid_tag.status_code == invalid_og.status_code == 400
        assert invalid_empty.headers["Cache-Control"] == "private, no-store"
        assert invalid_empty.headers["Content-Type"] == "text/plain; charset=utf-8"
        assert invalid_empty.content == "公开页面语言参数无效，仅支持 zh-CN 或 en".encode("utf-8")
        assert invalid_og.headers["Content-Type"] == "text/plain; charset=utf-8"
        assert invalid_og.content == invalid_empty.content

        after_parallel = client.get(f"/view/{token}")
        assert 'lang="zh-CN"' in after_parallel.text
        assert "内容总结" in after_parallel.text
    finally:
        if old_language is None:
            config.pop("language", None)
        else:
            config["language"] = old_language
        if old_web is None:
            config.pop("web", None)
        else:
            config["web"] = old_web
