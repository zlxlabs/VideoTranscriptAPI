"""Landing page and export metadata follow the C1 catalog.

All console output must be in English only (no emoji, no Chinese).
"""

from video_transcript_api.api.routes import views as views_mod


def test_home_html_en_switches_copy_and_lang(language_config):
    language_config("en")
    html = views_mod._render_home_html()
    assert 'lang="en"' in html
    assert "Multi-platform video transcription with AI proofreading" in html
    assert "Submit a task" in html
    assert "Task history" in html
    assert "多平台视频转录与 AI 智能校对服务" not in html


def test_export_metadata_header_zh_cn(language_config):
    language_config("zh-CN")
    header = views_mod._build_text_metadata_header(
        {"title": "Demo", "platform": "youtube"}, "calibrated"
    )
    assert "Type: 校对文本" in header
    assert "Title: Demo" in header


def test_export_metadata_header_en(language_config):
    language_config("en")
    header = views_mod._build_text_metadata_header(
        {"title": "Demo", "platform": "youtube"}, "calibrated"
    )
    assert "Type: Proofread transcript" in header
    assert "Type: 校对文本" not in header


def test_download_filename_follows_language(language_config):
    language_config("zh-CN")
    zh_name = views_mod.generate_download_filename("Demo", "bilibili", "summary")
    assert "总结文本" in zh_name
    assert "哔哩哔哩" in zh_name

    language_config("en")
    en_name = views_mod.generate_download_filename("Demo", "bilibili", "summary")
    assert "Summary" in en_name
    assert "Bilibili" in en_name
    assert "总结文本" not in en_name


def test_interrupted_view_formats_created_and_interrupted_at_in_configured_timezone(
    tmp_path, language_config
):
    from unittest.mock import patch
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import video_transcript_api.utils.timeutil.timezone_helper as th

    language_config("zh-CN")
    (tmp_path / "llm_calibrated.txt").write_text("interrupted body", encoding="utf-8")

    payload = {
        "status": "interrupted",
        "title": "Interrupted Demo",
        "platform": "youtube",
        "url": "https://example.com/interrupted",
        "created_at": "2026-06-01 16:05:00",
        "interrupted_at": "2026-06-01T16:20:00+00:00",
        "interrupted_reason": "worker restarted",
        "cache_dir": str(tmp_path),
        "transcript": "interrupted body",
        "transcript_source": "calibrated",
        "summary": None,
        "summary_state": "failed",
        "llm_config": {},
    }

    app = FastAPI()
    app.include_router(views_mod.router)
    client = TestClient(app)

    config = th.load_config()
    original_tz = config["web"]["timezone"]
    try:
        config["web"]["timezone"] = "Asia/Shanghai"
        with patch.object(
            views_mod.ViewTokenResolver,
            "get_view_data_by_token",
            return_value=dict(payload),
        ):
            resp = client.get("/view/vt-interrupted-tz")
        assert resp.status_code == 200
        html = resp.text
        assert "2026年06月02日 00:05 (UTC+8)" in html
        assert "2026年06月02日 00:20 (UTC+8)" in html
        assert "2026-06-01T16:20:00+00:00" not in html
    finally:
        config["web"]["timezone"] = original_tz
