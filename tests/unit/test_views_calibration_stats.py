"""Test views._prepare_success_view calibration_status/calibration_stats sourcing.

Covers the honest-status-model wiring on the read side: the warning banner in
transcript.html now needs stats.calibration_status/stats.calibration_stats for
BOTH the plain-text and speaker-aware paths (previously only the speaker-aware
path had any visibility via llm_processed.json).

All console output must be in English only (no emoji, no Chinese).
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import jinja2
import pytest
from video_transcript_api.utils.rendering.i18n_jinja import install_i18n
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api.routes.views import (
    _prepare_success_view,
    _derive_legacy_calibration_status,
)
from video_transcript_api.api.routes import views as views_mod
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.llm_status import CalibrationStatus


class TestPrepareSuccessViewCalibrationStatus:
    def test_reads_from_llm_status_json_plain_text_shape(self, tmp_path):
        (tmp_path / "transcript_capswriter.txt").write_text("original text", encoding="utf-8")
        (tmp_path / "llm_calibrated.txt").write_text("calibrated text", encoding="utf-8")
        (tmp_path / "llm_status.json").write_text(
            json.dumps({
                "calibration_status": "partial",
                "calibration_stats": {
                    "total_segments": 3, "calibrated_segments": 2,
                    "fallback_segments": 1, "low_quality_segments": 0,
                },
                "summary_status": "generated",
                "updated_at": "2026-01-01 00:00:00",
            }),
            encoding="utf-8",
        )

        stats = _prepare_success_view({"cache_dir": str(tmp_path), "summary": None})

        assert stats["calibration_status"] == "partial"
        assert stats["calibration_stats"]["total_segments"] == 3

    def test_reads_from_llm_status_json_speaker_aware_shape(self, tmp_path):
        (tmp_path / "transcript_capswriter.txt").write_text("original text", encoding="utf-8")
        (tmp_path / "llm_calibrated.txt").write_text("calibrated text", encoding="utf-8")
        (tmp_path / "llm_status.json").write_text(
            json.dumps({
                "calibration_status": "full",
                "calibration_stats": {
                    "total_chunks": 2, "success_count": 2,
                    "partial_count": 0, "fallback_count": 0, "failed_count": 0,
                    "dialog_counts": {}, "calibration_status": "full",
                },
                "summary_status": "generated",
                "updated_at": "2026-01-01 00:00:00",
            }),
            encoding="utf-8",
        )

        stats = _prepare_success_view({"cache_dir": str(tmp_path), "summary": None})

        assert stats["calibration_status"] == "full"
        assert stats["calibration_stats"]["total_chunks"] == 2

    def test_legacy_llm_processed_json_without_status_file_derives_status(self, tmp_path):
        """Old structured caches predating llm_status.json: calibration_stats
        exists in llm_processed.json but has no calibration_status field --
        it must be derived so the warning banner still works."""
        (tmp_path / "transcript_capswriter.txt").write_text("original text", encoding="utf-8")
        (tmp_path / "llm_calibrated.txt").write_text("calibrated text", encoding="utf-8")
        (tmp_path / "llm_processed.json").write_text(
            json.dumps({
                "format_version": "v3",
                "dialogs": [],
                "calibration_stats": {
                    "total_chunks": 4, "success_count": 1,
                    "partial_count": 0, "fallback_count": 1, "failed_count": 2,
                    "dialog_counts": {},
                    # note: no "calibration_status" key -- legacy data
                },
            }),
            encoding="utf-8",
        )

        stats = _prepare_success_view({"cache_dir": str(tmp_path), "summary": None})

        assert stats["calibration_stats"]["total_chunks"] == 4
        assert stats["calibration_status"] == CalibrationStatus.PARTIAL

    def test_reads_disabled_calibration_status_from_llm_status_json(self, tmp_path):
        """calibration_status=disabled (processing_options.calibrate=False) must
        pass through like any other status value -- the warning banner template
        branch treats it specially, but the data-sourcing layer here is agnostic."""
        (tmp_path / "transcript_capswriter.txt").write_text("original text", encoding="utf-8")
        (tmp_path / "llm_calibrated.txt").write_text("formatted passthrough text", encoding="utf-8")
        (tmp_path / "llm_status.json").write_text(
            json.dumps({
                "calibration_status": "disabled",
                "calibration_stats": {
                    "total_segments": 0, "calibrated_segments": 0,
                    "fallback_segments": 0, "low_quality_segments": 0,
                },
                "summary_status": "disabled",
                "updated_at": "2026-01-01 00:00:00",
            }),
            encoding="utf-8",
        )

        stats = _prepare_success_view({"cache_dir": str(tmp_path), "summary": None})

        assert stats["calibration_status"] == CalibrationStatus.DISABLED

    def test_no_status_files_at_all_omits_calibration_status(self, tmp_path):
        """Very old plain-text caches with neither file: no crash, no fabricated warning."""
        (tmp_path / "transcript_capswriter.txt").write_text("original text", encoding="utf-8")
        (tmp_path / "llm_calibrated.txt").write_text("calibrated text", encoding="utf-8")

        stats = _prepare_success_view({"cache_dir": str(tmp_path), "summary": None})

        assert "calibration_status" not in stats
        assert "calibration_stats" not in stats


class TestDeriveLegacyCalibrationStatus:
    def test_full_when_no_failed_or_fallback(self):
        assert _derive_legacy_calibration_status(
            {"total_chunks": 3, "failed_count": 0, "fallback_count": 0}
        ) == CalibrationStatus.FULL

    def test_none_when_all_failed_or_fallback(self):
        assert _derive_legacy_calibration_status(
            {"total_chunks": 3, "failed_count": 2, "fallback_count": 1}
        ) == CalibrationStatus.NONE

    def test_partial_otherwise(self):
        assert _derive_legacy_calibration_status(
            {"total_chunks": 5, "failed_count": 1, "fallback_count": 0}
        ) == CalibrationStatus.PARTIAL


def _get_view(view_data, query=""):
    return _get_route(view_data, f"/view/view_test_token{query}")


def _get_route(view_data, path):
    resolver = MagicMock()
    resolver.get_view_data_by_token.return_value = view_data
    app = FastAPI()
    app.include_router(views_mod.router)
    with patch.object(views_mod, "ViewTokenResolver", return_value=resolver), patch(
        "video_transcript_api.api.routes.views.get_config",
        return_value={"web": {}, "llm": {}},
    ):
        return TestClient(app).get(path)


def _funasr_view_data(tmp_path, transcript, transcript_source, status="success"):
    return {
        "status": status,
        "title": "FunASR Video",
        "author": "Author",
        "url": "https://example.com/video",
        "transcript": transcript,
        "transcript_source": transcript_source,
        "summary": None,
        "summary_state": None,
        "notes": None,
        "cache_dir": str(tmp_path),
        "created_at": None,
        "platform": "youtube",
        "use_speaker_recognition": True,
        "llm_config": None,
    }


def _write_funasr_original(tmp_path, text):
    (tmp_path / "transcript_funasr.json").write_text(
        json.dumps({"segments": [{"text": text}]}), encoding="utf-8"
    )


def test_funasr_calibrated_only_drives_view_and_exports(tmp_path):
    calibrated = "FunASR calibrated body without structured JSON"
    _write_funasr_original(tmp_path, "FunASR original body")
    (tmp_path / "llm_calibrated.txt").write_text(calibrated, encoding="utf-8")
    view_data = _funasr_view_data(tmp_path, calibrated, "calibrated")

    page = _get_view(view_data)
    raw = _get_view(view_data, "?raw=calibrated")
    html = _get_view(view_data, "?page=calibrated")

    assert page.status_code == 200
    assert calibrated in page.text
    assert 'id="calibrated-section"' in page.text
    assert "No text available" not in page.text
    assert raw.status_code == 200
    assert calibrated in raw.text
    assert "FunASR original body" not in raw.text
    assert html.status_code == 200
    assert calibrated in html.text


def test_funasr_structured_without_calibrated_drives_view_and_exports(tmp_path):
    structured_text = "Alice: Structured FunASR calibrated body"
    _write_funasr_original(tmp_path, "FunASR original body")
    (tmp_path / "llm_processed.json").write_text(
        json.dumps({"dialogs": [{"speaker": "Alice", "text": structured_text}]}),
        encoding="utf-8",
    )
    view_data = _funasr_view_data(tmp_path, structured_text, "structured")

    page = _get_view(view_data)
    raw = _get_view(view_data, "?raw=calibrated")

    assert page.status_code == 200
    assert structured_text in page.text
    assert 'class="dialog-container"' in page.text
    assert raw.status_code == 200
    assert structured_text in raw.text
    assert "FunASR original body" not in raw.text


@pytest.mark.parametrize("transcript_kind", ["capswriter", "funasr"])
def test_interrupted_view_displays_original_without_calibration(
    tmp_path, transcript_kind
):
    original = "Original interrupted transcript " * 30
    if transcript_kind == "funasr":
        _write_funasr_original(tmp_path, original)
    else:
        (tmp_path / "transcript_capswriter.txt").write_text(original, encoding="utf-8")
    view_data = _funasr_view_data(
        tmp_path, original, "original", status="interrupted"
    )

    response = _get_view(view_data)
    en_response = _get_view(view_data, "?lang=en")
    raw = _get_view(view_data, "?raw=calibrated")
    html = _get_view(view_data, "?page=calibrated")
    export = _get_route(view_data, "/export/view_test_token/calibrated")

    assert response.status_code == 200
    assert "Original interrupted transcript" in response.text
    assert "No text available" not in response.text
    assert "原文过短未生成总结" not in response.text
    assert "<h2>原始转录</h2>" in response.text
    assert "✨ 校对文本" not in response.text
    assert 'title="复制校对文本正文"' not in response.text
    assert "?raw=calibrated" not in response.text
    assert "?page=calibrated" not in response.text
    assert 'id="recalibrateBtn"' not in response.text
    assert en_response.status_code == 200
    assert "<h2>Original transcript</h2>" in en_response.text
    assert "✨ Proofread transcript" not in en_response.text
    assert 'title="Copy proofread transcript"' not in en_response.text
    assert raw.status_code == 200
    assert "Original interrupted transcript" in raw.text
    assert html.status_code == 200
    assert "Original interrupted transcript" in html.text
    assert export.status_code == 200
    assert "Original interrupted transcript" in export.text


def test_view_and_three_exports_share_single_resolver_source(tmp_path):
    """View page and all three exports must obey resolver's single selected source."""
    cm = CacheManager(cache_dir=str(tmp_path / "cache"))
    app = FastAPI()
    app.include_router(views_mod.router)
    try:
        # 1. FunASR task with both llm_processed.json and a divergent llm_calibrated.txt
        funasr_saved = cm.save_cache(
            platform="youtube",
            url="https://example.com/funasr-single",
            media_id="funasr-single",
            use_speaker_recognition=True,
            transcript_data={"segments": [{"text": "Raw FunASR original body"}]},
            transcript_type="funasr",
            title="FunASR Single Source",
            author="Author",
        )
        funasr_task = cm.create_task(
            url="https://example.com/funasr-single",
            platform="youtube",
            media_id="funasr-single",
            use_speaker_recognition=True,
        )
        cm.update_task_status(
            funasr_task["task_id"],
            "success",
            platform="youtube",
            media_id="funasr-single",
        )
        funasr_dir = Path(cm.cache_dir) / funasr_saved["files_loc"]
        (funasr_dir / "llm_calibrated.txt").write_text(
            "Divergent disk calibrated txt", encoding="utf-8"
        )
        (funasr_dir / "llm_processed.json").write_text(
            json.dumps(
                {
                    "dialogs": [
                        {"speaker": "Alice", "text": "Canonical structured dialog body"}
                    ]
                }
            ),
            encoding="utf-8",
        )

        token = funasr_task["view_token"]
        with patch.object(views_mod, "cache_manager", cm), patch(
            "video_transcript_api.api.routes.views.get_config",
            return_value={"web": {}, "llm": {"structured_calibration_for_plain": True}},
        ):
            client = TestClient(app)
            page = client.get(f"/view/{token}")
            raw = client.get(f"/view/{token}?raw=calibrated")
            html = client.get(f"/view/{token}?page=calibrated")
            export = client.get(f"/export/{token}/calibrated")

        for resp in (page, raw, html, export):
            assert resp.status_code == 200
            assert "Canonical structured dialog body" in resp.text
            assert "Divergent disk calibrated txt" not in resp.text
            assert "Raw FunASR original body" not in resp.text
        assert 'class="dialog-container"' in page.text

        # 2. Plain task with mode=="plain_structured": switch off vs on drives all 4
        plain_saved = cm.save_cache(
            platform="youtube",
            url="https://example.com/plain-single",
            media_id="plain-single",
            use_speaker_recognition=False,
            transcript_data="Raw plain original body",
            transcript_type="capswriter",
            title="Plain Single Source",
            author="Author",
        )
        plain_task = cm.create_task(
            url="https://example.com/plain-single",
            platform="youtube",
            media_id="plain-single",
        )
        cm.update_task_status(
            plain_task["task_id"],
            "success",
            platform="youtube",
            media_id="plain-single",
        )
        plain_dir = Path(cm.cache_dir) / plain_saved["files_loc"]
        (plain_dir / "llm_calibrated.txt").write_text(
            "Plain calibrated text body", encoding="utf-8"
        )
        (plain_dir / "llm_processed.json").write_text(
            json.dumps(
                {
                    "mode": "plain_structured",
                    "dialogs": [{"text": "Plain structured dialog body"}],
                }
            ),
            encoding="utf-8",
        )
        plain_token = plain_task["view_token"]

        for enabled, expected, forbidden, expect_dlg in (
            (False, "Plain calibrated text body", "Plain structured dialog body", False),
            (True, "Plain structured dialog body", "Plain calibrated text body", True),
        ):
            with patch.object(views_mod, "cache_manager", cm), patch(
                "video_transcript_api.api.routes.views.get_config",
                return_value={
                    "web": {},
                    "llm": {"structured_calibration_for_plain": enabled},
                },
            ):
                client = TestClient(app)
                page = client.get(f"/view/{plain_token}")
                raw = client.get(f"/view/{plain_token}?raw=calibrated")
                html = client.get(f"/view/{plain_token}?page=calibrated")
                export = client.get(f"/export/{plain_token}/calibrated")

            for resp in (page, raw, html, export):
                assert resp.status_code == 200
                assert expected in resp.text
                assert forbidden not in resp.text
            assert ('id="dlg-0"' in page.text) is expect_dlg
    finally:
        cm.close()

    # 3. Direct isolation: renderer and all 3 exports must never override resolver
    disk_dir = tmp_path / "override-check"
    disk_dir.mkdir()
    (disk_dir / "llm_processed.json").write_text(
        json.dumps({"dialogs": [{"speaker": "Bob", "text": "Disk structured body"}]}),
        encoding="utf-8",
    )
    (disk_dir / "llm_calibrated.txt").write_text(
        "Disk stale calibrated body", encoding="utf-8"
    )
    resolver_view = _funasr_view_data(
        disk_dir, "Resolver authoritative body", "calibrated"
    )
    page = _get_route(resolver_view, "/view/view_test_token")
    raw = _get_route(resolver_view, "/view/view_test_token?raw=calibrated")
    html = _get_route(resolver_view, "/view/view_test_token?page=calibrated")
    export = _get_route(resolver_view, "/export/view_test_token/calibrated")
    for resp in (page, raw, html, export):
        assert resp.status_code == 200
        assert "Resolver authoritative body" in resp.text
        assert "Disk structured body" not in resp.text
        assert "Disk stale calibrated body" not in resp.text


