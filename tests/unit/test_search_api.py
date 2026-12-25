"""POST /api/search: tenant isolation, body matching, and bounded snippets.

Console output is ASCII English only. Chinese strings below are search fixtures.
"""

import json
import sqlite3
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.cache.artifact_store import (
    CacheGenerationCorruptError,
    CacheGenerationMissingError,
)
from video_transcript_api.errors import StorageReadError
from video_transcript_api.utils.logging.audit_logger import AuditLogger
from video_transcript_api.utils.timeutil.timezone_helper import (
    format_datetime_with_timezone,
    local_date_range_to_utc_bounds,
)

_UNSET = object()

_ITEM_KEYS = {
    "task_id",
    "view_token",
    "title",
    "author",
    "platform",
    "created_at",
    "request_time_display",
    "status",
    "summary_status",
    "calibration_status",
    "matched_in",
    "snippet",
}


class FakeCache:
    def __init__(self):
        self.tasks = {}
        self.by_id = {}
        self.caches = {}
        self.task_calls = []
        self.cache_calls = []

    def get_task_by_id(self, task_id):
        value = self.by_id.get(task_id)
        if isinstance(value, Exception):
            raise value
        return value

    def get_task_by_view_token(self, view_token):
        self.task_calls.append(view_token)
        value = self.tasks.get(view_token)
        if isinstance(value, Exception):
            raise value
        return value

    def get_cache_strict(
        self,
        platform,
        media_id,
        *,
        use_speaker_recognition,
        exact_variant=False,
        include_optional_card=True,
    ):
        self.cache_calls.append({
            "platform": platform,
            "media_id": media_id,
            "use_speaker_recognition": use_speaker_recognition,
            "exact_variant": exact_variant,
            "include_optional_card": include_optional_card,
        })
        value = self.caches.get((platform, media_id, bool(use_speaker_recognition)))
        if isinstance(value, Exception):
            raise value
        return value


def _bind(cache, view_token, task_id, summary="", calibrated="", *,
          platform="youtube", media_id=None, speaker=False):
    media_id = media_id or task_id
    cache.by_id[task_id] = {
        "task_id": task_id,
        "view_token": view_token,
        "platform": platform,
        "media_id": media_id,
        "use_speaker_recognition": 1 if speaker else 0,
    }
    cache.tasks[view_token] = dict(cache.by_id[task_id])
    cache.caches[(platform, media_id, bool(speaker))] = {
        "llm_summary": summary,
        "llm_calibrated": calibrated,
    }


def _long(needle, pad="Z"):
    return f"intro {pad * 500} {needle} {pad * 500} outro"


@pytest.fixture()
def search_env(tmp_path):
    audit = AuditLogger(db_path=str(tmp_path / "audit.db"))
    cache = FakeCache()
    state = {"user": {"user_id": "user-a", "api_key": "sk-user-a"}}

    async def _verify():
        return dict(state["user"])

    from video_transcript_api.api.context import install_api_error_handlers
    from video_transcript_api.api.routes import search as search_routes
    from video_transcript_api.api.services.transcription import verify_token

    app = FastAPI()
    install_api_error_handlers(app)
    app.include_router(search_routes.router)
    app.dependency_overrides[verify_token] = _verify
    with (
        patch("video_transcript_api.api.routes.search.audit_logger", audit),
        patch("video_transcript_api.api.routes.search.get_cache_manager", lambda: cache),
    ):
        yield TestClient(app), audit, cache, state


def _seed(audit, *, task_id, user_id="user-a", view_token=_UNSET, title="Title",
          author="Author", platform="youtube", status="success",
          video_url="https://example.test/watch", request_time="2025-06-15 10:00:00",
          summary_status="generated", calibration_status="full", submitted_by=_UNSET,
          with_log=True, log_user_id=None, endpoint="/api/transcribe"):
    if submitted_by is _UNSET:
        submitted_by = user_id
    token = f"vt-{task_id}" if view_token is _UNSET else view_token
    audit.archive_task_snapshot({
        "task_id": task_id,
        "view_token": token,
        "platform": platform,
        "title": title,
        "author": author,
        "status": status,
        "submitted_by": submitted_by,
        "summary_status": summary_status,
        "calibration_status": calibration_status,
        "created_at": request_time,
        "completed_at": request_time,
    })
    if with_log:
        conn = sqlite3.connect(audit.db_path)
        try:
            conn.execute(
                "INSERT INTO api_audit_logs "
                "(api_key_masked, user_id, endpoint, video_url, task_id, request_time, status_code) "
                "VALUES (?, ?, ?, ?, ?, ?, 202)",
                ("mask", log_user_id if log_user_id is not None else user_id,
                 endpoint, video_url, task_id, request_time),
            )
            conn.commit()
        finally:
            conn.close()
    return token


def _snapshot_rows(audit):
    conn = sqlite3.connect(audit.db_path)
    try:
        return conn.execute(
            "SELECT task_id, view_token, title, author, platform, status, "
            "submitted_by, content_expired FROM task_audit_snapshots ORDER BY task_id"
        ).fetchall()
    finally:
        conn.close()


