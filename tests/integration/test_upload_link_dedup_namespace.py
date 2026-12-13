"""Link dedup ignores local-upload rows that recorded a source address.

A local upload stores the caller-supplied source address on task_status.url
with an empty view_token. A later ordinary link submission of that same
address must not inherit the blank token. Upload tokens stay valid, and a
second ordinary submission of the same link still reuses its own result.

Console output stays ASCII-only.
"""

import asyncio
import base64
import datetime
import json
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api.context import RuntimeContext, bind_runtime, unbind_runtime
from video_transcript_api.api.routes import tasks as tasks_routes
from video_transcript_api.api.routes import uploads as uploads_routes
from video_transcript_api.api.routes import views as views_routes
from video_transcript_api.api.services.transcription import process_task_queue, verify_token
from video_transcript_api.utils import busy_lock
from video_transcript_api.utils.logging.audit_logger import AuditLogger
from video_transcript_api.utils.task_status import TaskStatus

SOURCE_URL = "https://www.youtube.com/watch?v=namespace01"
TRANSCRIPT_BODY = "namespace link transcript body"
UPLOAD_TITLE = "Namespace upload title"


def _config(tmp_path):
    return {
        "api": {
            "host": "127.0.0.1",
            "port": 8000,
            "auth_token": "namespace-config-token",
        },
        "concurrent": {"max_workers": 1, "queue_size": 2, "llm_max_workers": 1},
        "storage": {
            "cache_dir": str(tmp_path / "cache"),
            "workspace_dir": str(tmp_path / "workspace"),
            "temp_dir": str(tmp_path / "temp"),
            "audit_db": str(tmp_path / "audit.db"),
            "upload_limits": {
                "max_file_mib": 2,
                "max_media_hours": 1,
                "receive_concurrency": 1,
                "upload_temp_budget_mib": 8,
            },
        },
        "web": {"base_url": "http://localhost:8000"},
        "llm": {
            "api_key": "test-llm-key",
            "base_url": "http://127.0.0.1:1/v1",
            "calibrate_model": "test-calibrate-model",
            "summary_model": "test-summary-model",
        },
        "log": {"file": str(tmp_path / "app.log")},
    }


class _ReadyProcessor:
    done = lambda _self: False
    get_coro = staticmethod(lambda: process_task_queue)


def _metadata_header(payload):
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


@pytest.fixture()
def namespace_client(tmp_path, monkeypatch):
    monkeypatch.setenv("VTA_UPLOADS_ENABLED", "true")
    lock_path = tmp_path / "busy.lock"
    lock_path.touch()
    busy_lock.reset_busy_lock_for_testing()
    busy_lock.configure_busy_lock(str(lock_path))
    runtime = RuntimeContext(_config(tmp_path))
    runtime.start()
    runtime.audit_logger.close()
    runtime.audit_logger = AuditLogger(str(tmp_path / "audit.db"))
    runtime.cache_manager.audit_logger = runtime.audit_logger
    current_user = {"user_id": "alice", "api_key": "namespace-owner-token"}

    app = FastAPI()
    app.state.runtime = runtime
    app.state.queue_processor = _ReadyProcessor()
    app.include_router(uploads_routes.router)
    app.include_router(tasks_routes.router)
    app.include_router(views_routes.router)

    async def authenticated_user():
        return dict(current_user)

    app.dependency_overrides[verify_token] = authenticated_user

    @app.middleware("http")
    async def bind_namespace_runtime(request, call_next):
        token = bind_runtime(runtime)
        try:
            return await call_next(request)
        finally:
            unbind_runtime(token)

    with TestClient(app) as client:
        yield client, runtime, current_user
    runtime.close()


def _accept_upload(client, source_url):
    raw = b"namespace producer bytes\n"
    metadata = {
        "filename": "meeting.mp4",
        "byte_size": len(raw),
        "title": UPLOAD_TITLE,
        "source_url": source_url,
        "retention": "never",
        "processing_options": {"calibrate": False, "summarize": False},
    }
    key = (
        f"{int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)}"
        f"-{uuid.uuid4()}"
    )
    response = client.post(
        "/api/uploads",
        content=raw,
        headers={
            "Authorization": "Bearer namespace-owner",
            "Content-Type": "application/octet-stream",
            "Idempotency-Key": key,
            "X-Upload-Metadata": _metadata_header(metadata),
        },
    )
    assert response.status_code == 202, response.text
    return response.json()


