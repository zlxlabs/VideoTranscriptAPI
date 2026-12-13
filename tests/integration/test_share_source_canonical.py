"""A public share keeps the request address of the task its token was issued to.

Two synthetic accounts share one public media identity. After account A
publishes a share, account B resubmits the same identity with a different
request address and becomes the newer successful row. A's share page, HTML
export, and text metadata keep A's own request address, not B's and not an
address rebuilt from the media id.

Console output stays ASCII-only.
"""

import asyncio
import datetime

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
ACCOUNT_A_URL = f"https://youtu.be/{MEDIA_ID}"
ACCOUNT_B_URL = f"https://m.youtube.com/watch?v={MEDIA_ID}"
TRANSCRIPT_BODY = "share source transcript body"
SUMMARY_BODY = "Share source summary paragraph."
SHARE_TITLE = "Share source title"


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
    busy_lock.reset_busy_lock_for_testing()
    busy_lock.configure_busy_lock(str(lock_path))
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
    try:
        item = asyncio.run(asyncio.wait_for(runtime.task_queue.get(), timeout=2))
    except TimeoutError:
        raise AssertionError("transcription queue had no item before timeout")
    runtime.task_queue.task_done()
    return item


def _stamp_created_at(cache, task_id, timestamp):
    with cache._get_cursor() as cursor:
        cursor.execute(
            "UPDATE task_status SET created_at = ? WHERE task_id = ?",
            (timestamp, task_id),
        )


def _stamp_terminal_at(cache, task_id, timestamp):
    with cache._get_cursor() as cursor:
        cursor.execute(
            "UPDATE task_status SET created_at = ?, completed_at = ? WHERE task_id = ?",
            (timestamp, timestamp, task_id),
        )


def _recorded_issued_source(cache, view_token):
    with cache._get_cursor() as cursor:
        cursor.execute(
            "SELECT issued_url FROM view_token_issued_source WHERE view_token = ?",
            (view_token,),
        )
        row = cursor.fetchone()
    return None if row is None else row["issued_url"]


def _publish_success(cache, task_id):
    task = cache.get_task_by_id(task_id)
    platform = task["platform"]
    media_id = task["media_id"]
    published = cache.save_cache(
        platform=platform,
        url=task["url"],
        media_id=media_id,
        use_speaker_recognition=False,
        transcript_data=TRANSCRIPT_BODY,
        transcript_type="capswriter",
        title=SHARE_TITLE,
        author="Share author",
        description="",
    )
    cache.save_llm_result(
        platform=platform,
        media_id=media_id,
        use_speaker_recognition=False,
        llm_type="calibrated",
        expected_files_loc=published["files_loc"],
        content=TRANSCRIPT_BODY,
    )
    cache.save_llm_result(
        platform=platform,
        media_id=media_id,
        use_speaker_recognition=False,
        llm_type="summary",
        expected_files_loc=published["files_loc"],
        content=SUMMARY_BODY,
    )
    cache.save_llm_status(
        platform=platform,
        media_id=media_id,
        use_speaker_recognition=False,
        expected_files_loc=published["files_loc"],
        summary_status=SummaryStatus.GENERATED,
    )
    cache.update_task_status(
        task_id,
        TaskStatus.SUCCESS,
        platform=platform,
        media_id=media_id,
        title=SHARE_TITLE,
        summary_status=SummaryStatus.GENERATED,
    )


def _later_success(cache, task_id):
    task = cache.get_task_by_id(task_id)
    cache.update_task_status(
        task_id,
        TaskStatus.SUCCESS,
        platform=task["platform"],
        media_id=task["media_id"],
        title=SHARE_TITLE,
        summary_status=SummaryStatus.GENERATED,
    )


def _assert_issued_source(client, view_token, owner_url, sibling_url):
    home = client.get(f"/view/{view_token}")
    page = client.get(f"/view/{view_token}?page=summary")
    raw = client.get(f"/view/{view_token}?raw=summary")
    assert home.status_code == 200
    assert page.status_code == 200
    assert raw.status_code == 200
    assert TRANSCRIPT_BODY in home.text
    for body in (home.text, page.text, raw.text):
        assert owner_url in body
        assert sibling_url not in body
    assert f"Source: {owner_url}" in raw.text
    assert raw.headers["x-source-url"] == owner_url