def _data(resp):
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] == 200
    assert body["message"] == "搜索成功"
    return body["data"]


def test_cross_tenant_title_and_body_stay_hidden(search_env):
    """User A cannot see user B's title or transcript body."""
    client, audit, cache, state = search_env
    token_b = _seed(
        audit, task_id="task-b", user_id="user-b", title="Secret Title B",
        video_url="https://example.test/secret-b",
    )
    _bind(
        cache, token_b, "task-b",
        summary=_long("SECRET_B_BODY"),
        calibrated=_long("SECRET_B_CAL"),
    )
    token_a = _seed(audit, task_id="task-a", title="Public Title A")
    _bind(cache, token_a, "task-a", summary="user A notes about other topics")

    for query in ("Secret Title B", "SECRET_B_BODY", "SECRET_B_CAL", "secret-b"):
        data = _data(client.post("/api/search", json={"q": query}))
        assert data["items"] == []
        assert data["total"] == 0
        rendered = json.dumps(data["items"], ensure_ascii=False)
        assert "SECRET_B_BODY" not in rendered
        assert "SECRET_B_CAL" not in rendered
        assert "Secret Title B" not in rendered
    assert token_b not in cache.task_calls

    state["user"] = {"user_id": "user-b", "api_key": "sk-user-b"}
    found = _data(client.post("/api/search", json={"q": "SECRET_B_BODY"}))
    assert [item["task_id"] for item in found["items"]] == ["task-b"]


def test_missing_user_id_is_fail_closed(search_env):
    client, audit, cache, state = search_env
    _seed(audit, task_id="task-a", title="Visible")
    for user in ({"api_key": "sk"}, {"user_id": "", "api_key": "sk"},
                 {"user_id": None, "api_key": "sk"}, {"user_id": 12, "api_key": "sk"}):
        state["user"] = user
        resp = client.post("/api/search", json={"q": "Visible"})
        assert resp.status_code == 401
        assert resp.json()["error_code"] == "caller_identity_missing"
    assert cache.task_calls == []


def test_local_upload_is_not_exposed_even_to_owner(search_env):
    client, audit, cache, _state = search_env
    token = _seed(
        audit, task_id="upload-1", platform="local_upload", title="Local Secret Tape",
    )
    _bind(cache, token, "upload-1", summary=_long("LOCAL_UPLOAD_BODY"), platform="local_upload")
    _seed(audit, task_id="url-1", title="Ordinary URL")

    data = _data(client.post("/api/search", json={"q": "Local Secret"}))
    assert data["items"] == []
    body = _data(client.post("/api/search", json={"q": "LOCAL_UPLOAD_BODY", "scope": "summary"}))
    assert body["items"] == []
    assert body["coverage"]["excluded_sources"] == ["local_upload"]
    assert token not in cache.task_calls
    owned = _data(client.post("/api/search", json={"q": "Ordinary", "platform": "local_upload"}))
    assert owned["items"] == []


def test_chinese_short_words_and_casefold_match_each_scope(search_env):
    client, audit, cache, _state = search_env
    token = _seed(audit, task_id="task-zh", title="Weekly Notes", author="Host")
    _bind(
        cache, token, "task-zh",
        summary="本周重点是算力调度，用来降本。",
        calibrated="The GPU cluster cut the bill.",
    )

    summary_hit = _data(client.post("/api/search", json={"q": "算力", "scope": "summary"}))
    assert summary_hit["items"][0]["matched_in"] == ["summary"]
    assert summary_hit["items"][0]["task_id"] == "task-zh"
    cost_hit = _data(client.post("/api/search", json={"q": "降本", "scope": "summary"}))
    assert cost_hit["total"] == 1
    assert _data(client.post("/api/search", json={"q": "算力", "scope": "calibrated"}))["total"] == 0
    assert _data(client.post("/api/search", json={"q": "算力", "scope": "meta"}))["total"] == 0

    calibrated = _data(client.post("/api/search", json={"q": "gpu", "scope": "calibrated"}))
    assert calibrated["items"][0]["matched_in"] == ["calibrated"]
    upper = _data(client.post("/api/search", json={"q": "GPU", "scope": "calibrated"}))
    assert upper["total"] == 1

    _seed(audit, task_id="task-meta", title="Hello World", author="OpenAI",
          video_url="https://example.test/watch?v=AbC123")
    assert _data(client.post("/api/search", json={"q": "hello", "scope": "meta"}))["items"][0]["matched_in"] == ["title"]
    assert _data(client.post("/api/search", json={"q": "openai", "scope": "meta"}))["items"][0]["matched_in"] == ["author"]
    url_hit = _data(client.post("/api/search", json={"q": "abc123", "scope": "meta"}))
    assert url_hit["items"][0]["matched_in"] == ["url"]
    assert url_hit["items"][0]["task_id"] == "task-meta"


