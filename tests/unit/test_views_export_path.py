"""Unit tests for the export-file-path resolution helper in views.

All console output must be in English only (no emoji, no Chinese).
"""

import sqlite3
from contextlib import contextmanager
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
from video_transcript_api.api.config_validation import install_api_error_handlers
from video_transcript_api.api.routes import audit, views
from video_transcript_api.cache import task_store
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.llm_status import SummaryStatus
from video_transcript_api.utils.logging.audit_logger import AuditLogger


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
def strict_reads(tmp_path, monkeypatch):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    audit_db = AuditLogger(str(tmp_path / "audit.db"))
    manager.audit_logger = audit_db
    media = {"platform": "youtube", "media_id": "strict-read"}
    url = "https://example.com/read"
    task = manager.create_task(**media, url=url, submitted_by="owner")
    saved = manager.save_cache(**media, url=url, use_speaker_recognition=False,
                               transcript_type="capswriter", transcript_data="original body")
    assert manager.update_task_status(task["task_id"], "success", **media)
    directory = manager.cache_dir / saved["files_loc"]
    (directory / "llm_calibrated.txt").write_text("calibrated body", encoding="utf-8")
    (directory / "llm_summary.txt").write_text("summary body", encoding="utf-8")

    app = FastAPI()
    install_api_error_handlers(app)
    app.include_router(views.router)
    app.include_router(audit.router)
    app.dependency_overrides[audit.verify_token] = lambda: {"user_id": "owner"}
    monkeypatch.setattr(views, "cache_manager", manager)
    monkeypatch.setattr(audit, "get_cache_manager", lambda: manager)
    monkeypatch.setattr(audit, "audit_logger", audit_db)
    with TestClient(app) as client:
        yield client, manager, audit_db, task["view_token"], directory
    manager.close()
    audit_db.close()


@contextmanager
def fail_query(store, fragment):
    real_cursor = store._get_cursor

    @contextmanager
    def cursor_with_fault():
        with real_cursor() as cursor:
            def execute(sql, params):
                if fragment in sql:
                    raise sqlite3.OperationalError("injected read failure")
                return cursor.execute(sql, params)

            yield MagicMock(wraps=cursor, **{"execute.side_effect": execute})

    with patch.object(store, "_get_cursor", cursor_with_fault):
        yield


@pytest.mark.parametrize("fault", ["task", "snapshot", "cache", "disk", "decode"])
def test_read_fault_is_not_a_missing_token_and_recovers(strict_reads, fault):
    client, cache, audit_db, token, directory = strict_reads
    summary_file = directory / "llm_summary.txt"
    original_read = Path.read_text

    def read_text(path, *args, **kwargs):
        if path != summary_file:
            return original_read(path, *args, **kwargs)
        if fault == "decode":
            return b"\xff".decode("utf-8")
        raise OSError("injected disk failure")

    if fault in ("disk", "decode"):
        failure = patch.object(Path, "read_text", read_text)
    else:
        store, query = {
            "task": (cache, "SELECT * FROM task_status"),
            "snapshot": (audit_db, "SELECT * FROM task_audit_snapshots"),
            "cache": (cache, "FROM video_cache WHERE id = ?"),
        }[fault]
        failure = fail_query(store, query)

    endpoints = {
        f"/view/{token}?raw=calibrated": "calibrated body",
        f"/view/{token}?raw=summary": "summary body",
        f"/view/{token}?page=summary": "summary body",
        f"/view/{token}": "calibrated body",
        f"/export/{token}/summary": "summary body",
        f"/api/audit/summary?view_token={token}": "summary body",
    }
    with failure, patch.object(task_store, "logger", wraps=task_store.logger) as store_log:
        for url in endpoints:
            response = client.get(url)
            assert response.status_code == (500 if fault == "decode" else 503), url
            if url.startswith("/api/"):
                assert response.json()["error_code"] == "service_unavailable"
            else:
                code = "view_read_failed" if url == f"/view/{token}" else "export_read_failed"
                assert response.headers["X-VTA-Error-Code"] == code
        if fault == "task":
            assert any(call.args[0].startswith("STORAGE_READ_FAILED: get_task_by_view_token:")
                       for call in store_log.error.call_args_list)
    for url, text in endpoints.items():
        response = client.get(url)
        assert response.status_code == 200, url
        assert text in response.text, url


