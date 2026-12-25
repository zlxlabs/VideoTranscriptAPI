"""Source links emit href only for http and https values.

The helper, the export page, and the view templates share one protocol
allowlist. Assertions read the HTTP response body from the real view route.

All console output must be in English only (no emoji, no Chinese).
"""

from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api.routes import views as views_routes
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.rendering.source_link_renderer import (
    render_source_link_html,
)


HTTP_SOURCE = "https://www.youtube.com/watch?v=fixture1234"
NON_HTTP_SOURCES = (
    "javascript:void(0)",
    "data:text/plain,hello",
    "file:///tmp/local-media",
)


def test_http_source_renders_clickable_anchor():
    html = render_source_link_html(
        "https://example.com/watch?v=1",
        "Open source",
        extra_attributes='target="_blank" rel="noopener"',
    )
    soup = BeautifulSoup(html, "html.parser")
    anchor = soup.find("a")
    assert anchor is not None
    assert anchor["href"] == "https://example.com/watch?v=1"
    assert anchor.get_text() == "Open source"


@pytest.mark.parametrize("source_url", NON_HTTP_SOURCES + ("http://[::1",))
def test_non_http_source_renders_plain_text_without_href(source_url):
    html = render_source_link_html(source_url, "Open source")
    assert "<a" not in html.lower()
    assert "href" not in html.lower()
    assert source_url in BeautifulSoup(html, "html.parser").get_text()


def test_empty_source_renders_nothing():
    assert render_source_link_html("", "Open source") == ""
    assert render_source_link_html(None, "Open source") == ""


def _seed_view_task(
    cache: CacheManager,
    source_url: str,
    status: str,
    media_id: str,
) -> str:
    task_info = cache.create_task(
        url=source_url,
        platform="youtube",
        media_id=media_id,
    )
    if status == "success":
        cache.save_cache(
            platform="youtube",
            url=source_url,
            media_id=media_id,
            use_speaker_recognition=False,
            transcript_data="fixture transcript",
            transcript_type="capswriter",
            title="Source link fixture",
        )
        cache.update_task_status(
            task_info["task_id"],
            "success",
            platform="youtube",
            media_id=media_id,
            title="Source link fixture",
        )
        cache_data = cache.get_cache(platform="youtube", media_id=media_id)
        cache_dir = Path(cache_data["file_path"])
        (cache_dir / "llm_summary.txt").write_text(
            "vector<int> stays in the export",
            encoding="utf-8",
        )
    elif status == "failed":
        cache.update_task_status(
            task_info["task_id"],
            "failed",
            platform="youtube",
            media_id=media_id,
            title="Source link fixture",
            error_message="fixture failed",
        )
    elif status == "file_cleaned":
        cache.update_task_status(
            task_info["task_id"],
            "success",
            platform="youtube",
            media_id=media_id,
            title="Source link fixture",
        )
    elif status == "processing":
        cache.update_task_status(
            task_info["task_id"],
            "processing",
            platform="youtube",
            media_id=media_id,
            title="Source link fixture",
        )
    else:
        raise ValueError(f"unsupported fixture status: {status}")
    return task_info["view_token"]


@pytest.fixture
def view_client(tmp_path, monkeypatch):
    cache = CacheManager(str(tmp_path / "cache"))
    token = _seed_view_task(cache, HTTP_SOURCE, "success", "source-link-fixture")

    monkeypatch.setattr(views_routes, "cache_manager", cache)
    app = FastAPI()
    app.include_router(views_routes.router)
    client = TestClient(app)
    yield client, cache, token
    client.close()
    cache.close()


def _source_anchors(html: str):
    soup = BeautifulSoup(html, "html.parser")
    return [
        anchor
        for anchor in soup.find_all("a")
        if anchor.get("href") and not str(anchor["href"]).startswith("/")
        and not str(anchor["href"]).startswith("#")
        and "github.com" not in str(anchor["href"])
        and "x.com" not in str(anchor["href"])
    ]


def test_page_export_http_source_is_clickable_and_keeps_angle_brackets(view_client, monkeypatch):
    monkeypatch.setenv("A7S_SITE_KEY", "s_test_site")
    client, _cache, token = view_client
    response = client.get(f"/view/{token}", params={"page": "summary"})
    assert response.status_code == 200
    assert "content-security-policy" in {name.lower() for name in response.headers}
    policy = response.headers["content-security-policy"]
    assert "script-src 'self'" in policy
    assert "connect-src 'self'" in policy
    assert 'src="/js/a7s.js"' in response.text
    assert 'data-api="/api/event"' in response.text
    text = BeautifulSoup(response.text, "html.parser").get_text()
    assert "vector<int>" in text
    anchors = _source_anchors(response.text)
    assert len(anchors) == 1
    assert anchors[0]["href"] == HTTP_SOURCE


@pytest.mark.parametrize("source_url", NON_HTTP_SOURCES)
@pytest.mark.parametrize("status,marker,http_status", [
    ("success", "floating-toc.css", 200),
    ("failed", "status-error", 500),
    ("file_cleaned", "status-cleaned", 410),
    ("processing", "status-processing", 202),
])
def test_view_templates_omit_href_for_non_http_source(
    view_client, source_url, status, marker, http_status
):
    client, cache, _token = view_client
    token = _seed_view_task(cache, source_url, status, f"non-http-{status}")
    response = client.get(f"/view/{token}")
    assert response.status_code == http_status
    assert marker in response.text
    assert "content-security-policy" in {name.lower() for name in response.headers}
    assert _source_anchors(response.text) == []
    assert source_url in BeautifulSoup(response.text, "html.parser").get_text()


@pytest.mark.parametrize("source_url", NON_HTTP_SOURCES)
def test_page_export_omits_href_for_non_http_source(view_client, source_url):
    client, cache, _token = view_client
    token = _seed_view_task(cache, source_url, "success", "non-http-export")
    response = client.get(f"/view/{token}", params={"page": "summary"})
    assert response.status_code == 200
    assert "content-security-policy" in {name.lower() for name in response.headers}
    assert _source_anchors(response.text) == []
    assert source_url in BeautifulSoup(response.text, "html.parser").get_text()


@pytest.mark.parametrize("source_url", [
    "http://:80/path", "http://example.com:abc", "http://example.com:99999",
    "http://exam ple.com/", "http://example.com/line\nbreak", "http://example.com/\x7f",
    "http://example.com/\x85", "http://example.com/\x80",
])
def test_malformed_http_source_is_not_clickable(source_url):
    assert "<a " not in render_source_link_html(source_url, "source")