def test_scope_does_not_match_fields_outside_its_set(search_env):
    client, audit, cache, _state = search_env
    token = _seed(audit, task_id="task-scope", title="算力讲座")
    _bind(cache, token, "task-scope", summary="没有目标词", calibrated="全文也没有")
    assert _data(client.post("/api/search", json={"q": "算力", "scope": "summary"}))["total"] == 0
    calls_before_meta = len(cache.cache_calls)
    assert _data(client.post("/api/search", json={"q": "算力", "scope": "meta"}))["total"] == 1
    assert len(cache.cache_calls) == calls_before_meta

    token_body = _seed(audit, task_id="task-body", title="无关标题")
    _bind(cache, token_body, "task-body", summary="这里讨论算力", calibrated="plain text")
    summary = _data(client.post("/api/search", json={"q": "算力", "scope": "summary"}))
    assert [item["task_id"] for item in summary["items"]] == ["task-body"]
    default = _data(client.post("/api/search", json={"q": "算力"}))
    assert default["coverage"]["scope"] == "all"
    by_id = {item["task_id"]: item for item in default["items"]}
    assert by_id["task-body"]["matched_in"] == ["summary"]
    assert by_id["task-scope"]["matched_in"] == ["title"]


def test_filters_pagination_and_duplicate_audit_rows(search_env):
    client, audit, cache, _state = search_env
    for task_id, platform, author, when in (
        ("t-yt-a", "youtube", "Alice", "2025-06-02 00:00:00"),
        ("t-yt-b", "youtube", "Bob", "2025-06-03 00:00:00"),
        ("t-bi-a", "bilibili", "Alice", "2025-06-04 00:00:00"),
        ("t-old", "youtube", "Alice", "2020-01-01 00:00:00"),
        ("t-ch", "youtube", "Charlie", "2025-06-05 00:00:00"),
    ):
        token = _seed(
            audit, task_id=task_id, platform=platform, author=author,
            title=f"shared {task_id}", request_time=when,
            video_url=f"https://example.test/{task_id}",
        )
        _bind(cache, token, task_id, summary="shared body")
    _seed(
        audit, task_id="t-dup", title="shared duplicate", author="Alice",
        platform="youtube", request_time="2025-06-10 00:00:00",
        video_url="https://example.test/first",
    )
    conn = sqlite3.connect(audit.db_path)
    try:
        conn.execute(
            "INSERT INTO api_audit_logs "
            "(api_key_masked, user_id, endpoint, video_url, task_id, request_time, status_code) "
            "VALUES ('mask', 'user-a', '/api/transcribe', ?, 't-dup', '2025-06-11 00:00:00', 202)",
            ("https://example.test/second",),
        )
        conn.commit()
    finally:
        conn.close()

    youtube = _data(client.post("/api/search", json={"q": "shared", "platform": "youtube", "scope": "meta"}))
    assert {item["task_id"] for item in youtube["items"]} == {"t-yt-a", "t-yt-b", "t-old", "t-dup", "t-ch"}
    authors = _data(client.post(
        "/api/search",
        json={"q": "shared", "author": "Alice, Bob", "scope": "meta"},
    ))
    assert {item["task_id"] for item in authors["items"]} == {
        "t-yt-a", "t-yt-b", "t-old", "t-dup", "t-bi-a",
    }
    assert "t-ch" not in {item["task_id"] for item in authors["items"]}
    only_bob = _data(client.post("/api/search", json={"q": "shared", "author": "Bob", "scope": "meta"}))
    assert [item["task_id"] for item in only_bob["items"]] == ["t-yt-b"]

    start, end = local_date_range_to_utc_bounds("2025-06-01", "2025-06-30")
    dated = _data(client.post("/api/search", json={
        "q": "shared", "start_date": "2025-06-01", "end_date": "2025-06-30", "scope": "meta",
    }))
    assert "t-old" not in {item["task_id"] for item in dated["items"]}
    assert "t-yt-a" in {item["task_id"] for item in dated["items"]}
    assert start and end

    page = _data(client.post("/api/search", json={"q": "shared", "scope": "meta", "limit": 2, "offset": 0}))
    assert page["total"] == 6
    assert len(page["items"]) == 2
    assert page["has_more"] is True
    assert page["limit"] == 2 and page["offset"] == 0
    tail = _data(client.post("/api/search", json={"q": "shared", "scope": "meta", "limit": 2, "offset": 4}))
    assert len(tail["items"]) == 2
    assert tail["has_more"] is False
    assert [item["task_id"] for item in page["items"]] == ["t-dup", "t-ch"]

    dup = _data(client.post("/api/search", json={"q": "duplicate", "scope": "meta"}))
    assert dup["total"] == 1
    assert dup["coverage"]["total_candidates"] >= 1


