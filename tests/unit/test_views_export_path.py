"""Unit tests for the export-file-path resolution helper in views.

All console output must be in English only (no emoji, no Chinese).
"""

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
from video_transcript_api.utils.llm_status import SummaryStatus


def _content_view_data(tmp_path, status):
    (tmp_path / "llm_calibrated.txt").write_text(
        "calibrated transcript body",
        encoding="utf-8",
    )
    return {
        "status": status,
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
    """Raw export route sets X-VTA-Error-Code without changing status codes or body contract."""
    from video_transcript_api.api.routes import views

    app = FastAPI()
    app.include_router(views.router)
    client = TestClient(app)

    empty_cache = tmp_path / "empty_cache"
    empty_cache.mkdir()
    missing_cache = tmp_path / "does_not_exist"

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
        "vt-cache-missing": {
            "status": "success",
            "cache_dir": str(missing_cache),
            "title": "NoCache",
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

        r_cache = client.get("/view/vt-cache-missing?raw=summary")
        assert r_cache.status_code == 404
        assert r_cache.headers.get("X-VTA-Error-Code") == "cache_missing"

        r_artifact = client.get("/view/vt-artifact-missing?raw=summary")
        assert r_artifact.status_code == 404
        assert r_artifact.headers.get("X-VTA-Error-Code") == "artifact_missing"

        with patch.object(
            views, "_read_export_content", side_effect=OSError("disk i/o failure")
        ):
            r_read_err = client.get("/view/vt-read-error?raw=summary")
        assert r_read_err.status_code == 503
        assert r_read_err.headers.get("X-VTA-Error-Code") == "export_read_failed"


@pytest.fixture
def live_view(tmp_path, monkeypatch):
    from video_transcript_api.api.routes import audit, metadata, tasks, views
    from video_transcript_api.api.services.transcription import verify_token
    from video_transcript_api.cache.cache_manager import CacheManager
    from video_transcript_api.utils.logging.audit_logger import AuditLogger

    cache = CacheManager(cache_dir=str(tmp_path / "cache"))
    audit_log = AuditLogger(str(tmp_path / "audit.db"))
    cache.audit_logger = audit_log
    for route in (metadata, tasks, views):
        monkeypatch.setattr(route, "cache_manager", cache)
    for route in (audit, metadata, tasks):
        monkeypatch.setattr(route, "audit_logger", audit_log)
    monkeypatch.setattr(audit, "get_cache_manager", lambda: cache)
    for route in (metadata, tasks):
        monkeypatch.setattr(route, "user_manager", MagicMock(check_permission=lambda *_: True))

    async def user():
        return {"user_id": "owner", "api_key": "sk-test", "wechat_webhook": None}

    app = FastAPI()
    for route in (views, audit, metadata, tasks):
        app.include_router(route.router)
    app.dependency_overrides[verify_token] = user

    url = "https://www.youtube.com/watch?v=readonly"
    task = cache.create_task(url, platform="youtube", media_id="readonly", submitted_by="owner")
    cache.update_task_status(task["task_id"], "success", platform="youtube", media_id="readonly")
    for variant in (True, False):
        saved = cache.save_cache(
            "youtube", url, "readonly", variant,
            "other variant" if variant else "original body", "capswriter",
            title="Read-only demo",
        )
    directory = cache.cache_dir / saved["files_loc"]
    for name, value in {
        "llm_calibrated.txt": "calibrated body",
        "llm_summary.txt": "summary body",
        "llm_notes.txt": "notes body",
        "llm_status.json": '{"summary_status":"generated","notes_status":"generated"}',
        "llm_processed.json": "{}",
        "llm_chapters.json": "{}",
    }.items():
        (directory / name).write_text(value, encoding="utf-8")
    yield TestClient(app), cache, audit_log, task, directory
    cache.close()
    audit_log.close()


def _read_urls(token):
    view = f"/view/{token}"
    return [
        view, *(f"{view}?raw={kind}" for kind in ("calibrated", "summary", "notes")),
        f"{view}?page=summary", f"/export/{token}/summary",
        f"/api/audit/summary?view_token={token}",
    ]


@pytest.mark.parametrize(("fault", "status"), [
    ("task_status", 503), ("video_cache", 503), ("audit", 503),
    ("directory", 503), ("transcript_capswriter.txt", 503), ("io", 503),
    ("llm_status.json", 500), ("llm_processed.json", 500), ("llm_chapters.json", 500),
    ("llm_calibrated.txt", 500), ("llm_summary.txt", 500), ("llm_notes.txt", 500),
])
def test_view_storage_fault_is_not_a_miss_and_keeps_cache(live_view, monkeypatch, tmp_path, fault, status):
    from video_transcript_api.cache import task_store

    client, cache, audit_log, task, directory = live_view
    token = task["view_token"]
    statements = []
    get_connection = cache._get_connection

    def traced_connection():
        conn = get_connection()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(cache, "_get_connection", traced_connection)
    table = "task_audit_snapshots" if fault == "audit" else fault
    db = audit_log if fault == "audit" else cache
    path = directory if fault == "directory" else directory / fault
    moved = tmp_path / "moved-artifact"
    log = MagicMock(wraps=task_store.logger.error)
    with monkeypatch.context() as injected:
        injected.setattr(task_store.logger, "error", log)
        if fault in {"task_status", "video_cache", "audit"}:
            with db._get_cursor() as cursor:
                cursor.execute(f"ALTER TABLE {table} RENAME TO offline_table")
        elif status == 500:
            original = path.read_bytes()
            path.write_bytes(b"{" if path.suffix == ".json" else b"\xff")
        elif fault == "io":
            read_text = Path.read_text

            def fail_read(self, *args, **kwargs):
                if self == directory / "llm_status.json":
                    raise PermissionError("cannot read status")
                return read_text(self, *args, **kwargs)

            injected.setattr(Path, "read_text", fail_read)
        else:
            path.rename(moved)

        for url in _read_urls(token):
            result = client.get(url)
            assert result.status_code == status, (url, result.status_code)
        strict_posts = (
            ("edit_metadata",)
            if fault in {
                "io", "llm_status.json", "llm_processed.json", "llm_chapters.json",
                "llm_calibrated.txt", "llm_summary.txt", "llm_notes.txt",
            }
            else ("recalibrate", "resummarize", "generate_notes", "edit_metadata")
        )
        for endpoint in strict_posts:
            result = client.post(f"/api/{endpoint}", json={
                "view_token": token, **({"title": "Changed"} if endpoint == "edit_metadata" else {}),
            })
            assert result.status_code == status, (endpoint, result.status_code)
        if fault in {"task_status", "audit"}:
            assert any("STORAGE_READ_FAILED" in args[0] for args, _ in log.call_args_list)

        if fault in {"task_status", "video_cache", "audit"}:
            with db._get_cursor() as cursor:
                cursor.execute(f"ALTER TABLE offline_table RENAME TO {table}")
        elif status == 500:
            path.write_bytes(original)
        elif fault != "io":
            moved.rename(path)

    assert not any("DELETE FROM VIDEO_CACHE" in stmt.upper() for stmt in statements)
    for url in _read_urls(token):
        restored = client.get(url)
        assert restored.status_code == 200, url
        assert "other variant" not in restored.text
    assert client.get(f"/api/audit/summary?view_token={token}").json()["data"]["summary"] == "summary body"


@pytest.mark.parametrize("url", ["/view/{token}?raw=summary", "/view/{token}?page=summary", "/export/{token}/summary"])
def test_export_body_removed_during_snapshot_is_unavailable(live_view, monkeypatch, url):
    client, _, _, task, directory = live_view
    summary_path = directory / "llm_summary.txt"
    read_text = Path.read_text

    def remove_before_read(path, *args, **kwargs):
        if path == summary_path:
            path.unlink()
        return read_text(path, *args, **kwargs)

    export_url = url.format(token=task["view_token"])
    with monkeypatch.context() as race:
        race.setattr(Path, "read_text", remove_before_read)
        result = client.get(export_url)
        assert result.status_code == 503
        assert result.headers["x-vta-error-code"] == "storage_read_failed"
    assert not summary_path.exists()
    summary_path.write_text("summary body", encoding="utf-8")
    assert client.get(export_url).status_code == 200


@pytest.mark.parametrize("url", ["/view/{token}?raw={kind}", "/view/{token}?page={kind}", "/export/{token}/{kind}"])
@pytest.mark.parametrize(("kind", "filename", "body"), [
    ("summary", "llm_summary.txt", "snapshot body"),
    ("notes", "llm_notes.txt", "snapshot body"),
    ("transcript", "transcript_capswriter.txt", "snapshot body"),
    ("transcript", "transcript_funasr.json", ' { "segments" : [ { "text": "snapshot body" } ] }\n'),
])
def test_export_body_is_stable_after_snapshot(live_view, monkeypatch, url, kind, filename, body):
    from video_transcript_api.api.services.view_token_resolver import ViewTokenResolver

    client, _, _, task, directory = live_view
    path = directory / filename
    path.write_text(body, encoding="utf-8")
    replacement = directory / "successor.tmp"
    replacement.write_text(body.replace("snapshot body", "successor body"), encoding="utf-8")
    get_view = ViewTokenResolver.get_view_data_by_token

    def replace_after_snapshot(self, token):
        data = get_view(self, token)
        replacement.replace(path)
        return data

    export_url = url.format(token=task["view_token"], kind=kind)
    with monkeypatch.context() as race:
        race.setattr(ViewTokenResolver, "get_view_data_by_token", replace_after_snapshot)
        result = client.get(export_url)
    assert result.status_code == 200
    assert "snapshot body" in result.text
    assert "successor body" not in result.text
    if "?page=" not in url:
        assert result.text.split("\n---\n", 1)[1] == body
    assert "successor body" in client.get(export_url).text


def test_funasr_original_length_failure_does_not_break_view(live_view, monkeypatch):
    from video_transcript_api.api.routes import views

    client, _, _, task, directory = live_view
    # The resolver supports this legacy list form, but the optional speaker
    # formatter used for length statistics expects a dict with segments.
    (directory / "llm_calibrated.txt").unlink()
    (directory / "transcript_funasr.json").write_text(
        '[{"speaker":"A","text":"Legacy transcript body"}]', encoding="utf-8",
    )
    warning = MagicMock(wraps=views.logger.warning)
    monkeypatch.setattr(views.logger, "warning", warning)

    result = client.get(f"/view/{task['view_token']}")
    assert result.status_code == 200
    assert "Legacy transcript body" in result.text
    assert "summary body" in result.text
    assert any("FunASR original length formatting failed" in args[0] for args, _ in warning.call_args_list)


def test_ownership_snapshot_failure_cannot_reuse_other_positive_evidence(live_view, monkeypatch):
    client, cache, audit_log, task, _ = live_view
    primary = cache.get_task_by_id(task["task_id"])
    sibling = cache.create_task(primary["url"], platform="youtube", media_id="readonly", submitted_by="another")
    assert sibling["view_token"] == task["view_token"]
    with cache._get_cursor() as cursor:
        cursor.execute("UPDATE task_status SET submitted_by = NULL WHERE task_id = ?", (task["task_id"],))
    audit_log.log_api_call(api_key="sk-test", user_id="owner", endpoint="/api/transcribe", task_id=task["task_id"])
    get_snapshot = audit_log.get_task_snapshot

    def unreadable_sibling(task_id):
        if task_id == sibling["task_id"]:
            raise sqlite3.OperationalError("snapshot query failed")
        return get_snapshot(task_id)

    url = f"/api/audit/summary?view_token={task['view_token']}"
    with monkeypatch.context() as injected:
        injected.setattr(audit_log, "get_task_snapshot", unreadable_sibling)
        result = client.get(url)
        assert result.status_code == 503
        assert "summary body" not in result.text
    assert client.get(url).status_code == 200


def test_absent_cleaned_and_processing_are_distinct_http_states(live_view):
    client, cache, _, task, _ = live_view
    for url in _read_urls("does-not-exist"):
        result = client.get(url)
        assert result.status_code == 404, url
        assert result.headers["x-vta-error-code"] == "view_token_not_found"
    with cache._get_cursor() as cursor:
        cursor.execute("DELETE FROM video_cache WHERE media_id = ?", ("readonly",))
    for url in _read_urls(task["view_token"]):
        assert client.get(url).status_code == 410, url
    pending = cache.create_task(
        "https://www.youtube.com/watch?v=pending", platform="youtube",
        media_id="pending", submitted_by="owner",
    )
    for url in _read_urls(pending["view_token"]):
        assert client.get(url).status_code == 202, url


@pytest.mark.parametrize("sidecar", ["llm_chapters.json", "llm_status.json"])
def test_reprocessing_skips_corrupt_sidecar_while_views_return_500(live_view, monkeypatch, sidecar):
    import queue

    from video_transcript_api.api import context
    from video_transcript_api.cache import artifact_store

    client, _, _, task, directory = live_view
    token = task["view_token"]
    sidecar_path = directory / sidecar
    original = sidecar_path.read_bytes()
    sidecar_path.write_bytes(b"{broken-json")
    warning = MagicMock(wraps=artifact_store.logger.warning)
    llm_queue = queue.Queue()
    registry = MagicMock()
    registry.try_register.return_value = True
    monkeypatch.setattr(artifact_store.logger, "warning", warning)
    monkeypatch.setattr(context, "get_llm_queue", lambda: llm_queue)
    monkeypatch.setattr(context, "get_inflight_registry", lambda: registry)

    for url in _read_urls(token):
        assert client.get(url).status_code == 500, url
    assert client.post("/api/edit_metadata", json={"view_token": token, "title": "Changed"}).status_code == 500

    response = client.post("/api/recalibrate", json={"view_token": token})
    assert response.status_code == 200, response.text
    queued = llm_queue.get_nowait()
    assert queued["transcript"] == "original body"
    assert queued["platform"] == "youtube"
    assert queued["media_id"] == "readonly"
    assert any(
        "Skipping unreadable optional cache sidecar" in args[0] and sidecar in args
        for args, _ in warning.call_args_list
    )

    sidecar_path.write_bytes(original)
    for url in _read_urls(token):
        assert client.get(url).status_code == 200, url