def _finish_upload_root(cache, receipt):
    upload = cache.get_local_upload_by_id(receipt["upload_id"])
    published = cache.save_cache(
        platform="local_upload",
        url=SOURCE_URL,
        media_id=upload["media_id"],
        use_speaker_recognition=False,
        transcript_data="upload transcript body",
        transcript_type="capswriter",
        title=UPLOAD_TITLE,
        author="",
        description="",
    )
    cache.save_llm_result(
        platform="local_upload",
        media_id=upload["media_id"],
        use_speaker_recognition=False,
        llm_type="calibrated",
        expected_files_loc=published["files_loc"],
        content="upload transcript body",
    )
    cache.update_task_status(
        receipt["task_id"],
        TaskStatus.SUCCESS,
        platform="local_upload",
        media_id=cache.get_local_upload_by_id(receipt["upload_id"])["media_id"],
        title=UPLOAD_TITLE,
    )
    return published


def _submit_link(client, url, *, speaker=False):
    response = client.post(
        "/api/transcribe",
        json={
            "url": url,
            "use_speaker_recognition": speaker,
            "notify": "none",
            "processing_options": {
                "calibrate": False,
                "summarize": False,
                "infer_speaker_names": False,
            },
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 202
    return body["data"]


def _drain_link_worker(runtime):
    try:
        item = asyncio.run(asyncio.wait_for(runtime.task_queue.get(), timeout=2))
    except TimeoutError:
        raise AssertionError("transcription queue had no item before timeout")
    runtime.task_queue.task_done()
    return item


def test_upload_source_address_does_not_supply_blank_link_token(
    namespace_client,
):
    """An upload root row must not satisfy ordinary link dedup for its source."""
    client, runtime, current_user = namespace_client
    cache = runtime.cache_manager

    receipt = _accept_upload(client, SOURCE_URL)
    assert receipt["view_token"].startswith("upload_")
    upload = cache.get_local_upload_by_id(receipt["upload_id"])
    with cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT view_token, url, platform, status FROM task_status WHERE task_id = ?",
            (receipt["task_id"],),
        )
        root_token, root_url, root_platform, root_status = cursor.fetchone()
    assert root_token == ""
    assert root_url == SOURCE_URL
    assert root_platform == "local_upload"
    assert root_status == "queued"
    _finish_upload_root(cache, receipt)
    admitted = _drain_link_worker(runtime)
    assert admitted["id"] == receipt["task_id"]
    assert admitted["platform"] == "local_upload"
    runtime.inflight_registry.release("transcription", receipt["task_id"])

    current_user["user_id"] = "bob"
    first = _submit_link(client, SOURCE_URL)
    assert first["view_token"]
    assert not first["view_token"].startswith("upload_")
    queued = _drain_link_worker(runtime)
    assert queued["id"] == first["task_id"]
    published = cache.save_cache(
        platform="youtube",
        url=SOURCE_URL,
        media_id="namespace01",
        use_speaker_recognition=False,
        transcript_data=TRANSCRIPT_BODY,
        transcript_type="capswriter",
        title="Namespace link title",
        author="Link author",
        description="",
    )
    cache.save_llm_result(
        platform="youtube",
        media_id="namespace01",
        use_speaker_recognition=False,
        llm_type="calibrated",
        expected_files_loc=published["files_loc"],
        content=TRANSCRIPT_BODY,
    )
    cache.update_task_status(
        first["task_id"],
        TaskStatus.SUCCESS,
        platform="youtube",
        media_id="namespace01",
        title="Namespace link title",
    )

    view = client.get(f"/view/{first['view_token']}")
    assert view.status_code == 200
    assert TRANSCRIPT_BODY in view.text
    assert UPLOAD_TITLE not in view.text

    upload_view = client.get(f"/view/{receipt['view_token']}")
    assert upload_view.status_code == 200
    assert "upload transcript body" in upload_view.text

    current_user["user_id"] = "carol"
    second = _submit_link(client, SOURCE_URL)
    assert second["view_token"] == first["view_token"]
    assert second["task_id"] != first["task_id"]
    reused = _drain_link_worker(runtime)
    assert reused["id"] == second["task_id"]
    with cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT view_token, platform FROM task_status WHERE task_id = ?",
            (second["task_id"],),
        )
        second_token, second_platform = cursor.fetchone()
    assert second_token == first["view_token"]
    assert second_platform == "youtube"
    assert Path(cache.cache_dir).is_dir()