def test_missing_export_path_returns_404_and_preserves_selected_body(tmp_path):
    """Missing/empty export path must stay 404 for files and still serve resolver body."""
    selected = "Resolver selected body without disk path"
    view_data = _funasr_view_data(tmp_path, selected, "calibrated")

    assert views_mod._read_export_content(view_data, None, "summary") is None
    assert views_mod._read_export_content(view_data, Path(""), "summary") is None
    assert views_mod._read_export_content(view_data, None, "calibrated") == selected

    resolver = MagicMock()
    resolver.get_view_data_by_token.return_value = view_data
    app = FastAPI()
    app.include_router(views_mod.router)
    with patch.object(views_mod, "ViewTokenResolver", return_value=resolver), patch.object(
        views_mod, "resolve_export_file_path", return_value=""
    ), patch(
        "video_transcript_api.api.routes.views.get_config",
        return_value={"web": {}, "llm": {}},
    ):
        client = TestClient(app)
        for missing_url in (
            "/view/view_test_token?raw=summary",
            "/view/view_test_token?page=summary",
            "/export/view_test_token/summary",
        ):
            missing_resp = client.get(missing_url)
            assert missing_resp.status_code == 404

        for body_url in (
            "/view/view_test_token?raw=calibrated",
            "/view/view_test_token?page=calibrated",
            "/export/view_test_token/calibrated",
        ):
            body_resp = client.get(body_url)
            assert body_resp.status_code == 200
            assert selected in body_resp.text


