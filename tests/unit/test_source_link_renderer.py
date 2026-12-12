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


HTTP_SOURCE = "https://www.youtube.com/watch?v=fixture"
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


@pytest.fixture
def view_client(tmp_path, monkeypatch):
    cache = CacheManager(str(tmp_path / "cache"))
    task_info = cache.create_task(
        url=HTTP_SOURCE,
        platform="youtube",
        media_id="source-link-fixture",
    )
    cache.save_cache(
        platform="youtube",
        url=HTTP_SOURCE,
        media_id="source-link-fixture",
        use_speaker_recognition=False,
        transcript_data="fixture transcript",
        transcript_type="capswriter",
        title="Source link fixture",
    )
    cache.update_task_status(
        task_info["task_id"],
        "success",
        platform="youtube",
        media_id="source-link-fixture",
        title="Source link fixture",
    )
    cache_data = cache.get_cache(platform="youtube", media_id="source-link-fixture")
    cache_dir = Path(cache_data["file_path"])
    (cache_dir / "llm_summary.txt").write_text(
        "vector<int> stays in the export",
        encoding="utf-8",
    )

    monkeypatch.setattr(views_routes, "cache_manager", cache)
    app = FastAPI()
    app.include_router(views_routes.router)
    client = TestClient(app)
    yield client, cache, task_info["view_token"]
    client.close()
    cache.close()


def _set_task_url(cache: CacheManager, task_id: str, url: str) -> None:
    with cache._get_cursor() as cursor:
        cursor.execute(
            "UPDATE task_status SET url = ? WHERE task_id = ?",
            (url, task_id),
        )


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
@pytest.mark.parametrize("status,path", [
    ("success", ""),
    ("failed", ""),
    ("file_cleaned", ""),
    ("processing", ""),
])
def test_view_templates_omit_href_for_non_http_source(
    view_client, source_url, status, path
):
    client, cache, token = view_client
    task = cache.get_task_by_view_token(token)
    _set_task_url(cache, task["task_id"], source_url)
    cache.update_task_status(task["task_id"], status)
    response = client.get(f"/view/{token}{path}")
    assert response.status_code == 200
    assert "content-security-policy" in {name.lower() for name in response.headers}
    assert "href" not in response.text.lower() or _source_anchors(response.text) == []
    assert source_url in BeautifulSoup(response.text, "html.parser").get_text()


@pytest.mark.parametrize("source_url", NON_HTTP_SOURCES)
def test_page_export_omits_href_for_non_http_source(view_client, source_url):
    client, cache, token = view_client
    task = cache.get_task_by_view_token(token)
    _set_task_url(cache, task["task_id"], source_url)
    response = client.get(f"/view/{token}", params={"page": "summary"})
    assert response.status_code == 200
    assert _source_anchors(response.text) == []
    assert source_url in BeautifulSoup(response.text, "html.parser").get_text()