def test_snippet_is_bounded_and_prefers_summary(search_env):
    client, audit, cache, _state = search_env
    summary = _long("算力", pad="Z")
    calibrated = _long("CAL_ONLY_MARKER", pad="Q")
    token = _seed(audit, task_id="task-snip", title="算力")
    _bind(cache, token, "task-snip", summary=summary, calibrated=calibrated)

    data = _data(client.post("/api/search", json={"q": "算力"}))
    item = data["items"][0]
    assert set(item) == _ITEM_KEYS
    assert item["matched_in"] == ["title", "summary"]
    assert len(item["snippet"]) <= 166
    assert "算力" in item["snippet"]
    assert "Z" in item["snippet"]
    assert "\n" not in item["snippet"]
    assert summary not in client.post("/api/search", json={"q": "算力"}).text
    assert calibrated not in client.post("/api/search", json={"q": "算力"}).text
    assert "llm_summary" not in data["items"][0]
    cal = _data(client.post("/api/search", json={"q": "cal_only_marker", "scope": "calibrated"}))
    assert "CAL_ONLY_MARKER" in cal["items"][0]["snippet"]
    assert len(cal["items"][0]["snippet"]) <= 166
    assert calibrated not in str(cal)
    assert item["request_time_display"] == format_datetime_with_timezone("2025-06-15 10:00:00")
    assert item["created_at"] == "2025-06-15 10:00:00"


def test_newline_in_body_is_collapsed_in_snippet(search_env):
    client, audit, cache, _state = search_env
    token = _seed(audit, task_id="task-nl", title="notes")
    _bind(cache, token, "task-nl", summary="alpha\n\n算力\n\nbeta")
    item = _data(client.post("/api/search", json={"q": "算力", "scope": "summary"}))["items"][0]
    assert item["snippet"] == "alpha 算力 beta"
    assert "\n" not in item["snippet"]


def test_bad_cache_does_not_abort_or_delete_rows(search_env, monkeypatch):
    client, audit, cache, _state = search_env
    warnings = []

    class _Logger:
        def warning(self, message, *args, **kwargs):
            warnings.append((message, args))

        def error(self, *args, **kwargs):
            return None

    from video_transcript_api.api.services import search as search_service
    monkeypatch.setattr(search_service, "logger", _Logger())

    good = _seed(audit, task_id="task-good", title="good title")
    _bind(
        cache, good, "task-good",
        summary="good 算力 notes", calibrated="good calibrated notes",
    )
    missing_token = _seed(audit, task_id="task-missing", title="missing title")
    cache.tasks[missing_token] = None
    foreign_token = _seed(audit, task_id="task-foreign", title="foreign title")
    _bind(
        cache, foreign_token, "task-foreign",
        summary=_long("FOREIGN_LEAK"), calibrated="foreign calibrated notes",
    )
    mismatch = _seed(audit, task_id="task-mismatch", title="mismatch title")
    cache.by_id["task-mismatch"] = dict(cache.by_id["task-foreign"])
    cache.tasks[mismatch] = None
    cache.caches[("youtube", "foreign", False)] = {"llm_summary": _long("FOREIGN_LEAK")}
    expired = _seed(audit, task_id="task-expired", title="expired title")
    conn = sqlite3.connect(audit.db_path)
    try:
        conn.execute(
            "UPDATE task_audit_snapshots SET content_expired=1 WHERE task_id='task-expired'"
        )
        conn.commit()
    finally:
        conn.close()
    unreadable = _seed(audit, task_id="task-bad", title="bad title")
    _bind(cache, unreadable, "task-bad", summary="bad 算力")
    cache.caches[("youtube", "task-bad", False)] = CacheGenerationCorruptError("bad utf-8")
    gone = _seed(audit, task_id="task-gone", title="gone title")
    _bind(cache, gone, "task-gone")
    cache.caches[("youtube", "task-gone", False)] = CacheGenerationMissingError(retryable=True)
    empty = _seed(audit, task_id="task-empty", title="empty title")
    _bind(cache, empty, "task-empty")
    cache.caches[("youtube", "task-empty", False)] = None
    read_fail = _seed(audit, task_id="task-read", title="read title")
    cache.by_id["task-read"] = StorageReadError(retryable=True)

    before = _snapshot_rows(audit)
    data = _data(client.post("/api/search", json={"q": "算力"}))
    assert _snapshot_rows(audit) == before
    assert [item["task_id"] for item in data["items"]] == ["task-good"]
    assert "FOREIGN_LEAK" not in str(data)
    assert data["coverage"]["unreadable_tasks"] == 3
    assert data["coverage"]["missing_content_tasks"] == 4
    assert any("task-bad" in str(args) for _msg, args in warnings)
    assert all(call["media_id"] != "foreign" for call in cache.cache_calls)
    assert all(call["exact_variant"] is True and call["include_optional_card"] is False
               for call in cache.cache_calls)


def test_speaker_variant_is_read_exactly(search_env):
    client, audit, cache, _state = search_env
    token = _seed(audit, task_id="task-spk", title="talk")
    _bind(cache, token, "task-spk", summary="speaker 算力", speaker=True)
    data = _data(client.post("/api/search", json={"q": "算力", "scope": "summary"}))
    assert data["total"] == 1
    assert cache.cache_calls[-1]["use_speaker_recognition"] is True
    assert cache.cache_calls[-1]["exact_variant"] is True


