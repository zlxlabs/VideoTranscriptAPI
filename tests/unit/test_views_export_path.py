"""Unit tests for the export-file-path resolution helper in views.

All console output must be in English only (no emoji, no Chinese).
"""

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api.routes.views import (
    generate_download_filename,
    handle_page_export,
    handle_raw_export,
    resolve_export_file_path,
)
from video_transcript_api.api.routes import audit, views
from video_transcript_api.api.services.view_token_resolver import ViewTokenResolver
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.transcriber import FunASRSpeakerClient
from video_transcript_api.utils.llm_status import SummaryStatus
from video_transcript_api.utils.logging.audit_logger import AuditLogger


def _content_view_data(tmp_path, status):
    return {
        "status": status,
        "artifact_snapshot": {"llm_calibrated": "calibrated transcript body"},
        "cache_dir": str(tmp_path),
        "title": "Demo",
        "platform": "youtube",
        "url": "https://example.com/demo",
        "view_token": "view-interrupted",
    }


class TestResolveExportFilePath:
    def test_calibrated(self, tmp_path):
        p = resolve_export_file_path(str(tmp_path), "calibrated")
        assert p == tmp_path / "llm_calibrated.txt"

    def test_summary(self, tmp_path):
        p = resolve_export_file_path(str(tmp_path), "summary")
        assert p == tmp_path / "llm_summary.txt"

    def test_notes(self, tmp_path):
        p = resolve_export_file_path(str(tmp_path), "notes")
        assert p == tmp_path / "llm_notes.txt"

    def test_transcript_prefers_funasr_when_present(self, tmp_path):
        (tmp_path / "transcript_funasr.json").write_text("{}", encoding="utf-8")
        p = resolve_export_file_path(str(tmp_path), "transcript")
        assert p == tmp_path / "transcript_funasr.json"

    def test_transcript_falls_back_to_capswriter(self, tmp_path):
        # No funasr file present -> capswriter path (even if it doesn't exist yet).
        p = resolve_export_file_path(str(tmp_path), "transcript")
        assert p == tmp_path / "transcript_capswriter.txt"

    def test_unsupported_returns_none(self, tmp_path):
        assert resolve_export_file_path(str(tmp_path), "bogus") is None