def test_interrupted_view_route_prepares_success_view(tmp_path):
    """interrupted must not early-return on failed/file_cleaned; stats are computed."""
    (tmp_path / "transcript_capswriter.txt").write_text(
        "original transcript body", encoding="utf-8"
    )
    (tmp_path / "llm_calibrated.txt").write_text(
        "calibrated transcript body", encoding="utf-8"
    )
    view_data = {
        "status": "interrupted",
        "title": "Interrupted Video",
        "author": "Author",
        "url": "https://example.com/interrupted",
        "transcript": "calibrated transcript body",
        "transcript_source": "calibrated",
        "summary": None,
        "summary_state": None,
        "notes": None,
        "cache_dir": str(tmp_path),
        "interrupted_reason": "orphan recovered after deploy restart",
        "interrupted_at": "2026-09-21 13:04:00",
        "created_at": None,
        "platform": "bilibili",
        "use_speaker_recognition": False,
        "llm_config": {"calibrate_model": "test-model"},
    }
    resolver = MagicMock()
    resolver.get_view_data_by_token.return_value = view_data

    app = FastAPI()
    app.include_router(views_mod.router)
    with patch.object(views_mod, "ViewTokenResolver", return_value=resolver), patch(
        "video_transcript_api.api.routes.views.get_config",
        return_value={"web": {}, "llm": {}},
    ):
        resp = TestClient(app).get("/view/view_interrupted_token")

    assert resp.status_code == 200
    body = resp.text
    assert "calibrated transcript body" in body
    assert "original transcript body" not in body
    assert "?raw=calibrated" in body
    assert 'id="recalibrateBtn"' in body
    raw = _get_view(view_data, "?raw=calibrated")
    assert raw.status_code == 200
    assert "calibrated transcript body" in raw.text
    assert "original transcript body" not in raw.text
    assert "转录任务失败，请重新提交" not in body
    assert "该文件已被清理" not in body
    assert "Interrupted Video" in body
    assert 'id="interrupted-banner"' in body
    assert "任务被中断判定" in body
    assert "以下是中断前已生成的部分" in body
    assert "orphan recovered after deploy restart" in body
    assert "2026-09-21 13:04:00" in body