@pytest.mark.parametrize("kind", ["summary", "notes"])
def test_export_does_not_report_vanished_observed_body_as_missing(strict_reads, kind, monkeypatch):
    client, _, _, token, directory = strict_reads
    artifact = directory / f"llm_{kind}.txt"
    artifact.write_text(f"published {kind}", encoding="utf-8")
    if kind == "notes":
        (directory / "llm_status.json").write_text('{"notes_status": "generated"}', encoding="utf-8")
    hidden = artifact.with_suffix(".offline")
    paths = (
        f"/view/{token}?raw={kind}", f"/view/{token}?page={kind}", f"/export/{token}/{kind}",
    )
    resolve = views.ViewTokenResolver.get_view_data_by_token

    def resolve_then_hide(resolver, view_token):
        view_data = resolve(resolver, view_token)
        artifact.rename(hidden)
        return view_data

    for url in paths:
        with monkeypatch.context() as patcher:
            patcher.setattr(views.ViewTokenResolver, "get_view_data_by_token", resolve_then_hide)
            try:
                response = client.get(url)
                assert response.status_code == 503, url
                assert response.headers["X-VTA-Error-Code"] == "export_read_failed"
            finally:
                hidden.rename(artifact)
        recovered = client.get(url)
        assert recovered.status_code == 200, url
        assert f"published {kind}" in recovered.text

    artifact.unlink()
    for url in paths:
        assert client.get(url).status_code == 404, url


def test_summary_ownership_read_fault_does_not_use_legacy_evidence(strict_reads):
    client, cache, audit_db, token, _ = strict_reads
    task = cache.get_task_by_view_token(token)
    with audit_db._get_cursor() as cursor:
        cursor.execute("UPDATE task_audit_snapshots SET submitted_by = NULL WHERE task_id = ?", (task["task_id"],))
    audit_db.log_api_call(api_key="legacy-key", user_id="former-owner",
                          endpoint="/api/transcribe", task_id=task["task_id"])
    client.app.dependency_overrides[audit.verify_token] = lambda: {"user_id": "former-owner"}
    url = f"/api/audit/summary?view_token={token}"
    with fail_query(cache, "SELECT task_id, submitted_by FROM task_status"):
        response = client.get(url)
    assert response.status_code == 503
    assert response.json()["error_code"] == "ownership_check_unavailable"
    assert client.get(url).status_code == 403


def test_unknown_token_remains_404_for_view_and_summary(strict_reads):
    client, _, _, _, _ = strict_reads
    for path in ("/view/unknown", "/view/unknown?page=summary",
                 "/view/unknown?raw=summary", "/export/unknown/summary"):
        response = client.get(path)
        assert response.status_code == 404
        assert response.headers["X-VTA-Error-Code"] == "view_token_not_found"
    response = client.get("/api/audit/summary?view_token=unknown")
    assert response.status_code == 404
    assert response.json()["error_code"] == "task_not_found"


def test_export_and_summary_distinguish_processing_from_cleaned(strict_reads):
    client, cache, _, token, _ = strict_reads
    pending = cache.create_task(url="https://example.com/pending", submitted_by="owner")["view_token"]
    assert client.get(f"/export/{pending}/summary").status_code == 202
    assert client.get(f"/api/audit/summary?view_token={pending}").json()["code"] == 202
    with cache._get_cursor() as cursor:
        cursor.execute("DELETE FROM video_cache WHERE media_id = 'strict-read'")
    assert client.get(f"/export/{token}/summary").status_code == 410
    assert client.get(f"/api/audit/summary?view_token={token}").status_code == 410