def test_scan_window_truncates_older_tasks(search_env, monkeypatch):
    from video_transcript_api.api.services import search as search_service
    monkeypatch.setattr(search_service, "MAX_SCAN_TASKS", 2)
    client, audit, cache, _state = search_env
    old = _seed(audit, task_id="task-old", title="old common", request_time="2024-01-01 00:00:00")
    _bind(cache, old, "task-old", summary=_long("OLDTOKEN"))
    mid = _seed(audit, task_id="task-mid", title="mid common", request_time="2025-01-01 00:00:00")
    _bind(cache, mid, "task-mid", summary="mid common body")
    new = _seed(audit, task_id="task-new", title="new common", request_time="2026-01-01 00:00:00")
    _bind(cache, new, "task-new", summary="new common body")

    data = _data(client.post("/api/search", json={"q": "common", "scope": "all"}))
    assert [item["task_id"] for item in data["items"]] == ["task-new", "task-mid"]
    assert data["coverage"]["truncated"] is True
    assert data["coverage"]["total_candidates"] == 3
    assert data["coverage"]["scanned_tasks"] == 2
    assert old not in cache.task_calls
    hidden = _data(client.post("/api/search", json={"q": "OLDTOKEN", "scope": "summary"}))
    assert hidden["items"] == []
    assert hidden["coverage"]["truncated"] is True


def test_blank_query_invalid_date_and_audit_db_failure(search_env, monkeypatch):
    client, _audit, _cache, _state = search_env
    blank = client.post("/api/search", json={"q": "   "})
    assert blank.status_code == 400
    assert blank.json()["error_code"] == "invalid_search_query"
    empty = client.post("/api/search", json={"q": ""})
    assert empty.status_code == 422
    assert "error_code" not in empty.json()
    bad_date = client.post("/api/search", json={"q": "x", "start_date": "2025/01/01"})
    assert bad_date.status_code == 422
    too_big = client.post("/api/search", json={"q": "x", "limit": 101})
    assert too_big.status_code == 422
    bad_scope = client.post("/api/search", json={"q": "x", "scope": "transcript"})
    assert bad_scope.status_code == 422

    from video_transcript_api.api.services import search as search_service

    def _boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("audit db unavailable")

    monkeypatch.setattr(search_service.sqlite3, "connect", _boom)
    failed = client.post("/api/search", json={"q": "x"})
    assert failed.status_code == 503
    assert failed.json()["error_code"] == "search_unavailable"
    assert "items" not in failed.json()


def test_failed_null_token_and_polling_do_not_match(search_env):
    client, audit, cache, state = search_env
    _seed(audit, task_id="task-failed", title="failed 算力", status="failed")
    _seed(audit, task_id="task-null", title="null 算力", view_token=None, with_log=False)
    token = _seed(audit, task_id="task-owned", title="owned 算力", user_id="user-a")
    _bind(cache, token, "task-owned", summary="owned body")
    conn = sqlite3.connect(audit.db_path)
    try:
        conn.execute(
            "INSERT INTO api_audit_logs "
            "(api_key_masked, user_id, endpoint, video_url, task_id, request_time, status_code) "
            "VALUES ('mask', 'user-b', '/api/task/task-owned', '', 'task-owned', "
            "'2025-06-16 00:00:00', 200)"
        )
        conn.commit()
    finally:
        conn.close()

    state["user"] = {"user_id": "user-b", "api_key": "sk-user-b"}
    assert _data(client.post("/api/search", json={"q": "算力"}))["items"] == []

    state["user"] = {"user_id": "user-a", "api_key": "sk-user-a"}
    owned = _data(client.post("/api/search", json={"q": "算力", "scope": "meta"}))
    assert [item["task_id"] for item in owned["items"]] == ["task-owned"]

    legacy = _seed(
        audit, task_id="task-legacy", title="legacy 算力", submitted_by=None,
        log_user_id="user-a",
    )
    _bind(cache, legacy, "task-legacy", summary="legacy body")
    legacy_hit = _data(client.post("/api/search", json={"q": "legacy", "scope": "meta"}))
    assert [item["task_id"] for item in legacy_hit["items"]] == ["task-legacy"]
    state["user"] = {"user_id": "user-b", "api_key": "sk-user-b"}
    assert _data(client.post("/api/search", json={"q": "legacy"}))["items"] == []


def test_meta_hit_survives_unreadable_body(search_env):
    client, audit, cache, _state = search_env
    token = _seed(audit, task_id="task-meta-bad", title="Visible 算力")
    _bind(cache, token, "task-meta-bad")
    cache.caches[("youtube", "task-meta-bad", False)] = StorageReadError(retryable=False)
    data = _data(client.post("/api/search", json={"q": "算力", "scope": "all"}))
    assert data["items"][0]["matched_in"] == ["title"]
    assert data["items"][0]["snippet"] == "Visible 算力"
    assert data["coverage"]["unreadable_tasks"] == 1