def test_transcript_template_banner_only_for_interrupted():
    templates_dir = Path(__file__).resolve().parents[2] / "src" / "web" / "templates"
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(templates_dir)),
        autoescape=True,
    )
    install_i18n(env)
    ctx = {
        "title": "Sample",
        "author": "Author",
        "url": "https://example.com",
        "created_at_display": "2026-09-21",
        "platform": "youtube",
        "summary_html": None,
        "summary_state": "skipped_short",
        "calibrated_html": "<p>Body</p>",
        "use_speaker_recognition": False,
        "view_token": "token",
        "stats": {
            "original_length": 600,
            "calibrated_length": 500,
            "summary_length": 0,
        },
        "llm_config": None,
        "status": "success",
    }
    success_html = env.get_template("transcript.html").render(**ctx)
    assert "interrupted-banner" not in success_html
    assert "任务被中断判定" not in success_html

    interrupted_html = env.get_template("transcript.html").render(
        **{
            **ctx,
            "status": "interrupted",
            "interrupted_reason": "orphan recovered after deploy restart",
            "interrupted_at": "2026-09-21 13:04:00",
        }
    )
    assert 'id="interrupted-banner"' in interrupted_html
    assert "任务被中断判定" in interrupted_html
    assert "orphan recovered after deploy restart" in interrupted_html
    assert "interrupted-at" in interrupted_html
    assert "2026-09-21 13:04:00" in interrupted_html
    assert "Body" in interrupted_html