def _share_then_newer_sibling(share_client, owner_url, sibling_url):
    """Issue a share, then let another account's later success reuse the token."""
    client, runtime, current_user = share_client
    cache = runtime.cache_manager
    first = _submit(client, owner_url)
    queued = _drain(runtime)
    assert queued["url"] == owner_url
    _stamp_created_at(cache, first["task_id"], "2026-01-01 00:00:00")
    _publish_success(cache, first["task_id"])

    current_user["user_id"] = "account-b"
    second = _submit(client, sibling_url)
    assert second["view_token"] == first["view_token"]
    assert second["task_id"] != first["task_id"]
    sibling = _drain(runtime)
    assert sibling["url"] == sibling_url
    _stamp_created_at(cache, second["task_id"], "2026-01-02 00:00:00")
    _later_success(cache, second["task_id"])
    return client, first["view_token"]


def test_share_source_stays_canonical_after_sibling_request(share_client):
    """The token keeps the request address it was issued with."""
    client, view_token = _share_then_newer_sibling(
        share_client, ACCOUNT_A_URL, ACCOUNT_B_URL
    )
    _assert_issued_source(client, view_token, ACCOUNT_A_URL, ACCOUNT_B_URL)


def test_xiaohongshu_access_parameter_is_removed_from_issued_share(share_client):
    """The share preserves public identity but never exposes the access token."""
    owner_url = (
        "https://www.xiaohongshu.com/explore/xhsshare01"
        "?xsec_token=access-token-value"
    )
    sibling_url = "https://www.xiaohongshu.com/discovery/item/xhsshare01"
    client, view_token = _share_then_newer_sibling(
        share_client, owner_url, sibling_url
    )
    public_url = "https://www.xiaohongshu.com/explore/xhsshare01"
    _assert_issued_source(client, view_token, public_url, sibling_url)
    for suffix in ("", "?page=summary", "?raw=summary"):
        assert "access-token-value" not in client.get(f"/view/{view_token}{suffix}").text


def test_bilibili_first_page_query_stays_on_issued_share(share_client):
    """The first-page query on the issued address is not dropped."""
    owner_url = "https://www.bilibili.com/video/BV1pageone01?p=1"
    sibling_url = "https://m.bilibili.com/video/BV1pageone01"
    client, view_token = _share_then_newer_sibling(
        share_client, owner_url, sibling_url
    )
    _assert_issued_source(client, view_token, owner_url, sibling_url)


def test_bilibili_part_query_stays_on_issued_share(share_client):
    """A later part's request address is kept, not rebuilt from its media id."""
    owner_url = "https://m.bilibili.com/video/BV1pagetwo02?p=2"
    sibling_url = "https://www.bilibili.com/video/BV1pagetwo02?p=2"
    client, view_token = _share_then_newer_sibling(
        share_client, owner_url, sibling_url
    )
    _assert_issued_source(client, view_token, owner_url, sibling_url)
    assert "BV1pagetwo02_p2" not in client.get(f"/view/{view_token}").text


def test_uncovered_platform_sibling_address_stays_off_issued_share(share_client):
    """A platform without a rebuilt address still does not show the sibling."""
    owner_url = "https://podcasts.apple.com/us/podcast/show/id424242?i=777000111"
    sibling_url = "https://podcasts.apple.com/cn/podcast/show/id424242?i=777000111"
    client, view_token = _share_then_newer_sibling(
        share_client, owner_url, sibling_url
    )
    _assert_issued_source(client, view_token, owner_url, sibling_url)


def test_bilibili_part_suffix_media_keeps_issued_request(share_client):
    """A stored part suffix is not spliced into the public source address."""
    client, _runtime, current_user = share_client
    cache = _runtime.cache_manager
    owner_url = "https://www.bilibili.com/video/BV1suffix01?p=1"
    sibling_url = "https://m.bilibili.com/video/BV1suffix01?p=1"
    owner = cache.create_task(
        url=owner_url,
        platform="bilibili",
        media_id="BV1suffix01_p1",
        submitted_by="account-a",
    )
    _stamp_created_at(cache, owner["task_id"], "2026-01-01 00:00:00")
    _publish_success(cache, owner["task_id"])
    current_user["user_id"] = "account-b"
    sibling = cache.create_task(
        url=sibling_url,
        platform="bilibili",
        media_id="BV1suffix01_p1",
        submitted_by="account-b",
    )
    assert sibling["view_token"] == owner["view_token"]
    _stamp_created_at(cache, sibling["task_id"], "2026-01-02 00:00:00")
    _later_success(cache, sibling["task_id"])
    _assert_issued_source(client, owner["view_token"], owner_url, sibling_url)
    assert "BV1suffix01_p1" not in client.get(f"/view/{owner['view_token']}").text


