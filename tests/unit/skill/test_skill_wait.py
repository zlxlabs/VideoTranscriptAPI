"""Tests for the skill CLI `wait` subcommand (notify-redesign C3).

These tests assert what the script actually puts on the wire: the HTTP
method, full URL (path + query), and the client-side timeout passed to
urlopen -- not internal helper functions. urllib is intercepted at the
module boundary the script itself uses (urllib.request.urlopen).

All console output must be in English only (no emoji, no Chinese).
"""

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

_SKILL_SCRIPT = (
    Path(__file__).resolve().parents[3] / "skill" / "scripts" / "videotranscript.py"
)


def _load_skill_module():
    spec = importlib.util.spec_from_file_location(
        "videotranscript_skill_under_test", _SKILL_SCRIPT
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeResponse:
    """Minimal urllib response: context manager returning a JSON body."""

    def __init__(self, status_code, payload):
        self._status_code = status_code
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def getcode(self):
        return self._status_code

    def read(self):
        return self._body


def _resp_processing():
    """Real server shape: HTTP layer stays 200; business code lives in body.code."""
    return _FakeResponse(
        200,
        {"code": 202, "message": "任务处理中", "data": {"status": "processing"}},
    )


def _resp_success():
    return _FakeResponse(
        200,
        {
            "code": 200,
            "message": "查询成功",
            "data": {"status": "success", "view_token": "vt-1"},
        },
    )


def _resp_failed():
    return _FakeResponse(
        200,
        {
            "code": 500,
            "message": "任务失败",
            "data": {"status": "failed", "error": "ASR timeout"},
        },
    )


@pytest.fixture()
def skill(monkeypatch):
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_BASE_URL", "http://skill-test.local")
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_TOKEN", "sk-skill-test-token")
    return _load_skill_module()


@pytest.fixture()
def http(monkeypatch):
    """Intercept urlopen; record every request the script emits.

    state.calls -- list of {"url", "method", "timeout"} dicts.
    state.queue -- scripted responses; when empty, a 202 processing body is
    returned (so timeout tests can spin without an endless script).
    """
    state = SimpleNamespace(calls=[], queue=[])

    def fake_urlopen(req, timeout=None):
        state.calls.append(
            {"url": req.full_url, "method": req.get_method(), "timeout": timeout}
        )
        if state.queue:
            return state.queue.pop(0)
        return _resp_processing()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return state


def _query_of(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


class TestWaitSendsLongPollRequests:
    def test_each_request_carries_wait_query_and_generous_timeout(self, skill, http):
        http.queue.append(_resp_processing())
        http.queue.append(_resp_success())
        exit_code = skill.main(["wait", "task-1", "--format", "json"])

        assert exit_code == 0
        assert len(http.calls) == 2
        for call in http.calls:
            parsed = urlparse(call["url"])
            assert parsed.path == "/api/task/task-1"
            assert call["method"] == "GET"
            # Server-side wait slice per request.
            assert _query_of(call["url"])["wait"] == "30"
            # Client HTTP timeout must exceed the per-request wait.
            assert call["timeout"] > int(_query_of(call["url"])["wait"])

    def test_bearer_token_sent_on_wait_requests(self, skill, http):
        http.queue.append(_resp_success())
        skill.main(["wait", "task-1", "--format", "json"])

        req_headers = skill._auth_headers()
        assert req_headers["Authorization"] == "Bearer sk-skill-test-token"
        assert http.calls[0]["url"].startswith("http://skill-test.local/api/task/")


class TestWaitTermination:
    def test_terminal_on_first_call_asks_server_once(self, skill, http):
        http.queue.append(_resp_success())
        exit_code = skill.main(["wait", "task-1", "--format", "json"])

        assert exit_code == 0
        assert len(http.calls) == 1

    def test_failed_task_exits_1(self, skill, http, capsys):
        http.queue.append(_resp_failed())
        exit_code = skill.main(["wait", "task-1", "--format", "json"])
        out = json.loads(capsys.readouterr().out)

        assert exit_code == 1
        assert out["task_status"] == "failed"

    def test_missing_task_raises_business_error(self, skill, http):
        http.queue.append(
            _FakeResponse(
                404,
                {"detail": "Task not found", "error_code": "task_id_not_found"},
            )
        )
        exit_code = skill.main(["wait", "task-1", "--format", "json"])

        assert exit_code == 1
        assert len(http.calls) == 1

    def test_invalid_timeout_is_config_error(self, skill, http):
        assert skill.main(["wait", "task-1", "--timeout", "0"]) == 3
        assert http.calls == []


class TestWaitTimeout:
    def test_timeout_reports_current_status_and_exit_1(self, skill, http, capsys):
        # No scripted responses: every call gets 202 processing until the
        # total timeout expires (kept small so the test stays fast).
        exit_code = skill.main(
            ["wait", "task-1", "--format", "json", "--timeout", "1"]
        )
        out = json.loads(capsys.readouterr().out)

        assert exit_code == 1
        assert out["task_status"] == "processing"
        assert out["timed_out"] is True
        assert len(http.calls) >= 1

    def test_success_before_timeout_is_not_timed_out(self, skill, http, capsys):
        http.queue.append(_resp_success())
        exit_code = skill.main(
            ["wait", "task-1", "--format", "json", "--timeout", "5"]
        )
        out = json.loads(capsys.readouterr().out)

        assert exit_code == 0
        assert out["task_status"] == "success"
        assert out["timed_out"] is False


class TestWaitMarkdownOutput:
    def test_markdown_mentions_final_status(self, skill, http, capsys):
        http.queue.append(_resp_success())
        exit_code = skill.main(["wait", "task-1"])
        out = capsys.readouterr().out

        assert exit_code == 0
        assert "success" in out


def test_real_asgi_task_status_and_wait_render_real_fields(monkeypatch, capsys):
    """Feed real FastAPI GET /api/task/{task_id} responses into CLI status and wait."""
    import http.client
    import io
    from unittest.mock import MagicMock, patch
    from urllib import error as urlerror

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from video_transcript_api.api.context import install_api_error_handlers
    from video_transcript_api.api.routes import task_status_view, tasks
    from video_transcript_api.api.services.transcription import verify_token

    app = FastAPI()
    install_api_error_handlers(app)
    app.include_router(tasks.router)

    async def _fake_verify_token():
        return {"user_id": "test-user", "api_key": "sk-test", "wechat_webhook": None}

    app.dependency_overrides[verify_token] = _fake_verify_token

    rows = {
        "task-queued": {
            "task_id": "task-queued",
            "view_token": "vt-q",
            "status": "queued",
            "title": "Queued Title",
            "author": "Alice",
            "platform": "youtube",
            "completed_at": None,
            "progress": {"stage": "queued", "stage_state": "running"},
            "error_message": None,
        },
        "task-processing": {
            "task_id": "task-processing",
            "view_token": "vt-p",
            "status": "processing",
            "title": "Processing Title",
            "author": "Bob",
            "platform": "bilibili",
            "completed_at": None,
            "progress": {"stage": "asr", "stage_state": "running"},
            "error_message": None,
        },
        "task-calibrating": {
            "task_id": "task-calibrating",
            "view_token": "vt-c",
            "status": "calibrating",
            "title": "Calibrating Title",
            "author": "Carol",
            "platform": "xiaoyuzhou",
            "completed_at": None,
            "progress": {"stage": "llm_calibration", "stage_state": "running"},
            "error_message": None,
        },
        "task-success": {
            "task_id": "task-success",
            "view_token": "vt-s",
            "status": "success",
            "title": "Real Success Title",
            "author": "Dave",
            "platform": "youtube",
            "completed_at": "2026-12-13T10:00:00Z",
            "progress": None,
            "error_message": None,
        },
        "task-failed": {
            "task_id": "task-failed",
            "view_token": "vt-f",
            "status": "failed",
            "title": "Failed Title",
            "author": "Eve",
            "platform": "douyin",
            "completed_at": "2026-12-13T10:01:00Z",
            "progress": None,
            "error_message": "LLM calibration failed",
        },
    }

    mock_cache = MagicMock()
    mock_cache.get_task_by_id.side_effect = lambda tid: rows.get(tid)
    mock_audit = MagicMock()

    client = TestClient(app)
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_BASE_URL", "http://fixture.invalid")
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_TOKEN", "sk-fixture-token")
    mod = _load_skill_module()

    def _to_http_headers(hdrs):
        msg = http.client.HTTPMessage()
        for k, v in hdrs.multi_items():
            msg.add_header(k, v)
        return msg

    class _AsgiUrlopenResponse:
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
        return _AsgiUrlopenResponse(asgi_resp)

    monkeypatch.setattr(mod.urlrequest, "urlopen", asgi_urlopen)
    monkeypatch.setattr(task_status_view, "TASK_WAIT_POLL_INTERVAL_SECONDS", 0.05)

    with patch.object(task_status_view, "cache_manager", mock_cache), patch.object(
        task_status_view, "audit_logger", mock_audit
    ):
        # queued
        assert mod.main(["status", "task-queued"]) == 0
        out_q = capsys.readouterr().out
        assert "queued" in out_q
        assert "Queued Title" in out_q
        assert '"stage": "queued"' in out_q

        # processing
        assert mod.main(["status", "task-processing"]) == 0
        out_p = capsys.readouterr().out
        assert "processing" in out_p
        assert "Processing Title" in out_p
        assert '"stage": "asr"' in out_p

        # calibrating: must render progress and wait must not treat it as terminal
        assert mod.main(["status", "task-calibrating"]) == 0
        out_c = capsys.readouterr().out
        assert "calibrating" in out_c
        assert "Calibrating Title" in out_c
        assert "llm_calibration" in out_c

        assert mod.main(["wait", "task-calibrating", "--timeout", "1"]) == 1
        out_cw = capsys.readouterr().out
        assert "calibrating" in out_cw
        assert "llm_calibration" in out_cw

        # success: must render real title, author, platform, completed_at, view_token
        assert mod.main(["status", "task-success"]) == 0
        out_s = capsys.readouterr().out
        assert "Real Success Title" in out_s
        assert "Dave" in out_s
        assert "youtube" in out_s
        assert "2026-12-13T10:00:00Z" in out_s
        assert "vt-s" in out_s
        assert "video_title" not in out_s

        # failed
        assert mod.main(["status", "task-failed"]) == 1
        out_f = capsys.readouterr().out
        assert "failed" in out_f
        assert "LLM calibration failed" in out_f

        # missing -> 404 -> exit 1
        assert mod.main(["status", "task-missing"]) == 1
        err_m = capsys.readouterr().err
        assert "task-missing" in err_m
