"""Tests for skill CLI `result` error classification and `history --status` validation."""

from __future__ import annotations

import http.client
import importlib.util
import io
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib import error as urlerror
from urllib.parse import urlparse

from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api.routes import views

_SKILL_SCRIPT = (
    Path(__file__).resolve().parents[3] / "skill" / "scripts" / "videotranscript.py"
)


def _load_skill():
    spec = importlib.util.spec_from_file_location("skill_result_test", _SKILL_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _to_http_headers(hdrs) -> http.client.HTTPMessage:
    msg = http.client.HTTPMessage()
    for k, v in hdrs.multi_items():
        msg.add_header(k, v)
    return msg


class _AsgiResponse:
    def __init__(self, asgi_resp):
        self._status = asgi_resp.status_code
        self._body = asgi_resp.content
        self.headers = _to_http_headers(asgi_resp.headers)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def getcode(self):
        return self._status

    def read(self):
        return self._body


def test_result_classifies_real_asgi_raw_export_responses(monkeypatch, tmp_path, capsys):
    """Real FastAPI raw export responses map to accurate CLI exit codes and messages."""
    app = FastAPI()
    app.include_router(views.router)
    client = TestClient(app)

    ready_cache = tmp_path / "ready"
    ready_cache.mkdir()
    (ready_cache / "llm_summary.txt").write_text("Summary body text", encoding="utf-8")

    empty_cache = tmp_path / "empty"
    empty_cache.mkdir()

    scenarios = {
        "vt-failed": {
            "status": "failed",
            "cache_dir": str(empty_cache),
            "title": "Failed",
        },
        "vt-read-err": {
            "status": "success",
            "cache_dir": str(empty_cache),
            "title": "ReadErr",
        },
        "vt-artifact-missing": {
            "status": "success",
            "artifact_snapshot": {},
            "cache_dir": str(empty_cache),
            "title": "NoSummary",
        },
        "vt-cache-missing": {
            "status": "success",
            "cache_dir": str(tmp_path / "missing-dir"),
            "title": "NoCache",
        },
        "vt-cleaned": {
            "status": "file_cleaned",
            "cache_dir": str(empty_cache),
            "title": "Cleaned",
        },
        "vt-processing": {
            "status": "processing",
            "cache_dir": str(empty_cache),
            "title": "Processing",
        },
        "vt-ready": {
            "status": "success",
            "artifact_snapshot": {"llm_summary": "Summary body text"},
            "cache_dir": str(ready_cache),
            "title": "Ready",
            "platform": "youtube",
            "url": "https://fixture.invalid/watch?v=1",
        },
    }

    fake_resolver = MagicMock()
    fake_resolver.get_view_data_by_token.side_effect = lambda token: scenarios.get(token)

    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_BASE_URL", "http://fixture.invalid")
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_TOKEN", "sk-fixture-token")
    skill = _load_skill()

    def asgi_urlopen(req, timeout=None):
        parsed = urlparse(req.full_url)
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        asgi_resp = client.request(
            req.get_method(),
            target,
            headers=dict(req.header_items()),
            content=req.data,
        )
        if asgi_resp.status_code >= 400:
            raise urlerror.HTTPError(
                req.full_url,
                asgi_resp.status_code,
                "error",
                hdrs=_to_http_headers(asgi_resp.headers),
                fp=io.BytesIO(asgi_resp.content),
            )
        return _AsgiResponse(asgi_resp)

    monkeypatch.setattr(skill.urlrequest, "urlopen", asgi_urlopen)

    with patch.object(views, "ViewTokenResolver", return_value=fake_resolver):
        # 1. Business task failure (500 + X-VTA-Error-Code: task_failed) -> exit 1
        rc_failed = skill.main(["result", "vt-failed", "--type", "summary"])
        err_failed = capsys.readouterr().err
        assert rc_failed == 1
        assert "[business]" in err_failed

        # 2. Server internal read error (500 + X-VTA-Error-Code: export_read_failed) -> exit 2
        with patch.object(
            views, "_read_export_content", side_effect=OSError("disk error")
        ):
            rc_read_err = skill.main(["result", "vt-read-err", "--type", "summary"])
        err_read_err = capsys.readouterr().err
        assert rc_read_err == 2
        assert "[transport]" in err_read_err

        # 3. Invalid view_token 404 -> exit 1, identifies invalid/expired view_token
        rc_unknown = skill.main(["result", "vt-unknown", "--type", "summary"])
        err_unknown = capsys.readouterr().err
        assert rc_unknown == 1
        assert "view_token 无效或已过期" in err_unknown

        # 4. Missing artifact 404 -> exit 1, must NOT claim view_token is invalid
        rc_artifact = skill.main(["result", "vt-artifact-missing", "--type", "summary"])
        err_artifact = capsys.readouterr().err
        assert rc_artifact == 1
        assert "view_token 无效或已过期" not in err_artifact
        assert "summary" in err_artifact

        # 5. A dangling cache row is now a storage failure, not business 404.
        from video_transcript_api.errors import StorageReadError

        with patch.object(fake_resolver, "get_view_data_by_token", side_effect=StorageReadError(retryable=True)):
            rc_cache = skill.main(["result", "vt-cache-missing", "--type", "summary"])
        err_cache = capsys.readouterr().err
        assert rc_cache == 2
        assert "[transport]" in err_cache
        assert "view_token 无效或已过期" not in err_cache

        # 6. File cleaned 410 -> exit 1
        rc_cleaned = skill.main(["result", "vt-cleaned", "--type", "summary"])
        assert rc_cleaned == 1
        capsys.readouterr()

        # 7. Still processing 202 -> exit 0
        rc_proc = skill.main(["result", "vt-processing", "--type", "summary"])
        assert rc_proc == 0
        capsys.readouterr()

        # 8. Ready 200 -> exit 0 + text
        rc_ready = skill.main(["result", "vt-ready", "--type", "summary"])
        out_ready = capsys.readouterr().out
        assert rc_ready == 0
        assert "Summary body text" in out_ready

    # 9. Unstructured proxy/upstream 500 without X-VTA-Error-Code -> exit 2
    def _unstructured_500(req, timeout=None):
        raise urlerror.HTTPError(
            req.full_url,
            500,
            "Internal Server Error",
            hdrs=http.client.HTTPMessage(),
            fp=io.BytesIO(b"<html>500 Internal Server Error</html>"),
        )

    monkeypatch.setattr(skill.urlrequest, "urlopen", _unstructured_500)
    rc_proxy_500 = skill.main(["result", "vt-any", "--type", "summary"])
    err_proxy_500 = capsys.readouterr().err
    assert rc_proxy_500 == 2
    assert "[transport]" in err_proxy_500


def test_history_rejects_processing_status_before_http(monkeypatch, capsys):
    """CLI rejects --status processing with zero HTTP requests and accepts all/success/failed."""
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_BASE_URL", "http://fixture.invalid")
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_TOKEN", "sk-fixture-token")
    skill = _load_skill()

    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        msg = http.client.HTTPMessage()
        msg.add_header("Content-Type", "application/json")

        class _OkResp:
            headers = msg

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def getcode(self):
                return 200

            def read(self):
                return b'{"code": 200, "data": {"items": [], "total": 0}}'

        return _OkResp()

    monkeypatch.setattr(skill.urlrequest, "urlopen", fake_urlopen)

    rc_bad = skill.main(["history", "--status", "processing"])
    err_bad = capsys.readouterr().err
    assert rc_bad == 3
    assert calls == []
    assert "all" in err_bad and "success" in err_bad and "failed" in err_bad

    for allowed in ("all", "success", "failed"):
        calls.clear()
        rc_ok = skill.main(["history", "--status", allowed, "--format", "json"])
        capsys.readouterr()
        assert rc_ok == 0
        assert len(calls) == 1
        assert f"status={allowed}" in calls[0]