def test_blank_issued_url_omits_source_instead_of_sibling(share_client):
    """An issued row with no address does not borrow a sibling address."""
    client, _runtime, current_user = share_client
    cache = _runtime.cache_manager
    sibling_url = "https://sibling.example/watch/blanksrc01"
    owner = cache.create_task(
        url="",
        platform="generic",
        media_id="blanksrc01",
        submitted_by="account-a",
    )
    _stamp_created_at(cache, owner["task_id"], "2026-01-01 00:00:00")
    task = cache.get_task_by_id(owner["task_id"])
    published = cache.save_cache(
        platform=task["platform"],
        url=sibling_url,
        media_id=task["media_id"],
        use_speaker_recognition=False,
        transcript_data=TRANSCRIPT_BODY,
        transcript_type="capswriter",
        title=SHARE_TITLE,
        author="Share author",
        description="",
    )
    cache.save_llm_result(
        platform=task["platform"],
        media_id=task["media_id"],
        use_speaker_recognition=False,
        llm_type="calibrated",
        expected_files_loc=published["files_loc"],
        content=TRANSCRIPT_BODY,
    )
    cache.save_llm_result(
        platform=task["platform"],
        media_id=task["media_id"],
        use_speaker_recognition=False,
        llm_type="summary",
        expected_files_loc=published["files_loc"],
        content=SUMMARY_BODY,
    )
    current_user["user_id"] = "account-b"
    sibling = cache.create_task(
        url=sibling_url,
        platform="generic",
        media_id="blanksrc01",
        submitted_by="account-b",
    )
    assert sibling["view_token"] == owner["view_token"]
    _stamp_created_at(cache, sibling["task_id"], "2026-01-02 00:00:00")
    _later_success(cache, sibling["task_id"])

    home = client.get(f"/view/{owner['view_token']}")
    page = client.get(f"/view/{owner['view_token']}?page=summary")
    raw = client.get(f"/view/{owner['view_token']}?raw=summary")
    assert home.status_code == 200
    assert sibling_url not in home.text
    assert sibling_url not in page.text
    assert sibling_url not in raw.text
    assert "Source:" not in raw.text
    assert "x-source-url" not in raw.headers

def test_share_source_survives_issuance_row_retention_cleanup(share_client):
    """Retention may drop the issuing row; the share keeps its own address."""
    client, runtime, _current_user = share_client
    cache = runtime.cache_manager
    owner = cache.create_task(
        url=ACCOUNT_A_URL,
        platform="youtube",
        media_id=MEDIA_ID,
        submitted_by="account-a",
    )
    _stamp_created_at(cache, owner["task_id"], "2026-01-01 00:00:00")
    _publish_success(cache, owner["task_id"])
    _stamp_terminal_at(cache, owner["task_id"], "2026-01-01 00:00:00")

    sibling = cache.create_task(
        url=ACCOUNT_B_URL,
        platform="youtube",
        media_id=MEDIA_ID,
        submitted_by="account-b",
    )
    assert sibling["view_token"] == owner["view_token"]
    _stamp_created_at(cache, sibling["task_id"], "2026-01-02 00:00:00")
    _later_success(cache, sibling["task_id"])

    deleted = cache.cleanup_task_status(
        retention_days=30,
        now=datetime.datetime.now(datetime.timezone.utc),
    )
    assert deleted == 1
    assert cache.get_task_by_id(owner["task_id"]) is None
    assert cache.get_task_by_id(sibling["task_id"]) is not None
    _assert_issued_source(client, owner["view_token"], ACCOUNT_A_URL, ACCOUNT_B_URL)


def test_dedup_reuse_keeps_the_recorded_issued_source(share_client):
    """A later submission reusing the token does not rewrite its source."""
    _client, runtime, _current_user = share_client
    cache = runtime.cache_manager
    owner = cache.create_task(
        url=ACCOUNT_A_URL,
        platform="youtube",
        media_id=MEDIA_ID,
        submitted_by="account-a",
    )
    assert _recorded_issued_source(cache, owner["view_token"]) == ACCOUNT_A_URL

    sibling = cache.create_task(
        url=ACCOUNT_B_URL,
        platform="youtube",
        media_id=MEDIA_ID,
        submitted_by="account-b",
    )
    assert sibling["view_token"] == owner["view_token"]
    assert _recorded_issued_source(cache, owner["view_token"]) == ACCOUNT_A_URL
