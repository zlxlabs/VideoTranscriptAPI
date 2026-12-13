"""Regression tests for legacy generic+download_url view fallback and isolation."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.video_transcript_api.api.routes import views as views_mod
from src.video_transcript_api.api.services.view_token_resolver import (
    ViewTokenResolver,
)
from src.video_transcript_api.cache.cache_manager import CacheManager


@pytest.fixture
def cm(tmp_path):
    """Create an isolated CacheManager backed by a temporary cache directory."""
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


def _insert_legacy_task(
    cm,
    *,
    task_id: str,
    view_token: str,
    url: str,
    download_url: str,
    status: str,
    media_id: str,
    error_message: str = None,
):
    """Insert a legacy generic task row and its view_token_issued_source row."""
    with cm._get_cursor() as cursor:
        cursor.execute(
            """INSERT INTO task_status
               (task_id, view_token, url, download_url, use_speaker_recognition,
                status, platform, media_id, error_message)
               VALUES (?, ?, ?, ?, 0, ?, 'generic', ?, ?)""",
            (task_id, view_token, url, download_url, status, media_id, error_message),
        )
        cursor.execute(
            "INSERT INTO view_token_issued_source (view_token, issued_url) VALUES (?, ?)",
            (view_token, url),
        )


def test_view_route_serves_legacy_generic_download_url_transcript(
    cm, monkeypatch
):
    page_url = "https://page.example.com/item/http-legacy-generic"
    dl_url = "https://cdn.example.com/media/http-legacy-generic.mp4"
    old_hex16 = "aa11bb22cc33dd44"

    saved = cm.save_cache(
        platform="generic",
        url=page_url,
        media_id=old_hex16,
        use_speaker_recognition=False,
        transcript_data="http legacy generic transcript",
        transcript_type="capswriter",
        title="HTTP Legacy Generic",
    )
    cm.save_llm_result(
        platform="generic",
        media_id=old_hex16,
        use_speaker_recognition=False,
        expected_files_loc=saved["files_loc"],
        llm_type="summary",
        content="http legacy generic summary",
    )
    cm.save_llm_status(
        platform="generic",
        media_id=old_hex16,
        use_speaker_recognition=False,
        expected_files_loc=saved["files_loc"],
        summary_status="generated",
    )
    _insert_legacy_task(
        cm,
        task_id="task_http_legacy_gen",
        view_token="view_http_legacy_gen",
        url=page_url,
        download_url=dl_url,
        status="success",
        media_id=old_hex16,
    )

    monkeypatch.setattr(views_mod, "cache_manager", cm)
    app = FastAPI()
    app.include_router(views_mod.router)
    with TestClient(app) as client:
        response = client.get("/view/view_http_legacy_gen")

    assert response.status_code == 200
    assert "http legacy generic transcript" in response.text
    assert "http legacy generic summary" in response.text
    assert "内容已清理" not in response.text


def test_legacy_generic_url_mismatch_rejects_cache_collision(cm, monkeypatch):
    source_url = "https://page.example.com/original-source"
    other_url = "https://page.example.com/colliding-other"
    old_hex16 = "deadbeef12345678"

    cm.save_cache(
        platform="generic",
        url=source_url,
        media_id=old_hex16,
        use_speaker_recognition=False,
        transcript_data="original source body",
        transcript_type="capswriter",
        title="Original Source",
    )
    _insert_legacy_task(
        cm,
        task_id="task_match_strip",
        view_token="view_match_strip",
        url=f"  {source_url}  ",
        download_url="https://cdn.example.com/media/source.mp4",
        status="success",
        media_id=old_hex16,
    )
    _insert_legacy_task(
        cm,
        task_id="task_collide_ok",
        view_token="view_collide_ok",
        url=other_url,
        download_url="https://cdn.example.com/media/other.mp4",
        status="success",
        media_id=old_hex16,
    )
    _insert_legacy_task(
        cm,
        task_id="task_collide_fail",
        view_token="view_collide_fail",
        url=other_url,
        download_url="https://cdn.example.com/media/other.mp4",
        status="failed",
        media_id=old_hex16,
        error_message="other failed",
    )
    _insert_legacy_task(
        cm,
        task_id="task_blank_url",
        view_token="view_blank_url",
        url="",
        download_url="https://cdn.example.com/media/blank.mp4",
        status="success",
        media_id=old_hex16,
    )

    warnings = []
    monkeypatch.setattr(
        "src.video_transcript_api.api.services.view_token_resolver.logger.warning",
        lambda message, *args: warnings.append(str(message)),
    )

    resolver = ViewTokenResolver(cm)

    match_view = resolver.get_view_data_by_token("view_match_strip")
    assert match_view["status"] == "success"
    assert match_view["transcript"] == "original source body"

    collide_ok_view = resolver.get_view_data_by_token("view_collide_ok")
    assert collide_ok_view["status"] == "file_cleaned"
    assert "transcript" not in collide_ok_view
    assert resolver.get_cache_by_view_token("view_collide_ok") is None

    collide_fail_view = resolver.get_view_data_by_token("view_collide_fail")
    assert collide_fail_view["status"] == "failed"
    assert "transcript" not in collide_fail_view

    blank_view = resolver.get_view_data_by_token("view_blank_url")
    assert blank_view["status"] == "file_cleaned"
    assert resolver.get_cache_by_view_token("view_blank_url") is None
    assert any(
        "legacy-generic-download-url-view-url-mismatch" in msg for msg in warnings
    )


def test_failed_legacy_generic_unusable_primary_falls_back_to_interrupted(cm):
    page_url = "https://page.example.com/item/unusable-primary"
    dl_url = "https://cdn.example.com/media/unusable-primary.mp4"
    old_hex16 = "0011223344556677"

    cm.save_cache(
        platform="generic",
        url=page_url,
        media_id=old_hex16,
        use_speaker_recognition=False,
        transcript_data="recoverable legacy interrupted body",
        transcript_type="capswriter",
        title="Legacy Generic Recoverable",
    )
    cm.save_cache(
        platform="generic",
        url=page_url,
        media_id=old_hex16,
        use_speaker_recognition=False,
        transcript_data="",
        transcript_type="capswriter",
        title="Empty Primary Shell",
        download_url=dl_url,
    )
    _insert_legacy_task(
        cm,
        task_id="task_unusable_primary",
        view_token="view_unusable_primary",
        url=page_url,
        download_url=dl_url,
        status="failed",
        media_id=old_hex16,
        error_message="failed after empty primary",
    )

    view_data = ViewTokenResolver(cm).get_view_data_by_token("view_unusable_primary")

    assert view_data["status"] == "interrupted"
    assert view_data["transcript"] == "recoverable legacy interrupted body"
    assert view_data["interrupted_reason"] == "failed after empty primary"


def test_legacy_generic_query_identity_resolves_with_redacted_display(cm):
    raw = "https://alice:password@page.example/item?identity=keep#fragment"
    media_id = "ff11bb22cc33dd44"
    cm.save_cache(platform="generic", url=raw, media_id=media_id, use_speaker_recognition=False, transcript_data="legacy secret source", transcript_type="capswriter", title="Legacy")
    _insert_legacy_task(cm, task_id="legacy-private", view_token="view-private", url=raw, download_url="https://cdn.example/media.mp4", status="success", media_id=media_id)
    data = ViewTokenResolver(cm).get_view_data_by_token("view-private")
    assert data["transcript"] == "legacy secret source"
    assert data["url"] == "https://page.example/item?identity=keep"
