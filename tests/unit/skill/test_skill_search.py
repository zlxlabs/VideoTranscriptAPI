"""CLI search subcommand: argument checks, query mapping, and output."""

from __future__ import annotations

import http.client
import importlib.util
import io
import json
from pathlib import Path
from urllib import error as urlerror
from urllib.parse import urlparse

import pytest

_SKILL_SCRIPT = (
    Path(__file__).resolve().parents[3] / "skill" / "scripts" / "videotranscript.py"
)


def _load_skill():
    spec = importlib.util.spec_from_file_location("skill_search_test", _SKILL_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def skill(monkeypatch):
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_BASE_URL", "http://api.example")
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_TOKEN", "sk-test")
    monkeypatch.setenv("VIDEO_TRANSCRIPT_API_PUBLIC_URL", "http://public.example")
    return _load_skill()


def _install(monkeypatch, skill, status, body):
    calls = []

    def urlopen(req, timeout=None):
        calls.append(req)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        if status >= 400:
            raise urlerror.HTTPError(
                req.full_url,
                status,
                "error",
                hdrs=http.client.HTTPMessage(),
                fp=io.BytesIO(raw),
            )

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def getcode(self):
                return status

            def read(self):
                return raw

        return _Resp()

    monkeypatch.setattr(skill.urlrequest, "urlopen", urlopen)
    return calls


def _payload():
    return {
        "code": 200,
        "message": "ok",
        "data": {
            "items": [{
                "task_id": "t1",
                "view_token": "vt-1",
                "title": "GPU Talk",
                "author": "Ada",
                "platform": "youtube",
                "request_time_display": "2026-01-02 08:00:00",
                "matched_in": ["summary", "title"],
                "snippet": "costs fell after planning",
            }],
            "total": 1,
            "limit": 20,
            "offset": 0,
            "has_more": False,
            "query": "gpu",
            "coverage": {
                "scope": "all",
                "scanned_tasks": 3,
                "total_candidates": 9,
                "truncated": True,
                "unreadable_tasks": 2,
                "missing_content_tasks": 1,
            },
        },
    }


def test_blank_query_and_bad_args_do_not_call_http(skill, monkeypatch, capsys):
    calls = _install(monkeypatch, skill, 200, _payload())
    assert skill.main(["search", "   "]) == 3
    err = capsys.readouterr().err
    assert "[config]" in err
    assert "blank" in err
    assert calls == []

    assert skill.main(["search", "gpu", "--scope", "transcript"]) == 3
    err = capsys.readouterr().err
    assert "meta" in err and "summary" in err and "calibrated" in err and "all" in err
    assert skill.main(["search", "gpu", "--limit", "101"]) == 3
    assert skill.main(["search", "gpu", "--limit", "0"]) == 3
    assert skill.main(["search", "gpu", "--offset", "-1"]) == 3
    assert calls == []


def test_query_mapping_uses_search_endpoint(skill, monkeypatch, capsys):
    calls = _install(monkeypatch, skill, 200, _payload())
    rc = skill.main([
        "search", "  gpu  ",
        "--scope", "summary",
        "--platform", "youtube",
        "--author", "Ada,Grace",
        "--start", "2026-01-01",
        "--end", "2026-01-31",
        "--limit", "5",
        "--offset", "2",
        "--format", "json",
    ])
    assert rc == 0
    assert len(calls) == 1
    parsed = urlparse(calls[0].full_url)
    assert calls[0].get_method() == "POST"
    assert parsed.path == "/api/search"
    assert parsed.query == ""
    assert "q=" not in calls[0].full_url
    body = json.loads(calls[0].data.decode("utf-8"))
    assert body == {
        "q": "gpu",
        "scope": "summary",
        "platform": "youtube",
        "author": "Ada,Grace",
        "start_date": "2026-01-01",
        "end_date": "2026-01-31",
        "limit": 5,
        "offset": 2,
    }
    emitted = json.loads(capsys.readouterr().out)
    assert emitted["data"]["items"][0]["view_token"] == "vt-1"


def test_markdown_shows_coverage_snippet_and_fetch_hint(skill, monkeypatch, capsys):
    calls = _install(monkeypatch, skill, 200, _payload())
    assert skill.main(["search", "gpu"]) == 0
    out = capsys.readouterr().out
    parsed = urlparse(calls[0].full_url)
    assert calls[0].get_method() == "POST"
    assert parsed.path == "/api/search"
    assert parsed.query == ""
    body = json.loads(calls[0].data.decode("utf-8"))
    assert body["q"] == "gpu"
    assert body["scope"] == "all"
    assert body["limit"] == 20
    assert body["offset"] == 0
    assert "命中 1" in out
    assert "截断" in out
    assert "不可读" in out
    assert "GPU Talk" in out
    assert "youtube" in out
    assert "Ada" in out
    assert "summary" in out
    assert "costs fell after planning" in out
    assert "[http://public.example/view/vt-1](http://public.example/view/vt-1)" in out
    assert "result vt-1 --type summary|calibrated" in out
    assert "http://api.example/view/" not in out


def test_http_errors_map_to_exit_codes(skill, monkeypatch, capsys):
    cases = (
        (400, 1, "[business]"),
        (422, 1, "[business]"),
        (401, 2, "[transport]"),
        (403, 2, "[transport]"),
        (500, 2, "[transport]"),
        (503, 2, "[transport]"),
    )
    for status, exit_code, marker in cases:
        calls = _install(monkeypatch, skill, status, {"detail": "x", "error_code": "search_unavailable"})
        rc = skill.main(["search", "gpu"])
        err = capsys.readouterr().err
        assert rc == exit_code
        assert marker in err
        assert len(calls) == 1