def _cache_with(cache, task_id, **extra):
    """Bind a task and replace its cache payload with ``extra`` keys."""
    cache.by_id[task_id] = {
        "task_id": task_id,
        "view_token": f"vt-{task_id}",
        "platform": "youtube",
        "media_id": task_id,
        "use_speaker_recognition": 0,
    }
    cache.tasks[f"vt-{task_id}"] = dict(cache.by_id[task_id])
    cache.caches[("youtube", task_id, False)] = extra
    return cache.caches[("youtube", task_id, False)]


def test_structured_calibration_is_searched_like_the_view_export(search_env):
    """scope=calibrated finds the structured dialogs the raw view export returns."""
    from video_transcript_api.api.services.view_token_resolver import ViewTokenResolver

    client, audit, cache, _state = search_env
    _seed(audit, task_id="task-struct", title="plain title")
    structured = _cache_with(cache, "task-struct", **{
        "llm_processed": {
            "mode": "speaker_aware",
            "dialogs": [
                {"speaker": "Host", "text": "Welcome to the show."},
                {"speaker": "Guest", "text": "structured calibration mentions GPU here"},
            ],
        },
    })

    data = _data(client.post("/api/search", json={"q": "gpu", "scope": "calibrated"}))
    assert [item["task_id"] for item in data["items"]] == ["task-struct"]
    assert data["items"][0]["matched_in"] == ["calibrated"]
    assert "GPU" in data["items"][0]["snippet"]
    assert data["coverage"]["missing_content_tasks"] == 0
    expected = ViewTokenResolver(cache)._select_transcript_source(structured)
    assert expected[0] == "structured"
    assert data["items"][0]["snippet"] in " ".join(expected[1].split())

    stale = _seed(audit, task_id="task-stale", title="stale title")
    _bind(cache, stale, "task-stale", calibrated="fresh round talks about GPUs")
    cache.caches[("youtube", "task-stale", False)].update({
        "llm_status": {"calibration_generation": "gen-new"},
        "llm_processed": {
            "calibration_generation": "gen-old",
            "dialogs": [{"speaker": "A", "text": "STALE_STRUCT_MARKER"}],
        },
    })
    stale_data = _data(
        client.post("/api/search", json={"q": "stale_struct_marker", "scope": "calibrated"}),
    )
    assert stale_data["items"] == []
    fresh = _data(client.post("/api/search", json={"q": "gpus", "scope": "calibrated"}))
    assert [item["task_id"] for item in fresh["items"]] == ["task-stale"]
    assert ViewTokenResolver(cache)._select_transcript_source(
        cache.caches[("youtube", "task-stale", False)]
    )[0] == "calibrated"


def test_invalid_summary_is_not_searched(search_env):
    """Leftover summary files of failed / non-generated summaries stay hidden."""
    client, audit, cache, _state = search_env
    _seed(audit, task_id="task-sfailed", title="failed summary")
    _cache_with(cache, "task-sfailed", llm_summary=_long("STALE_FAILED_SUMMARY"))
    cache.by_id["task-sfailed"]["summary_status"] = "failed"

    _seed(audit, task_id="task-sstatus", title="status summary")
    _cache_with(cache, "task-sstatus", **{
        "llm_summary": _long("STALE_STATUS_SUMMARY"),
        "llm_status": {"summary_status": "failed"},
    })

    _seed(audit, task_id="task-sok", title="ok summary")
    _cache_with(cache, "task-sok", llm_summary=_long("LIVE_SUMMARY"))

    for query in ("STALE_FAILED_SUMMARY", "STALE_STATUS_SUMMARY"):
        for scope, expected_missing in (("summary", 2), ("all", 3)):
            data = _data(client.post("/api/search", json={"q": query, "scope": scope}))
            assert data["items"] == []
            # scope=all also counts task-sok: it has a summary but no calibrated body.
            assert data["coverage"]["missing_content_tasks"] == expected_missing
    live = _data(client.post("/api/search", json={"q": "LIVE_SUMMARY", "scope": "summary"}))
    assert [item["task_id"] for item in live["items"]] == ["task-sok"]


def test_missing_content_counts_follow_the_requested_scope(search_env):
    client, audit, cache, _state = search_env
    for task_id in ("task-none", "task-sum", "task-cal", "task-both"):
        _seed(audit, task_id=task_id, title=f"title {task_id}")
    _cache_with(cache, "task-none", llm_summary="")
    _cache_with(cache, "task-sum", llm_summary="only a summary")
    _cache_with(cache, "task-cal", llm_calibrated="only calibrated text")
    _cache_with(cache, "task-both", llm_summary="both", llm_calibrated="both")

    def coverage(scope):
        return _data(client.post("/api/search", json={"q": "no-such-token", "scope": scope}))["coverage"]

    assert coverage("summary")["missing_content_tasks"] == 2
    assert coverage("calibrated")["missing_content_tasks"] == 2
    # none, summary-only, and calibrated-only each miss one requested body.
    assert coverage("all")["missing_content_tasks"] == 3
    assert coverage("summary")["scanned_tasks"] == 4
    assert coverage("meta")["missing_content_tasks"] == 0


