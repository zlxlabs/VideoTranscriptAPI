"""A public share keeps the media canonical source across later submissions.

Two synthetic accounts share one public media identity. After account A
publishes a successful share, account B resubmits the same identity with a
different request address. A's share page, HTML export, and text metadata
must keep the platform-and-media canonical source, not B's request address.

Console output stays ASCII-only.
"""

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api.context import RuntimeContext, bind_runtime, unbind_runtime
from video_transcript_api.api.routes import tasks as tasks_routes
from video_transcript_api.api.routes import views as views_routes
from video_transcript_api.api.services.transcription import verify_token
from video_transcript_api.utils import busy_lock
from video_transcript_api.utils.llm_status import SummaryStatus
from video_transcript_api.utils.logging.audit_logger import AuditLogger
from video_transcript_api.utils.task_status import TaskStatus

MEDIA_ID = "sharecanon1"
CANONICAL_URL = f"https://www.youtube.com/watch?v={MEDIA_ID}"
ACCOUNT_A_URL = f"https://youtu.be/{MEDIA_ID}"
ACCOUNT_B_URL = f"https://m.youtube.com/watch?v={MEDIA_ID}"
TRANSCRIPT_BODY = "canonical share transcript body"
SUMMARY_BODY = "Canonical share summary paragraph."


def _config(tmp_path):
    return {
        "api": {
            "host": "127.0.0.1",
            "port": 8000,
            "auth_token": "share-source-config-token",
        },
        "concurrent": {"max_workers": 1, "queue_size": 4, "llm_max_workers": 1},
        "storage": {
            "cache_dir": str(tmp_path / "cache"),
            "workspace_dir": str(tmp_path / "workspace"),
            "temp_dir": str(tmp_path / "temp"),
            "audit_db": str(tmp_path / "audit.db"),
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


@pytest.fixture()
def share_client(tmp_path, monkeypatch):
    lock_path = tmp_path / "busy.lock"
    lock_path.touch()
    monkeypatch.setattr(busy_lock, "BUSY_LOCK_PATH", str(lock_path))
    runtime = RuntimeContext(_config(tmp_path))
    runtime.start()
    runtime.audit_logger.close()
    runtime.audit_logger = AuditLogger(str(tmp_path / "audit.db"))
    runtime.cache_manager.audit_logger = runtime.audit_logger
    current_user = {"user_id": "account-a", "api_key": "share-source-token"}

    app = FastAPI()
    app.state.runtime = runtime
    app.include_router(tasks_routes.router)
    app.include_router(views_routes.router)

    async def authenticated_user():
        return dict(current_user)

    app.dependency_overrides[verify_token] = authenticated_user

    @app.middleware("http")
    async def bind_share_runtime(request, call_next):
        token = bind_runtime(runtime)
        try:
            return await call_next(request)
        finally:
            unbind_runtime(token)

    with TestClient(app) as client:
        yield client, runtime, current_user
    runtime.close()


def _submit(client, url):
    response = client.post(
        "/api/transcribe",
        json={
            "url": url,
            "notify": "none",
            "processing_options": {
                "calibrate": False,
                "summarize": True,
                "infer_speaker_names": False,
            },
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 202
    return body["data"]


def _drain(runtime):
    item = asyncio.run(runtime.task_queue.get())
    runtime.task_queue.task_done()
    return item


def _publish_success(cache, task_id):
    published = cache.save_cache(
        platform="youtube",
        url=CANONICAL_URL,
        media_id=MEDIA_ID,
        use_speaker_recognition=False,
        transcript_data=TRANSCRIPT_BODY,
        transcript_type="capswriter",
        title="Canonical share title",
        author="Share author",
        description="",
    )
    cache.save_llm_result(
        platform="youtube",
        media_id=MEDIA_ID,
        use_speaker_recognition=False,
        llm_type="calibrated",
        expected_files_loc=published["files_loc"],
        content=TRANSCRIPT_BODY,
    )
    cache.save_llm_result(
        platform="youtube",
        media_id=MEDIA_ID,
        use_speaker_recognition=False,
        llm_type="summary",
        expected_files_loc=published["files_loc"],
        content=SUMMARY_BODY,
    )
    cache.save_llm_status(
        platform="youtube",
        media_id=MEDIA_ID,
        use_speaker_recognition=False,
        expected_files_loc=published["files_loc"],
        summary_status=SummaryStatus.GENERATED,
    )
    cache.update_task_status(
        task_id,
        TaskStatus.SUCCESS,
        platform="youtube",
        media_id=MEDIA_ID,
        title="Canonical share title",
        summary_status=SummaryStatus.GENERATED,
    )


def test_share_source_stays_canonical_after_sibling_request(share_client):
    """Account B's request address must not replace account A's public source."""
    client, runtime, current_user = share_client
    cache = runtime.cache_manager

    first = _submit(client, ACCOUNT_A_URL)
    queued = _drain(runtime)
    assert queued["url"] == ACCOUNT_A_URL
    _publish_success(cache, first["task_id"])

    home_before = client.get(f"/view/{first['view_token']}")
    assert home_before.status_code == 200
    assert TRANSCRIPT_BODY in home_before.text
    assert SUMMARY_BODY in home_before.text

    current_user["user_id"] = "account-b"
    second = _submit(client, ACCOUNT_B_URL)
    assert second["view_token"] == first["view_token"]
    assert second["task_id"] != first["task_id"]
    sibling = _drain(runtime)
    assert sibling["url"] == ACCOUNT_B_URL
    cache.update_task_status(
        second["task_id"],
        TaskStatus.SUCCESS,
        platform="youtube",
        media_id=MEDIA_ID,
        title="Canonical share title",
        summary_status=SummaryStatus.GENERATED,
    )

    home = client.get(f"/view/{first['view_token']}")
    page = client.get(f"/view/{first['view_token']}?page=summary")
    raw = client.get(f"/view/{first['view_token']}?raw=summary")
    assert home.status_code == 200
    assert page.status_code == 200
    assert raw.status_code == 200
    assert ACCOUNT_B_URL not in home.text
    assert ACCOUNT_B_URL not in page.text
    assert ACCOUNT_B_URL not in raw.text
    assert CANONICAL_URL in home.text
    assert CANONICAL_URL in page.text
    assert f"Source: {CANONICAL_URL}" in raw.text
    assert raw.headers["x-source-url"] == CANONICAL_URL