def test_raw_notes_export_includes_notes_metadata(tmp_path):
    (tmp_path / "llm_notes.txt").write_text(
        "## Chapter\n- Detailed note.",
        encoding="utf-8",
    )
    response = handle_raw_export(
        {
            "status": "success",
            "cache_dir": str(tmp_path),
            "title": "Demo",
            "platform": "youtube",
            "url": "https://example.com/demo",
            "view_token": "view-notes",
            "artifact_snapshot": {"llm_notes": "## Chapter\n- Detailed note."},
            "notes_state": "generated",
        },
        "notes",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "Type: 详细笔记" in body
    assert "## Chapter" in body
    assert response.headers["x-content-type"] == "notes"


def test_notes_download_filename_uses_notes_label():
    assert (
        generate_download_filename("Demo", "youtube", "notes")
        == "Demo-详细笔记-YouTube.txt"
    )


def test_page_notes_export_renders_notes_content(tmp_path):
    (tmp_path / "llm_notes.txt").write_text(
        "## Chapter\n- Detailed note.",
        encoding="utf-8",
    )
    response = handle_page_export(
        {
            "status": "success",
            "cache_dir": str(tmp_path),
            "title": "Demo",
            "platform": "youtube",
            "url": "https://example.com/demo",
            "view_token": "view-notes",
            "artifact_snapshot": {"llm_notes": "## Chapter\n- Detailed note."},
            "notes_state": "generated",
        },
        "notes",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "<title>Demo - 详细笔记</title>" in body
    assert '<h2 id="chapter">Chapter</h2>' in body
    assert "<li>Detailed note.</li>" in body


def test_notes_export_hides_artifact_without_generated_status(tmp_path):
    (tmp_path / "llm_notes.txt").write_text(
        "orphan notes artifact",
        encoding="utf-8",
    )
    response = handle_raw_export(
        {
            "status": "success",
            "cache_dir": str(tmp_path),
            "title": "Demo",
            "platform": "youtube",
            "view_token": "view-notes",
            "notes_state": "failed",
        },
        "notes",
    )

    assert response.status_code == 404
    assert "orphan notes artifact" not in response.body.decode("utf-8")


def test_raw_export_treats_interrupted_like_success(tmp_path):
    response = handle_raw_export(_content_view_data(tmp_path, "interrupted"), "calibrated")

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "calibrated transcript body" in body


def test_page_export_treats_interrupted_like_success(tmp_path):
    response = handle_page_export(_content_view_data(tmp_path, "interrupted"), "calibrated")

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "calibrated transcript body" in body


def test_raw_export_failed_without_payload_still_errors(tmp_path):
    response = handle_raw_export(
        {"status": "failed", "cache_dir": str(tmp_path), "title": "Demo"},
        "calibrated",
    )
    assert response.status_code == 500
    assert "calibrated transcript body" not in response.body.decode("utf-8")


def test_audit_summary_serves_interrupted_payload():
    """task_status stays failed; view_data interrupted is still summary-capable."""
    mock_cache = MagicMock()
    mock_cache.get_task_by_view_token.return_value = {
        "task_id": "task-interrupted",
        "status": "failed",
        "error_message": "orphan recovered after deploy restart",
    }
    mock_cache.get_view_data_by_token.return_value = {
        "status": "interrupted",
        "summary": "partial summary from before the restart",
        "summary_state": SummaryStatus.GENERATED,
    }

    async def _fake_verify_token():
        return {"user_id": "test-user", "api_key": "sk-test", "wechat_webhook": None}

    from video_transcript_api.api.services.transcription import verify_token
    from video_transcript_api.api.routes import audit

    app = FastAPI()
    app.include_router(audit.router)
    app.dependency_overrides[verify_token] = _fake_verify_token

    with patch.object(audit, "check_view_token_ownership", return_value=True), \
         patch.object(audit, "get_cache_manager", return_value=mock_cache), \
         patch.object(audit, "ViewTokenResolver", side_effect=lambda manager: manager):
        resp = TestClient(app).get("/api/audit/summary?view_token=vt-interrupted")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["code"] == 200
    assert payload["data"]["summary"] == "partial summary from before the restart"
    assert payload["data"]["status"] == "interrupted"
    assert payload["data"]["task_status"] == "failed"


def test_audit_summary_failed_without_payload_keeps_202():
    mock_cache = MagicMock()
    mock_cache.get_task_by_view_token.return_value = {
        "task_id": "task-failed",
        "status": "failed",
        "error_message": "download failed",
    }
    mock_cache.get_view_data_by_token.return_value = {
        "status": "failed",
        "message": "download failed",
    }

    async def _fake_verify_token():
        return {"user_id": "test-user", "api_key": "sk-test", "wechat_webhook": None}

    from video_transcript_api.api.services.transcription import verify_token
    from video_transcript_api.api.routes import audit

    app = FastAPI()
    app.include_router(audit.router)
    app.dependency_overrides[verify_token] = _fake_verify_token

    with patch.object(audit, "check_view_token_ownership", return_value=True), \
         patch.object(audit, "get_cache_manager", return_value=mock_cache), \
         patch.object(audit, "ViewTokenResolver", side_effect=lambda manager: manager):
        resp = TestClient(app).get("/api/audit/summary?view_token=vt-failed")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["code"] == 202
    assert payload["data"]["summary"] == ""
    assert payload["data"]["status"] == "failed"


def test_raw_export_emits_stable_error_code_headers(tmp_path):
    """Distinguish confirmed absence from a failed snapshot on the wire."""
    from video_transcript_api.errors import StorageReadError

    app = FastAPI()
    app.include_router(views.router)
    client = TestClient(app)

    empty_cache = tmp_path / "empty_cache"
    empty_cache.mkdir()
    scenarios = {
        "vt-failed": {
            "status": "failed",
            "cache_dir": str(empty_cache),
            "title": "Failed",
        },
        "vt-cleaned": {
            "status": "file_cleaned",
            "cache_dir": str(empty_cache),
            "title": "Cleaned",
        },
        "vt-notes-missing": {
            "status": "success",
            "cache_dir": str(empty_cache),
            "title": "Notes",
            "notes_state": "failed",
        },
        "vt-artifact-missing": {
            "status": "success",
            "cache_dir": str(empty_cache),
            "title": "NoSummary",
        },
        "vt-read-error": {
            "status": "success",
            "cache_dir": str(empty_cache),
            "title": "ReadErr",
        },
    }

    fake_resolver = MagicMock()
    fake_resolver.get_view_data_by_token.side_effect = lambda token: scenarios.get(token)

    with patch.object(views, "ViewTokenResolver", return_value=fake_resolver):
        r_missing_token = client.get("/view/vt-unknown?raw=summary")
        assert r_missing_token.status_code == 404
        assert r_missing_token.headers.get("X-VTA-Error-Code") == "view_token_not_found"

        r_failed = client.get("/view/vt-failed?raw=summary")
        assert r_failed.status_code == 500
        assert r_failed.headers.get("X-VTA-Error-Code") == "task_failed"

        r_cleaned = client.get("/view/vt-cleaned?raw=summary")
        assert r_cleaned.status_code == 410
        assert r_cleaned.headers.get("X-VTA-Error-Code") == "file_cleaned"

        r_notes = client.get("/view/vt-notes-missing?raw=notes")
        assert r_notes.status_code == 404
        assert r_notes.headers.get("X-VTA-Error-Code") == "notes_not_generated"

        r_artifact = client.get("/view/vt-artifact-missing?raw=summary")
        assert r_artifact.status_code == 404
        assert r_artifact.headers.get("X-VTA-Error-Code") == "artifact_missing"

        with patch.object(
            fake_resolver, "get_view_data_by_token", side_effect=StorageReadError(retryable=True),
        ):
            r_read_err = client.get("/view/vt-read-error?raw=summary")
        assert r_read_err.status_code == 503
        assert r_read_err.headers.get("X-VTA-Error-Code") == "storage_read_failed"


@pytest.fixture
def persisted_view(tmp_path, monkeypatch, bound_test_runtime):
    cache = CacheManager(str(tmp_path / "cache"))
    audit_log = AuditLogger(cache.db_path)
    url = "https://youtu.be/strict"
    task = cache.create_task(url, platform="youtube", media_id="strict", submitted_by="owner")
    cache.update_task_status(task["task_id"], "success", platform="youtube", media_id="strict")
    original = [{"speaker": "S1", "start": 0, "end": 1, "text": "Original text"}]
    stored = cache.save_cache(
        "youtube", url, "strict", False, original, "funasr", title="Snapshot title",
    )
    cache.save_cache("youtube", url, "strict", True, "Wrong variant", "capswriter")
    directory = cache.cache_dir / stored["files_loc"]
    for filename, content in {
        "transcript_funasr.json": json.dumps(original, indent=2).replace("\n", "\r\n") + "\r\n",
        "llm_calibrated.txt": "Calibrated body",
        "llm_summary.txt": "Summary body",
        "llm_notes.txt": "Notes body",
        "llm_processed.json": "{}",
        "llm_chapters.json": "{}",
        "llm_status.json": '{"notes_status":"generated"}',
        "llm_share_card.json": '{"version":1,"headline":"Card","points":["Point"],'
                               '"generated_at":"2026-12-01T00:00:00+00:00"}',
    }.items():
        (directory / filename).write_bytes(content.encode("utf-8"))
    # Fault recovery can regenerate the PNG; use the same bundled test fonts
    # as the OG route tests instead of the deployment fonts from config.
    fonts = Path(__file__).resolve().parents[1] / "og_card" / "fonts"
    config = views.get_config()
    monkeypatch.setattr(views, "get_config", lambda: {
        **config,
        "web": {
            **config.get("web", {}),
            "og_font_path": str(fonts / "NotoSansSC-Regular-subset.ttf"),
            "og_font_bold_path": str(fonts / "NotoSansSC-Bold-subset.ttf"),
        },
    })
    monkeypatch.setattr(views, "cache_manager", cache)
    monkeypatch.setattr(audit, "get_cache_manager", lambda: cache)
    monkeypatch.setattr(audit, "audit_logger", audit_log)

    async def verify_owner():
        return {"user_id": "owner"}

    app = FastAPI()
    app.include_router(views.router)
    app.include_router(audit.router)
    app.dependency_overrides[audit.verify_token] = verify_owner
    with TestClient(app) as client:
        yield cache, audit_log, task, directory, client
    cache.close()
    audit_log.close()


def _view_urls(token):
    return [
        *(f"/view/{token}?raw={kind}" for kind in ("calibrated", "summary", "notes", "transcript")),
        f"/view/{token}", f"/view/{token}?page=notes", f"/export/{token}/transcript",
        f"/og/{token}.png", f"/api/audit/summary?view_token={token}",
    ]


@pytest.mark.parametrize("language", ["zh", "en"])
def test_upload_summary_missing_primary_requests_reupload(persisted_view, monkeypatch, language):
    from video_transcript_api.api.routes import audit

    cache, _, task, directory, client = persisted_view
    monkeypatch.setattr(audit, "get_ui_language", lambda: language)
    monkeypatch.setattr(
        audit.ViewTokenResolver, "_local_upload_task_info",
        lambda self, token: cache.get_task_by_view_token(task["view_token"]),
    )
    transcript = directory / "transcript_funasr.json"
    transcript.rename(directory / "hidden-transcript.json")
    response = client.get("/api/audit/summary?view_token=upload_test")
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert str(cache.cache_dir) not in detail
    assert str(directory) not in detail
    assert "重建缓存" not in detail and "rebuild the cache" not in detail
    if language == "zh":
        assert detail == "主转录产物缺失。请重新上传文件以创建新的转写任务。等待或重试本次读取不会恢复。"
    else:
        assert detail == (
            "Primary transcript artifact is missing. Re-upload the file to create a new "
            "transcription task. Waiting or retrying this read will not recover it."
        )


@pytest.mark.parametrize(("fault", "expected"), [
    ("task-sql", 503), ("artifact-sql", 503), ("audit", 503), ("directory", 503),
    ("transcript_funasr.json", 503), ("llm_notes.txt", 503),
    ("llm_summary.txt", 500), ("llm_calibrated.txt", 500),
    ("llm_status.json", 500), ("llm_processed.json", 500),
    ("llm_chapters.json", 500), ("llm_share_card.json", 500),
])
def test_view_storage_faults_never_become_missing_or_delete_rows(persisted_view, monkeypatch, fault, expected):
    from video_transcript_api.cache import task_store

    cache, _, task, directory, client = persisted_view
    queries = []
    connect = cache._get_connection
    table = {
        "artifact-sql": "video_cache", "task-sql": "task_status", "audit": "task_audit_snapshots",
    }.get(fault)

    def connection_with_trace():
        conn = connect()
        conn.set_trace_callback(queries.append)
        conn.set_authorizer(lambda action, name, *_: (
            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and name == table else sqlite3.SQLITE_OK
        ))
        return conn

    monkeypatch.setattr(cache, "_get_connection", connection_with_trace)
    with monkeypatch.context() as injected:
        if fault == "llm_notes.txt":
            original_read = Path.read_bytes

            def fail_notes(path):
                if path == directory / fault:
                    raise PermissionError("notes unavailable after enumeration")
                return original_read(path)

            injected.setattr(Path, "read_bytes", fail_notes)
        moved = directory if fault == "directory" else directory / fault
        if fault in ("directory", "transcript_funasr.json"):
            moved.rename(moved.with_name("hidden-" + moved.name))
        elif expected == 500:
            original = moved.read_bytes()
            moved.write_bytes(b"\xff" if moved.suffix == ".txt" else b"{")
        try:
            with patch.object(task_store.logger, "error", wraps=task_store.logger.error) as error:
                for url in _view_urls(task["view_token"]):
                    response = client.get(url)
                    assert response.status_code == expected, (url, response.text[:160])
                    if fault == "transcript_funasr.json" and "/api/audit/summary" in url:
                        assert str(directory) not in response.text
                        assert "重新提交" in response.text or "Resubmit" in response.text
                        assert "不会恢复" in response.text or "will not recover" in response.text
                if fault in ("task-sql", "audit"):
                    assert any("STORAGE_READ_FAILED" in args[0] for args, _ in error.call_args_list)
        finally:
            if fault in ("directory", "transcript_funasr.json"):
                moved.with_name("hidden-" + moved.name).rename(moved)
            elif expected == 500:
                moved.write_bytes(original)
    assert not any("DELETE FROM VIDEO_CACHE" in sql.upper() for sql in queries)
    table = None
    for url in _view_urls(task["view_token"]):
        assert client.get(url).status_code == 200, url


@pytest.mark.parametrize("route", ["raw/summary", "page/notes", "raw/transcript", "download", "html"])
def test_exports_and_html_use_captured_artifacts(persisted_view, monkeypatch, route):
    _, _, task, directory, client = persisted_view
    resolve = ViewTokenResolver.get_view_data_by_token
    transcript = (directory / "transcript_funasr.json").read_bytes()

    def replace_after_snapshot(resolver, token):
        data = resolve(resolver, token)
        for name in ("llm_summary", "llm_notes", "transcript_funasr"):
            ext = "json" if name == "transcript_funasr" else "txt"
            (directory / f"{name}.{ext}").unlink()
        return data

    monkeypatch.setattr(ViewTokenResolver, "get_view_data_by_token", replace_after_snapshot)
    token = task["view_token"]
    url, body = {
        "raw/summary": (f"/view/{token}?raw=summary", b"Summary body"),
        "page/notes": (f"/view/{token}?page=notes", b"Notes body"),
        "raw/transcript": (f"/view/{token}?raw=transcript", transcript),
        "download": (f"/export/{token}/transcript", transcript),
        "html": (f"/view/{token}", b"Summary body"),
    }[route]
    response = client.get(url)
    assert response.status_code == 200 and body in response.content
    if route == "html":
        assert response.context["stats"]["original_length"] > 0


@pytest.mark.parametrize("format_fails", [False, True])
def test_legacy_funasr_list_stats_warn_only_on_formatter_error(persisted_view, monkeypatch, format_fails):
    _, _, task, _, client = persisted_view
    if format_fails:
        monkeypatch.setattr(FunASRSpeakerClient, "format_transcript_with_speakers",
                            MagicMock(side_effect=ValueError("invalid format")))
    with patch.object(views.logger, "warning") as warning:
        response = client.get(f"/view/{task['view_token']}")
    assert response.status_code == 200
    assert (response.context["stats"]["original_length"] == 0) is format_fails
    assert any("计算FunASR转录字数失败" in str(call) for call in warning.call_args_list) is format_fails


def test_ownership_snapshot_failure_rejects_even_with_legacy_submission(persisted_view, monkeypatch):
    cache, audit_log, task, _, client = persisted_view
    task_id = task["task_id"]
    audit_log.log_api_call(api_key="fixture", user_id="owner", endpoint="/api/transcribe", task_id=task_id)
    url = f"/api/audit/summary?view_token={task['view_token']}"
    assert client.get(url).status_code == 200

    # Let token resolution succeed, then deny the snapshot read in the
    # ownership query on its actual SQLite connection.
    list_tasks = cache.list_tasks_by_view_token
    denied = []

    def list_without_snapshot_access(view_token):
        conn = cache._get_connection()

        def authorize(action, name, *_):
            if action == sqlite3.SQLITE_READ and name == "task_audit_snapshots":
                denied.append(name)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorize)
        try:
            return list_tasks(view_token)
        finally:
            conn.set_authorizer(None)

    monkeypatch.setattr(cache, "list_tasks_by_view_token", list_without_snapshot_access)
    response = client.get(url)
    assert denied == ["task_audit_snapshots"]
    assert response.status_code == 503
    assert "Summary body" not in response.text


@pytest.mark.parametrize("state", ["unknown", "cleaned", "processing"])
def test_view_http_states_are_not_storage_failures(persisted_view, state):
    cache, _, task, _, client = persisted_view
    token = task["view_token"]
    expected = {"unknown": 404, "cleaned": 410, "processing": 202}[state]
    if state == "unknown":
        token = "view_missing"
    elif state == "cleaned":
        with cache._get_cursor() as cursor:
            cursor.execute("DELETE FROM video_cache WHERE media_id = 'strict'")
    else:
        # Terminal rows cannot be transitioned back through the writer API.
        with cache._get_cursor() as cursor:
            cursor.execute("UPDATE task_status SET status = 'processing' WHERE task_id = ?", (task["task_id"],))
    for url in _view_urls(token):
        response = client.get(url)
        assert response.status_code == expected, (url, response.text[:160])
        if state == "unknown":
            assert response.headers["X-VTA-Error-Code"] == "view_token_not_found"
