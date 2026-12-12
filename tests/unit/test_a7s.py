"""Unit tests for A7s analytics integration (head tags, proxy routes, AI crawler middleware).

All console output must be pure English (no emoji, no Chinese).
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import gzip
import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from loguru import logger as loguru_logger

from video_transcript_api.api import a7s
from video_transcript_api.api.app import create_app
from video_transcript_api.api.context import get_static_dir, get_templates
from video_transcript_api.api.routes import views as views_mod
from video_transcript_api.utils.rendering.home_page import render_home_html


def _minimal_llm_config() -> dict:
    return {
        "api_key": "test-llm-key",
        "base_url": "http://127.0.0.1:1/v1",
        "calibrate_model": "test-calibrate-model",
        "summary_model": "test-summary-model",
    }


def _minimal_config(tmp_path: Path) -> dict:
    return {
        "api": {"host": "127.0.0.1", "port": 8000, "auth_token": "test-token"},
        "concurrent": {"max_workers": 1, "queue_size": 2, "llm_max_workers": 1},
        "storage": {
            "cache_dir": str(tmp_path / "cache"),
            "workspace_dir": str(tmp_path / "workspace"),
            "temp_dir": str(tmp_path / "temp"),
            "audit_db": str(tmp_path / "audit.db"),
        },
        "web": {"base_url": "http://localhost:8000"},
        "llm": _minimal_llm_config(),
        "log": {"file": str(tmp_path / "app.log")},
    }


def _extract_head(html: str) -> str:
    match = re.search(r"<head\b[^>]*>(.*?)</head>", html, flags=re.IGNORECASE | re.DOTALL)
    assert match is not None, "HTML document is missing a <head> section"
    return match.group(1)


def _assert_a7s_tags_in_head(html: str) -> None:
    head = _extract_head(html)
    lines = a7s.render_a7s_head_snippet("s_test_site").splitlines()
    assert len(lines) == 2
    for line in lines:
        assert line in head, f"Missing expected A7s script tag in <head>: {line}"
    assert 'data-site="s_test_site"' in head
    assert 'data-api="/api/event"' in head
    assert 'src="/js/a7s.js"' in head
    for attr in (
        "data-scroll-depth",
        "data-outbound-links",
        "data-file-downloads",
        "data-form-submissions",
        "data-hash-routing",
    ):
        assert attr in head


def _patch_upstream_transport(monkeypatch, handler):
    """Route a7s upstream httpx.AsyncClient calls through a mock transport."""
    seen_timeouts: list[object] = []
    real_async_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def _factory(*args, **kwargs):
        if "transport" not in kwargs:
            seen_timeouts.append(kwargs.get("timeout"))
            kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(a7s.httpx, "AsyncClient", _factory)
    return seen_timeouts


@contextmanager
def _capture_warning_logs():
    records: list[str] = []
    sink_id = loguru_logger.add(lambda msg: records.append(str(msg)), level="WARNING")
    try:
        yield records
    finally:
        try:
            loguru_logger.remove(sink_id)
        except ValueError:
            pass


@pytest.fixture
def warning_logs():
    with _capture_warning_logs() as records:
        yield records


@pytest.fixture
def app_client(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("A7S_SITE_KEY", "s_test_site")
    config = _minimal_config(tmp_path)
    app = create_app(config_loader=lambda: config, start_background=False)
    with TestClient(app) as client:
        yield app, client


class TestA7sHeadSnippets:
    def test_default_disabled_for_pages_and_proxy_routes(self, app_client, monkeypatch):
        _app, client = app_client
        monkeypatch.delenv("A7S_SITE_KEY", raising=False)
        calls = []
        _patch_upstream_transport(monkeypatch, lambda req: calls.append(req))
        for path in ("/", "/add_task_by_web", "/static/index.html", "/static/history.html"):
            response = client.get(path)
            assert response.status_code == 200
            assert "window.a7s" not in _extract_head(response.text)
        template = views_mod.templates.env.get_template("error.html").render(message="Not found")
        export = views_mod._build_page_html(
            {"title": "Export", "platform": "youtube", "url": "https://example.com"},
            "calibrated", "<p>Text</p>",
        )
        assert "window.a7s" not in _extract_head(template)
        assert "window.a7s" not in _extract_head(export)
        assert client.get("/js/a7s.js").status_code == 404
        assert client.post("/api/event", content=b"{}").status_code == 404
        assert calls == []

    def test_invalid_site_key_is_rejected_without_logging_value(self, app_client, monkeypatch, warning_logs):
        _app, client = app_client
        invalid = 'invalid-secret-<script>'
        monkeypatch.setenv("A7S_SITE_KEY", invalid)
        assert a7s.get_a7s_site_key() == ""
        assert a7s.render_a7s_head_snippet() == ""
        assert a7s.render_a7s_head_snippet(invalid) == ""
        assert client.get("/js/a7s.js").status_code == 404
        assert client.post("/api/event", content=b"{}").status_code == 404
        assert any("A7S-SITE-KEY-INVALID" in line for line in warning_logs)
        assert all(invalid not in line for line in warning_logs)

    def test_injection_uses_first_case_insensitive_head_and_static_cache(self, app_client, monkeypatch):
        _app, client = app_client
        html = "<HEAD></HEAD><head></head>"
        injected = a7s.inject_a7s_head(html, "s_test_site")
        assert injected.index('data-site="s_test_site"') < injected.index("</HEAD>")
        assert a7s.inject_a7s_head(html, "") == html
        monkeypatch.delenv("A7S_SITE_KEY", raising=False)
        original = client.get("/static/history.html")
        assert client.get("/static/history.html", headers={"If-None-Match": original.headers["etag"]}).status_code == 304
        monkeypatch.setenv("A7S_SITE_KEY", " s_test_site ")
        enabled = client.get("/static/history.html", headers={"If-None-Match": original.headers["etag"]})
        assert enabled.status_code == 200
        assert enabled.headers["cache-control"] == "no-cache"
        _assert_a7s_tags_in_head(enabled.text)

    def test_all_five_html_entries_render_a7s_tags_in_head(self, app_client):
        _app, client = app_client

        # 1. Home page (home_page.py + GET /)
        home_html = render_home_html()
        _assert_a7s_tags_in_head(home_html)
        home_resp = client.get("/")
        assert home_resp.status_code == 200
        _assert_a7s_tags_in_head(home_resp.text)

        # 2. Submit page (src/web/static/index.html + /add_task_by_web + /static/index.html)
        index_html = (get_static_dir() / "index.html").read_text(encoding="utf-8")
        assert 'src="/js/a7s.js"' not in index_html
        assert client.get("/add_task_by_web").status_code == 200
        _assert_a7s_tags_in_head(client.get("/add_task_by_web").text)
        _assert_a7s_tags_in_head(client.get("/static/index.html").text)

        # 3. History page (src/web/static/history.html + /static/history.html)
        history_html = (get_static_dir() / "history.html").read_text(encoding="utf-8")
        assert 'src="/js/a7s.js"' not in history_html
        _assert_a7s_tags_in_head(client.get("/static/history.html").text)

        # 4. Jinja base.html and all child templates (transcript/processing/cleaned/error)
        templates = get_templates()
        base_source = (Path(templates.env.loader.searchpath[0]) / "base.html").read_text(
            encoding="utf-8"
        )
        assert "a7s_head_snippet()" in base_source
        for template_name, ctx in (
            (
                "transcript.html",
                {
                    "title": "Sample",
                    "author": "Author",
                    "url": "https://example.com",
                    "created_at_display": "2026-12-12 10:00",
                    "platform": "youtube",
                    "summary_html": "<p>Summary</p>",
                    "calibrated_html": "<p>Body</p>",
                    "use_speaker_recognition": False,
                    "view_token": "tok-1",
                    "stats": {
                        "original_length": 10,
                        "calibrated_length": 10,
                        "summary_length": 7,
                    },
                    "llm_config": None,
                },
            ),
            ("processing.html", {"title": "Sample", "page_title": "Processing"}),
            ("cleaned.html", {"title": "Sample"}),
            ("error.html", {"message": "Not found"}),
        ):
            rendered = views_mod.templates.env.get_template(template_name).render(**ctx)
            _assert_a7s_tags_in_head(rendered)

        # 5. Pure HTML export page (_build_page_html in views.py)
        export_html = views_mod._build_page_html(
            {"title": "Export Title", "platform": "youtube", "url": "https://example.com"},
            "calibrated",
            "<p>Exported content</p>",
        )
        _assert_a7s_tags_in_head(export_html)


class TestA7sHelpers:
    @pytest.mark.parametrize(
        "ua",
        [
            "GPTBot/1.0",
            "ChatGPT-User",
            "OAI-SearchBot/1.0 (+https://openai.com/searchbot)",
            "ClaudeBot/1.0",
            "anthropic-ai",
            "PerplexityBot/1.0",
            "GoogleOther",
            "Bytespider",
            "meta-externalagent/1.1",
            "MistralAI-User/1.0",
            "cohere-ai",
            "DeepSeekBot/1.0",
            "curl/8.4.0",
            "python-httpx/0.28.1",
            "Wget/1.21.4",
            "Go-http-client/1.1",
            "Java/17.0.1",
            "okhttp/4.12.0",
            "axios/1.7.2",
            "undici",
            "Mozilla/5.0 HeadlessChrome/120.0.0.0",
            "facebookexternalhit/1.1 preview",
        ],
    )
    def test_is_automated_user_agent_matches_crawlers(self, ua: str):
        assert a7s.is_automated_user_agent(ua) is True

    @pytest.mark.parametrize(
        "ua",
        [
            "",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0",
        ],
    )
    def test_is_automated_user_agent_ignores_browsers(self, ua: str):
        assert a7s.is_automated_user_agent(ua) is False

    @pytest.mark.parametrize(
        "path",
        [
            "/js/a7s.js",
            "/api/event",
            "/static/index.html",
            "/static/css/styles.css",
            "/sw.js",
            "/i18n.js",
            "/assets/chunk.mjs",
            "/assets/app.css",
            "/assets/app.js.map",
            "/og/token.png",
            "/og/token.PNG?v=123",
            "/img/a.jpg",
            "/img/a.jpeg",
            "/img/a.gif",
            "/img/a.webp",
            "/img/a.avif",
            "/img/a.svg",
            "/favicon.ico",
            "/fonts/a.woff",
            "/fonts/a.woff2",
            "/fonts/a.ttf",
            "/media/a.mp4",
            "/media/a.webm",
        ],
    )
    def test_is_static_asset_path_skips_assets_and_proxy_routes(self, path: str):
        assert a7s.is_static_asset_path(path) is True

    @pytest.mark.parametrize(
        "path",
        [
            "/",
            "/robots.txt",
            "/sitemap.xml",
            "/llms.txt",
            "/add_task_by_web",
            "/view/abc123",
            "/view/abc123?raw=calibrated",
            "/export/abc123/calibrated",
        ],
    )
    def test_is_static_asset_path_keeps_pages_and_crawler_files(self, path: str):
        assert a7s.is_static_asset_path(path) is False


class TestA7sProxyRoutes:
    @pytest.mark.parametrize("route,marker", [
        ("/js/a7s.js", "A7S-SCRIPT-PROXY-DEGRADED"),
        ("/api/event", "A7S-EVENT-PROXY-FAILED"),
    ])
    def test_proxy_requests_identity_and_rejects_compressed_upstream(
        self, app_client, monkeypatch, warning_logs, route, marker
    ):
        _app, client = app_client
        requests = []
        consumed = []
        closed = []

        class CompressedStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                consumed.append(True)
                yield gzip.compress(b"x" * 100000)

            async def aclose(self):
                closed.append(True)

        def handler(request):
            requests.append(request)
            return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=CompressedStream())

        _patch_upstream_transport(monkeypatch, handler)
        response = client.get(route) if route == "/js/a7s.js" else client.post(route, content=b"{}")
        assert response.status_code == (200 if route == "/js/a7s.js" else 204)
        if route == "/js/a7s.js":
            assert response.text == a7s.A7S_SCRIPT_DEGRADED_BODY
        assert requests[0].headers["accept-encoding"] == "identity"
        assert consumed == []
        assert closed == [True]
        assert any(marker in line for line in warning_logs)

    @pytest.mark.parametrize("route,limit,marker", [
        ("/js/a7s.js", 256 * 1024, "A7S-SCRIPT-PROXY-DEGRADED"),
        ("/api/event", 64 * 1024, "A7S-EVENT-PROXY-FAILED"),
    ])
    @pytest.mark.parametrize("declared_length", [True, False])
    def test_proxy_rejects_oversized_upstream_response(
        self, app_client, monkeypatch, warning_logs, route, limit, marker, declared_length
    ):
        _app, client = app_client
        consumed = []
        closed = []

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for chunk in (b"x" * limit, b"y" * 16384, b"unread"):
                    consumed.append(len(chunk))
                    yield chunk

            async def aclose(self):
                closed.append(True)

        def handler(request):
            headers = {"Content-Length": str(limit + 1)} if declared_length else {}
            return httpx.Response(200, headers=headers, stream=Stream())

        _patch_upstream_transport(monkeypatch, handler)
        response = client.get(route) if route == "/js/a7s.js" else client.post(route, content=b"{}")
        assert response.status_code == (200 if route == "/js/a7s.js" else 204)
        if route == "/js/a7s.js":
            assert response.text == a7s.A7S_SCRIPT_DEGRADED_BODY
            assert response.headers["cache-control"] == "no-store"
            assert client.get(route).text == a7s.A7S_SCRIPT_DEGRADED_BODY
        assert any(marker in line for line in warning_logs)
        assert consumed == ([] if declared_length else [limit, 16384])
        assert closed == [True]

    def test_total_upstream_deadlines_cover_all_three_calls(self, tmp_path, monkeypatch):
        monkeypatch.setenv("A7S_SITE_KEY", "s_test_site")
        monkeypatch.setenv("A7S_SECRET_KEY", "sk_test_timeout")
        monkeypatch.setattr(a7s, "A7S_PROXY_TIMEOUT_SECONDS", 0.05)
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)
        calls = []

        async def scenario():
            class SlowStream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield b"first chunk"
                    await asyncio.Event().wait()

            async def handler(request):
                calls.append(str(request.url))
                if str(request.url) == a7s.A7S_COLLECT_URL:
                    await asyncio.Event().wait()
                return httpx.Response(200, stream=SlowStream())

            _patch_upstream_transport(monkeypatch, handler)
            async with app.router.lifespan_context(app):
                with _capture_warning_logs() as logs:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        script = await asyncio.wait_for(client.get("/js/a7s.js"), timeout=1)
                        assert script.text == a7s.A7S_SCRIPT_DEGRADED_BODY
                        event = await asyncio.wait_for(client.post("/api/event", content=b"{}"), timeout=1)
                        assert event.status_code == 204
                        assert (await client.get("/robots.txt", headers={"User-Agent": "GPTBot"})).status_code == 200
                        await asyncio.wait_for(asyncio.gather(*list(a7s._BACKGROUND_TASKS)), timeout=1)
                    for marker in ("A7S-SCRIPT-PROXY-DEGRADED", "A7S-EVENT-PROXY-FAILED", "A7S-COLLECT-FAILED"):
                        assert any(marker in line and "TimeoutError" in line for line in logs)

        asyncio.run(scenario())
        assert calls == [a7s.A7S_SCRIPT_URL, a7s.A7S_EVENT_URL, a7s.A7S_COLLECT_URL]

    def test_proxy_routes_hidden_from_openapi_schema(self, app_client):
        app, _client = app_client
        schema_paths = app.openapi()["paths"]
        assert "/js/a7s.js" not in schema_paths
        assert "/api/event" not in schema_paths

    def test_script_proxy_fetches_and_caches_within_ttl(self, app_client, monkeypatch):
        _app, client = app_client
        calls: list[httpx.Request] = []
        clock = [1000.0]

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(
                200, headers={"Content-Encoding": "identity"},
                stream=httpx.ByteStream(b"window.__a7s_loaded=1;"),
            )

        timeouts = _patch_upstream_transport(monkeypatch, handler)
        monkeypatch.setattr(a7s.time, "monotonic", lambda: clock[0])

        first = client.get("/js/a7s.js")
        assert first.status_code == 200
        assert first.text == "window.__a7s_loaded=1;"
        assert "application/javascript" in first.headers["content-type"]
        assert first.headers["cache-control"] == "public, max-age=3600"
        assert len(calls) == 1
        assert str(calls[0].url) == a7s.A7S_SCRIPT_URL
        assert calls[0].headers["accept-encoding"] == "identity"
        assert timeouts == [a7s.A7S_PROXY_TIMEOUT_SECONDS]

        # Within TTL: served from cache without touching upstream.
        clock[0] += 1800.0
        second = client.get("/js/a7s.js")
        assert second.status_code == 200
        assert second.text == "window.__a7s_loaded=1;"
        assert len(calls) == 1

        # After TTL: refetches upstream.
        clock[0] += 1801.0
        third = client.get("/js/a7s.js")
        assert third.status_code == 200
        assert len(calls) == 2

    def test_script_proxy_degrades_on_upstream_error_and_recovers(
        self, app_client, monkeypatch, warning_logs
    ):
        _app, client = app_client
        attempt = [0]
        clock = [1000.0]

        def handler(request: httpx.Request) -> httpx.Response:
            attempt[0] += 1
            if attempt[0] == 1:
                raise httpx.ReadTimeout("upstream timed out", request=request)
            if attempt[0] == 2:
                return httpx.Response(503, stream=httpx.ByteStream(b"service unavailable"))
            return httpx.Response(200, stream=httpx.ByteStream(b"/* recovered */"))

        _patch_upstream_transport(monkeypatch, handler)
        monkeypatch.setattr(a7s.time, "monotonic", lambda: clock[0])

        # 1. Timeout -> fail-open 200 with degraded script + no-store + grepable warning
        resp1 = client.get("/js/a7s.js")
        assert resp1.status_code == 200
        assert resp1.text == "/* a7s unavailable */\n"
        assert "application/javascript" in resp1.headers["content-type"]
        assert resp1.headers["cache-control"] == "no-store"
        assert any("A7S-SCRIPT-PROXY-DEGRADED" in line for line in warning_logs)
        assert all("upstream timed out" not in line for line in warning_logs)

        # Cooldown returns immediately without another upstream call or warning.
        warning_logs.clear()
        resp2 = client.get("/js/a7s.js")
        assert resp2.status_code == 200
        assert resp2.text == "/* a7s unavailable */\n"
        assert resp2.headers["cache-control"] == "no-store"
        assert attempt[0] == 1
        assert not warning_logs

        # After cooldown, a non-200 starts another cooldown.
        clock[0] += 30.0
        resp3 = client.get("/js/a7s.js")
        assert resp3.text == "/* a7s unavailable */\n"
        assert attempt[0] == 2
        clock[0] += 30.0
        assert client.get("/js/a7s.js").text == "/* recovered */"
        assert attempt[0] == 3

    def test_script_failure_cooldown_covers_waiting_requests(self, tmp_path, monkeypatch):
        monkeypatch.setenv("A7S_SITE_KEY", "s_test_site")
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)
        calls = []

        async def scenario():
            started = asyncio.Event()
            release = asyncio.Event()

            async def handler(request):
                calls.append(request)
                started.set()
                await release.wait()
                raise httpx.ReadTimeout("timeout", request=request)

            _patch_upstream_transport(monkeypatch, handler)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    first = asyncio.create_task(client.get("/js/a7s.js"))
                    await asyncio.wait_for(started.wait(), timeout=2)
                    second = asyncio.create_task(client.get("/js/a7s.js"))
                    await asyncio.sleep(0.01)
                    release.set()
                    responses = await asyncio.gather(first, second)
                    assert all(r.text == a7s.A7S_SCRIPT_DEGRADED_BODY for r in responses)
                    assert all(r.headers["cache-control"] == "no-store" for r in responses)
            assert len(calls) == 1

        asyncio.run(scenario())

    def test_event_rejects_oversized_content_length_without_reading(self, app_client, monkeypatch):
        _app, client = app_client
        calls = []
        _patch_upstream_transport(monkeypatch, lambda req: calls.append(req))
        response = client.post(
            "/api/event", content=b"x", headers={"Content-Length": str(64 * 1024 + 1)}
        )
        assert response.status_code == 413
        assert calls == []

    def test_event_stops_reading_oversized_stream(self, tmp_path, monkeypatch):
        monkeypatch.setenv("A7S_SITE_KEY", "s_test_site")
        calls = []
        _patch_upstream_transport(monkeypatch, lambda req: calls.append(req))
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)
        consumed = []

        async def chunks():
            for chunk in (b"a" * 32768, b"b" * 32769, b"unread"):
                consumed.append(len(chunk))
                yield chunk

        async def scenario():
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.post("/api/event", content=chunks())
                    assert response.status_code == 413

        asyncio.run(scenario())
        assert consumed == [32768, 32769]
        assert calls == []

    def test_event_proxy_forwards_raw_body_and_headers(self, app_client, monkeypatch):
        _app, client = app_client
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(202, stream=httpx.ByteStream(b"accepted"), headers={"content-type": "text/plain"})

        timeouts = _patch_upstream_transport(monkeypatch, handler)
        raw_payload = b'{"n":"pageview","u":"https://sum.zlxlabs.com/","s":"s_test_site"}'

        resp = client.post(
            "/api/event",
            content=raw_payload,
            headers={
                "User-Agent": "Mozilla/5.0 Chrome/131.0",
                "Content-Type": "text/plain;charset=UTF-8",
                "X-Forwarded-For": "203.0.113.10, 192.0.2.1",
            },
        )
        assert resp.status_code == 202
        assert resp.content == b"accepted"
        assert len(captured) == 1
        req = captured[0]
        assert str(req.url) == a7s.A7S_EVENT_URL
        assert req.content == raw_payload
        assert req.headers["user-agent"] == "Mozilla/5.0 Chrome/131.0"
        assert req.headers["content-type"] == "text/plain;charset=UTF-8"
        assert req.headers["accept-encoding"] == "identity"
        assert req.headers["x-forwarded-for"] == "203.0.113.10, 192.0.2.1"
        assert timeouts == [a7s.A7S_PROXY_TIMEOUT_SECONDS]

    def test_event_proxy_handles_204_and_network_failure(
        self, app_client, monkeypatch, warning_logs
    ):
        _app, client = app_client
        mode = ["ok204"]

        def handler(request: httpx.Request) -> httpx.Response:
            if mode[0] == "ok204":
                assert request.headers["x-forwarded-for"] == "testclient"
                return httpx.Response(204, stream=httpx.ByteStream(b""))
            raise httpx.ConnectError("connection refused", request=request)

        _patch_upstream_transport(monkeypatch, handler)

        ok_resp = client.post("/api/event", content=b"{}", headers={"User-Agent": "Browser/1"})
        assert ok_resp.status_code == 204
        assert ok_resp.content == b""

        mode[0] = "fail"
        fail_resp = client.post("/api/event", content=b"{}", headers={"User-Agent": "Browser/1"})
        assert fail_resp.status_code == 204
        assert fail_resp.content == b""
        assert any("A7S-EVENT-PROXY-FAILED" in line for line in warning_logs)
        assert all("connection refused" not in line for line in warning_logs)

    def test_event_proxy_client_ip_fallback_and_header_precedence(self, tmp_path, monkeypatch):
        monkeypatch.setenv("A7S_SITE_KEY", "s_test_site")
        captured = []
        _patch_upstream_transport(
            monkeypatch, lambda request: (captured.append(request), httpx.Response(204, stream=httpx.ByteStream(b"")))[1]
        )
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)

        async def scenario():
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, client=("198.51.100.7", 1234)),
                    base_url="http://test",
                ) as client:
                    assert (await client.post("/api/event", content=b"{}")).status_code == 204
                    assert (await client.post("/api/event", headers={"CF-Connecting-IP": "203.0.113.5"})).status_code == 204
                    assert (await client.post("/api/event", headers={"X-Forwarded-For": "192.0.2.7", "CF-Connecting-IP": "203.0.113.5"})).status_code == 204

        asyncio.run(scenario())
        assert [req.headers["x-forwarded-for"] for req in captured] == [
            "198.51.100.7", "203.0.113.5", "192.0.2.7"
        ]

    def test_event_concurrency_limit_drops_and_recovers_after_failures(self, tmp_path, monkeypatch):
        monkeypatch.setenv("A7S_SITE_KEY", "s_test_site")
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)
        calls = []

        async def scenario():
            started = asyncio.Event()
            release = asyncio.Event()

            async def handler(request):
                calls.append(request)
                if len(calls) <= 32:
                    if len(calls) == 32:
                        started.set()
                    await release.wait()
                    raise httpx.ConnectError("sensitive upstream detail", request=request)
                return httpx.Response(202, stream=httpx.ByteStream(b""))

            _patch_upstream_transport(monkeypatch, handler)
            async with app.router.lifespan_context(app):
                with _capture_warning_logs() as logs:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        tasks = [asyncio.create_task(client.post("/api/event", content=b"{}")) for _ in range(32)]
                        await asyncio.wait_for(started.wait(), timeout=5)
                        dropped = await asyncio.wait_for(client.post("/api/event", content=b"{}"), timeout=2)
                        assert dropped.status_code == 204
                        assert len(calls) == 32
                        assert any("A7S-EVENT-PROXY-DROPPED" in line for line in logs)
                        release.set()
                        assert all(r.status_code == 204 for r in await asyncio.gather(*tasks))
                        assert (await client.post("/api/event", content=b"{}")).status_code == 202
                        assert len(calls) == 33
                        assert all("sensitive upstream detail" not in line for line in logs)

        asyncio.run(scenario())

    def test_event_body_timeout_releases_slot(self, tmp_path, monkeypatch):
        monkeypatch.setenv("A7S_SITE_KEY", "s_test_site")
        monkeypatch.setattr(a7s, "A7S_EVENT_MAX_CONCURRENCY", 1)
        monkeypatch.setattr(a7s, "A7S_PROXY_TIMEOUT_SECONDS", 0.05)
        calls = []
        _patch_upstream_transport(
            monkeypatch,
            lambda req: (calls.append(req), httpx.Response(202, stream=httpx.ByteStream(b"")))[1],
        )
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)

        async def scenario():
            async def slow_body():
                yield b"partial"
                await asyncio.Event().wait()

            async with app.router.lifespan_context(app):
                with _capture_warning_logs() as logs:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        response = await asyncio.wait_for(
                            client.post("/api/event", content=slow_body()), timeout=1
                        )
                        assert response.status_code == 408
                        assert calls == []
                        assert any("A7S-EVENT-BODY-TIMEOUT" in line for line in logs)
                        assert (await client.post("/api/event", content=b"{}")).status_code == 202
                        assert len(calls) == 1

        asyncio.run(scenario())

    def test_event_limit_applies_before_body_and_releases_after_413(self, tmp_path, monkeypatch):
        monkeypatch.setenv("A7S_SITE_KEY", "s_test_site")
        monkeypatch.setattr(a7s, "A7S_EVENT_MAX_CONCURRENCY", 2)
        calls = []
        _patch_upstream_transport(
            monkeypatch,
            lambda req: (calls.append(req), httpx.Response(202, stream=httpx.ByteStream(b"")))[1],
        )
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)

        async def scenario():
            started = asyncio.Event()
            release = asyncio.Event()
            starts = []
            dropped_stream_read = []

            async def slow_body():
                starts.append(True)
                if len(starts) == 2:
                    started.set()
                yield b"x"
                await release.wait()
                yield b"y"

            async def oversized_body():
                yield b"x" * (64 * 1024 + 1)

            async def dropped_body():
                dropped_stream_read.append(True)
                yield b"x"

            async with app.router.lifespan_context(app):
                with _capture_warning_logs() as logs:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        assert (await client.post("/api/event", content=b"x" * (64 * 1024 + 1))).status_code == 413
                        assert (await client.post("/api/event", content=oversized_body())).status_code == 413
                        tasks = [asyncio.create_task(client.post("/api/event", content=slow_body())) for _ in range(2)]
                        await asyncio.wait_for(started.wait(), timeout=2)
                        oversized = await asyncio.wait_for(
                            client.post("/api/event", content=b"x" * (64 * 1024 + 1)), timeout=2
                        )
                        dropped = await asyncio.wait_for(client.post("/api/event", content=dropped_body()), timeout=2)
                        assert oversized.status_code == dropped.status_code == 204
                        assert dropped_stream_read == []
                        assert calls == []
                        assert any("A7S-EVENT-PROXY-DROPPED" in line for line in logs)
                        release.set()
                        assert all(response.status_code == 202 for response in await asyncio.gather(*tasks))
                        assert len(calls) == 2

        asyncio.run(scenario())


class TestA7sCrawlerMiddleware:
    def test_collect_redirect_is_logged_as_failure(self, monkeypatch, warning_logs):
        _patch_upstream_transport(monkeypatch, lambda req: httpx.Response(302, headers={"Location": "https://example.com/"}))
        asyncio.run(a7s._send_collect_event("sk_test", {"events": []}, a7s.get_logger()))
        assert any("A7S-COLLECT-FAILED: upstream status=302" in line for line in warning_logs)

    def test_collect_limit_drops_and_recovers(self, tmp_path, monkeypatch):
        monkeypatch.setenv("A7S_SECRET_KEY", "sk_test_limit")
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)
        calls = []

        async def scenario():
            started = asyncio.Event()
            release = asyncio.Event()

            async def handler(request):
                calls.append(request)
                if len(calls) == 64:
                    started.set()
                await release.wait()
                return httpx.Response(204, stream=httpx.ByteStream(b""))

            _patch_upstream_transport(monkeypatch, handler)
            async with app.router.lifespan_context(app):
                with _capture_warning_logs() as logs:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        for _ in range(64):
                            assert (await client.get("/robots.txt", headers={"User-Agent": "GPTBot"})).status_code == 200
                        await asyncio.wait_for(started.wait(), timeout=5)
                        assert len(a7s._BACKGROUND_TASKS) == 64
                        assert (await client.get("/robots.txt", headers={"User-Agent": "GPTBot"})).status_code == 200
                        assert len(a7s._BACKGROUND_TASKS) == len(calls) == 64
                        assert any("A7S-COLLECT-DROPPED" in line for line in logs)
                        release.set()
                        await asyncio.gather(*list(a7s._BACKGROUND_TASKS))
                        assert not a7s._BACKGROUND_TASKS
                        assert (await client.get("/robots.txt", headers={"User-Agent": "GPTBot"})).status_code == 200
                        await asyncio.gather(*list(a7s._BACKGROUND_TASKS))
                        assert len(calls) == 65

        asyncio.run(scenario())

    def test_skips_when_secret_key_missing_or_blank(self, tmp_path: Path, monkeypatch):
        captured: list[httpx.Request] = []
        _patch_upstream_transport(
            monkeypatch,
            lambda req: (captured.append(req), httpx.Response(204, stream=httpx.ByteStream(b"")))[1],
        )
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1:8000",
                ) as client:
                    monkeypatch.delenv("A7S_SECRET_KEY", raising=False)
                    r1 = await client.get("/robots.txt", headers={"User-Agent": "ClaudeBot/1.0"})
                    assert r1.status_code == 200

                    monkeypatch.setenv("A7S_SECRET_KEY", "   ")
                    r2 = await client.get("/", headers={"User-Agent": "GPTBot/1.0"})
                    assert r2.status_code == 200

                    await asyncio.sleep(0)

        asyncio.run(scenario())
        assert captured == []

    def test_skips_browsers_and_static_assets_reports_crawler_pages(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setenv("A7S_SITE_KEY", "s_test_site")
        secret = "sk_live_never_leak_this_secret_value"
        monkeypatch.setenv("A7S_SECRET_KEY", secret)
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            if str(request.url) == a7s.A7S_SCRIPT_URL:
                return httpx.Response(200, stream=httpx.ByteStream(b"/* a7s */"))
            return httpx.Response(204, stream=httpx.ByteStream(b""))

        _patch_upstream_transport(monkeypatch, handler)
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, client=("198.51.100.7", 43210)),
                    base_url="http://127.0.0.1:8000",
                ) as client:
                    # Browser UA on page -> skipped
                    await client.get(
                        "/",
                        headers={
                            "User-Agent": "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
                        },
                    )
                    # Crawler UA on static assets & proxy routes -> skipped
                    await client.get("/static/css/styles.css", headers={"User-Agent": "ClaudeBot/1.0"})
                    await client.get("/js/a7s.js", headers={"User-Agent": "curl/8.0"})
                    await client.post(
                        "/api/event",
                        content=b"{}",
                        headers={"User-Agent": "python-httpx/0.28.1"},
                    )

                    # Crawler UA on /robots.txt (with CF-Connecting-IP + X-Forwarded-Proto + Host + Signature-Agent)
                    r_robots = await client.get(
                        "/robots.txt",
                        headers={
                            "User-Agent": "ChatGPT-User/1.0",
                            "CF-Connecting-IP": "203.0.113.55",
                            "X-Forwarded-For": "198.51.100.1, 192.0.2.2",
                            "X-Forwarded-Proto": "https",
                            "Host": "sum.zlxlabs.com",
                            "Referer": "https://chatgpt.com/",
                            "Signature-Agent": '"https://chatgpt.com"',
                        },
                    )
                    assert r_robots.status_code == 200

                    # Crawler UA on /view/... (with X-Forwarded-For fallback and invalid Signature-Agent)
                    r_view = await client.get(
                        "/view/missing-token?raw=calibrated",
                        headers={
                            "User-Agent": "PerplexityBot/1.0",
                            "X-Forwarded-For": "198.51.100.99, 192.0.2.2",
                            "X-Forwarded-Proto": "https, http",
                            "Host": "sum.zlxlabs.com",
                            "Signature-Agent": "bad\x07agent",
                        },
                    )
                    assert r_view.status_code == 404

                    # Crawler UA on /llms.txt (fallback to client.host, overly long Signature-Agent omitted)
                    r_llms = await client.get(
                        "/llms.txt",
                        headers={
                            "User-Agent": "DeepSeekBot/1.0",
                            "Signature-Agent": "a" * 257,
                        },
                    )
                    assert r_llms.status_code == 404

                    if a7s._BACKGROUND_TASKS:
                        await asyncio.gather(*list(a7s._BACKGROUND_TASKS))

        asyncio.run(scenario())

        collect_reqs = [r for r in captured if str(r.url) == a7s.A7S_COLLECT_URL]
        assert len(collect_reqs) == 3

        # Verify request 1 (/robots.txt)
        req1 = collect_reqs[0]
        assert req1.headers["authorization"] == f"Bearer {secret}"
        assert req1.headers["content-type"] == "application/json"
        body1 = json.loads(req1.content.decode("utf-8"))
        assert len(body1["events"]) == 1
        ev1 = body1["events"][0]
        assert isinstance(ev1["t"], int)
        assert ev1["u"] == "https://sum.zlxlabs.com/robots.txt"
        assert ev1["ua"] == "ChatGPT-User/1.0"
        assert ev1["ip"] == "203.0.113.55"
        assert ev1["r"] == "https://chatgpt.com/"
        assert ev1["st"] == 200
        assert ev1["sa"] == '"https://chatgpt.com"'

        # Verify request 2 (/view/missing-token?raw=calibrated)
        ev2 = json.loads(collect_reqs[1].content.decode("utf-8"))["events"][0]
        assert ev2["u"] == "https://sum.zlxlabs.com/view/missing-token?raw=calibrated"
        assert ev2["ip"] == "198.51.100.99"
        assert ev2["r"] == ""
        assert ev2["st"] == 404
        assert "sa" not in ev2

        # Verify request 3 (/llms.txt)
        ev3 = json.loads(collect_reqs[2].content.decode("utf-8"))["events"][0]
        assert ev3["u"] == "http://127.0.0.1:8000/llms.txt"
        assert ev3["ip"] == "198.51.100.7"
        assert ev3["st"] == 404
        assert "sa" not in ev3

    def test_collect_is_non_blocking_and_tracked_in_strong_ref_set(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setenv("A7S_SECRET_KEY", "sk_test_non_blocking")
        captured: list[httpx.Request] = []
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)

        async def scenario() -> None:
            release_collect = asyncio.Event()
            started_collect = asyncio.Event()

            class _SlowTransport(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                    captured.append(request)
                    started_collect.set()
                    await release_collect.wait()
                    return httpx.Response(204, stream=httpx.ByteStream(b""))

            real_async_client = httpx.AsyncClient

            def _factory(*args, **kwargs):
                if "transport" not in kwargs:
                    kwargs["transport"] = _SlowTransport()
                return real_async_client(*args, **kwargs)

            monkeypatch.setattr(a7s.httpx, "AsyncClient", _factory)

            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1:8000",
                ) as client:
                    # Response returns immediately even though collect is blocked on release_collect.
                    resp = await client.get(
                        "/sitemap.xml",
                        headers={"User-Agent": "ClaudeBot/1.0"},
                    )
                    assert resp.status_code == 200
                    assert not release_collect.is_set()
                    assert len(a7s._BACKGROUND_TASKS) == 1

                    await asyncio.wait_for(started_collect.wait(), timeout=2.0)
                    release_collect.set()
                    await asyncio.gather(*list(a7s._BACKGROUND_TASKS))
                    assert len(a7s._BACKGROUND_TASKS) == 0

        asyncio.run(scenario())
        assert len(captured) == 1
        assert str(captured[0].url) == a7s.A7S_COLLECT_URL

    def test_collect_failure_is_swallowed_logged_and_never_leaks_secret(
        self, tmp_path: Path, monkeypatch
    ):
        secret = "sk_super_secret_must_never_appear_in_logs"
        monkeypatch.setenv("A7S_SECRET_KEY", secret)
        mode = ["timeout"]

        def handler(request: httpx.Request) -> httpx.Response:
            if mode[0] == "timeout":
                raise httpx.ReadTimeout(f"collect timed out {secret}", request=request)
            return httpx.Response(500, text="internal server error")

        _patch_upstream_transport(monkeypatch, handler)
        config = _minimal_config(tmp_path)
        app = create_app(config_loader=lambda: config, start_background=False)
        captured_warnings: list[str] = []

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                with _capture_warning_logs() as logs:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://127.0.0.1:8000",
                    ) as client:
                        r1 = await client.get(
                            "/robots.txt", headers={"User-Agent": "OpenAI-SearchBot"}
                        )
                        assert r1.status_code == 200
                        if a7s._BACKGROUND_TASKS:
                            await asyncio.gather(*list(a7s._BACKGROUND_TASKS))

                        mode[0] = "status500"
                        r2 = await client.get(
                            "/robots.txt", headers={"User-Agent": "Anthropic-ai"}
                        )
                        assert r2.status_code == 200
                        if a7s._BACKGROUND_TASKS:
                            await asyncio.gather(*list(a7s._BACKGROUND_TASKS))
                    captured_warnings.extend(logs)

        asyncio.run(scenario())

        collect_warnings = [
            line for line in captured_warnings if "A7S-COLLECT-FAILED" in line
        ]
        assert len(collect_warnings) == 2
        assert all(secret not in line for line in captured_warnings)
        assert any("A7S-COLLECT-FAILED: ReadTimeout" in line for line in collect_warnings)
        assert all("collect timed out" not in line for line in collect_warnings)