def test_snippet_uses_the_matched_whitespace_collapsed_text(search_env):
    client, audit, cache, _state = search_env
    body = "intro\n\n" + "x" * 200 + "  The   GPU\n  cluster cut the bill.  " + "y" * 200
    token = _seed(audit, task_id="task-ws", title="ws title")
    _bind(cache, token, "task-ws", summary=body)

    for query in ("the   gpu cluster", "THE gpu\ncluster"):
        data = _data(client.post("/api/search", json={"q": query, "scope": "summary"}))
        item = data["items"][0]
        assert "GPU cluster" in item["snippet"]
        assert len(item["snippet"]) <= 166
        assert "\n" not in item["snippet"]
        assert "x" * 150 not in item["snippet"]
        assert "y" * 150 not in item["snippet"]
    assert _data(client.post("/api/search", json={"q": "gpu   cluster", "scope": "summary"}))["total"] == 1


def test_shared_view_token_history_tasks_are_all_searched(search_env):
    """Re-submits share one view_token; each owned task_id is searched."""
    client, audit, cache, _state = search_env
    shared = _seed(audit, task_id="task-resub-1", view_token="vt-shared",
                   title="first submit", request_time="2025-01-01 00:00:00")
    cache.by_id["task-resub-1"] = {
        "task_id": "task-resub-1", "view_token": shared,
        "platform": "youtube", "media_id": "media-1", "use_speaker_recognition": 0,
    }
    cache.caches[("youtube", "media-1", False)] = {
        "llm_summary": "first run OLDERUN_TOKEN", "llm_calibrated": "first body",
    }
    _seed(audit, task_id="task-resub-2", view_token=shared,
          title="second submit", request_time="2025-02-01 00:00:00")
    cache.by_id["task-resub-2"] = {
        "task_id": "task-resub-2", "view_token": shared,
        "platform": "youtube", "media_id": "media-2", "use_speaker_recognition": 0,
    }
    cache.caches[("youtube", "media-2", False)] = {
        "llm_summary": "second run NEWERRUN_TOKEN", "llm_calibrated": "second body",
    }
    # get_task_by_view_token only knows the newest task for the shared token.
    cache.tasks[shared] = dict(cache.by_id["task-resub-2"])

    data = _data(client.post("/api/search", json={"q": "run", "scope": "summary"}))
    assert [item["task_id"] for item in data["items"]] == ["task-resub-2", "task-resub-1"]
    assert data["coverage"]["missing_content_tasks"] == 0
    assert {call["media_id"] for call in cache.cache_calls} == {"media-1", "media-2"}


def test_count_and_scan_read_one_audit_snapshot(search_env, monkeypatch):
    """A row archived between COUNT and SELECT stays out of both numbers."""
    client, audit, cache, _state = search_env
    _seed(audit, task_id="task-base", title="stable common")
    real_connect = sqlite3.connect
    armed = {"live": True}

    class _Cursor:
        def __init__(self, cursor):
            self._cursor = cursor

        def execute(self, sql, params=()):
            self._cursor.execute(sql, params)
            if "COUNT(*)" in sql and armed["live"]:
                armed["live"] = False
                _seed(audit, task_id="task-late", title="late common",
                      request_time="2027-01-01 00:00:00")

        def fetchone(self):
            return self._cursor.fetchone()

        def fetchall(self):
            return self._cursor.fetchall()

    class _Conn:
        def __init__(self, conn):
            self._conn = conn
            self.statements = []

        def execute(self, sql, params=()):
            self.statements.append(sql)
            return self._conn.execute(sql, params)

        def cursor(self):
            return _Cursor(self._conn.cursor())

        def rollback(self):
            self._conn.rollback()

        def close(self):
            self._conn.close()

    seen = []

    def _connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        if armed["live"]:
            wrapper = _Conn(conn)
            seen.append(wrapper)
            return wrapper
        return conn

    from video_transcript_api.api.services import search as search_service
    monkeypatch.setattr(search_service.sqlite3, "connect", _connect)

    data = _data(client.post("/api/search", json={"q": "common", "scope": "meta"}))
    assert armed["live"] is False
    assert seen[0].statements[2] == "BEGIN"
    assert [item["task_id"] for item in data["items"]] == ["task-base"]
    assert data["coverage"]["total_candidates"] == 1
    assert data["coverage"]["scanned_tasks"] == 1
    assert _data(client.post("/api/search", json={"q": "common", "scope": "meta"}))["total"] == 2


def test_get_query_string_is_not_a_search(search_env):
    """Search terms stay out of the URL. GET is not the search endpoint."""
    client, audit, cache, _state = search_env
    token = _seed(audit, task_id="task-post", title="Visible 算力")
    _bind(cache, token, "task-post", summary="body 算力", calibrated="body 算力")
    rejected = client.get("/api/search", params={"q": "算力"})
    assert rejected.status_code == 405
    assert rejected.json().get("error_code") != "caller_identity_missing"
    posted = _data(client.post("/api/search", json={"q": "算力"}))
    assert [item["task_id"] for item in posted["items"]] == ["task-post"]


def test_scope_all_counts_summary_without_calibrated(search_env):
    """scope=all counts a task once when only the summary body is present."""
    client, audit, cache, _state = search_env
    _seed(audit, task_id="task-sum-only", title="sum only")
    _cache_with(cache, "task-sum-only", llm_summary="only a summary")
    data = _data(client.post("/api/search", json={"q": "no-such-token", "scope": "all"}))
    assert data["items"] == []
    assert data["coverage"]["missing_content_tasks"] == 1
    assert data["coverage"]["scanned_tasks"] == 1


def test_casefold_expansion_keeps_the_snippet_on_the_hit(search_env):
    """Characters that grow under casefold (ss from ß) must not shift the window."""
    client, audit, cache, _state = search_env
    # 100 eszetts become 200 folded chars. Slicing the original text with that
    # folded offset lands past "GPU cluster".
    summary = ("ß" * 100) + " GPU cluster cut the bill " + ("n" * 200)
    token = _seed(audit, task_id="task-fold", title="fold title")
    _bind(cache, token, "task-fold", summary=summary, calibrated="calibrated filler")
    item = _data(client.post("/api/search", json={"q": "gpu", "scope": "summary"}))["items"][0]
    assert "GPU cluster" in item["snippet"]
    assert len(item["snippet"]) <= 166
    assert summary not in item["snippet"]
    assert "n" * 150 not in item["snippet"]


def test_snippet_window_keeps_short_bodies_and_truncates_long_ones(search_env):
    """Bodies of at most 160 characters stay whole; longer bodies are windows."""
    client, audit, cache, _state = search_env
    short = ("a" * 79) + "算力" + ("b" * 79)
    longer = ("a" * 80) + "算力" + ("b" * 79)
    assert len(short) == 160
    assert len(longer) == 161
    short_token = _seed(
        audit, task_id="task-short", title="short title",
        request_time="2026-01-01 00:00:00",
    )
    _bind(cache, short_token, "task-short", summary=short, calibrated="short calibrated")
    long_token = _seed(
        audit, task_id="task-long", title="long title",
        request_time="2026-02-01 00:00:00",
    )
    _bind(cache, long_token, "task-long", summary=longer, calibrated="long calibrated")

    data = _data(client.post("/api/search", json={"q": "算力", "scope": "summary"}))
    by_id = {item["task_id"]: item for item in data["items"]}
    assert by_id["task-short"]["snippet"] == short
    assert "..." not in by_id["task-short"]["snippet"]
    long_snippet = by_id["task-long"]["snippet"]
    assert long_snippet != longer
    assert longer not in long_snippet
    assert "算力" in long_snippet
    assert len(long_snippet) <= 166
    assert long_snippet.startswith("...") or long_snippet.endswith("...")


def test_metadata_decode_error_is_unreadable_and_scan_continues(search_env):
    """ValueError and JSONDecodeError on one task row do not abort the scan."""
    client, audit, cache, _state = search_env
    _seed(
        audit, task_id="task-decode", title="broken json",
        request_time="2026-02-01 00:00:00",
    )
    good = _seed(
        audit, task_id="task-healthy", title="healthy title",
        request_time="2026-03-01 00:00:00",
    )
    _bind(
        cache, good, "task-healthy",
        summary="visible 算力 notes", calibrated="visible calibrated",
    )
    errors = (
        ValueError("bad notify_targets"),
        json.JSONDecodeError("bad json", "{", 0),
    )
    for exc in errors:
        cache.by_id["task-decode"] = exc
        data = _data(client.post("/api/search", json={"q": "算力", "scope": "summary"}))
        assert [item["task_id"] for item in data["items"]] == ["task-healthy"]
        assert data["coverage"]["unreadable_tasks"] == 1
        assert data["coverage"]["missing_content_tasks"] == 0


def test_task_metadata_read_error_does_not_abort_the_scan(search_env):
    """One cache.db OperationalError is unreadable; other owned tasks still hit."""
    client, audit, cache, _state = search_env
    _seed(
        audit, task_id="task-meta-err", title="broken row",
        request_time="2026-02-01 00:00:00",
    )
    cache.by_id["task-meta-err"] = sqlite3.OperationalError("cache db locked")
    good = _seed(
        audit, task_id="task-ok", title="ok title",
        request_time="2026-03-01 00:00:00",
    )
    _bind(cache, good, "task-ok", summary="visible 算力 notes", calibrated="visible calibrated")
    data = _data(client.post("/api/search", json={"q": "算力", "scope": "summary"}))
    assert [item["task_id"] for item in data["items"]] == ["task-ok"]
    assert data["coverage"]["unreadable_tasks"] == 1
    assert data["coverage"]["missing_content_tasks"] == 0
