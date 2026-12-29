"""Test views._prepare_success_view calibration_status/calibration_stats sourcing.

Covers the honest-status-model wiring on the read side: the warning banner in
transcript.html now needs stats.calibration_status/stats.calibration_stats for
BOTH the plain-text and speaker-aware paths (previously only the speaker-aware
path had any visibility via llm_processed.json).

All console output must be in English only (no emoji, no Chinese).
"""

from unittest.mock import Mock as _UsageRecorderMock

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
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
from video_transcript_api.cache.artifact_store import _read_artifact_snapshot
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.llm_status import CalibrationStatus


def _prepare_fixture(tmp_path):
    return _prepare_success_view({
        "cache_dir": str(tmp_path), "artifact_snapshot": _read_artifact_snapshot(tmp_path),
    })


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

        stats = _prepare_fixture(tmp_path)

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

        stats = _prepare_fixture(tmp_path)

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

        stats = _prepare_fixture(tmp_path)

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

        stats = _prepare_fixture(tmp_path)

        assert stats["calibration_status"] == CalibrationStatus.DISABLED

    def test_no_status_files_at_all_omits_calibration_status(self, tmp_path):
        """Very old plain-text caches with neither file: no crash, no fabricated warning."""
        (tmp_path / "transcript_capswriter.txt").write_text("original text", encoding="utf-8")
        (tmp_path / "llm_calibrated.txt").write_text("calibrated text", encoding="utf-8")

        stats = _prepare_fixture(tmp_path)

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
        "artifact_snapshot": _read_artifact_snapshot(tmp_path),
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
    raw_transcript = _get_view(view_data, "?raw=transcript")
    export_transcript = _get_route(view_data, "/export/view_test_token/transcript")

    assert response.status_code == 200
    assert "Original interrupted transcript" in response.text
    assert "No text available" not in response.text
    assert "原文过短未生成总结" not in response.text
    assert "<h2>原始转录</h2>" in response.text
    assert "✨ 校对文本" not in response.text
    assert 'title="复制校对文本正文"' not in response.text
    assert "?raw=calibrated" not in response.text
    assert "?page=calibrated" not in response.text
    assert "?raw=transcript" in response.text
    assert "?page=transcript" in response.text
    assert 'id="recalibrateBtn"' not in response.text
    assert en_response.status_code == 200
    assert "<h2>Original transcript</h2>" in en_response.text
    assert "✨ Proofread transcript" not in en_response.text
    assert 'title="Copy proofread transcript"' not in en_response.text
    # The calibrated entry point never answers with the bare original transcript.
    assert raw.status_code == 404
    assert "校对文本文件不存在" in raw.text
    assert "Original interrupted transcript" not in raw.text
    assert html.status_code == 404
    assert "校对文本文件不存在" in html.text
    assert "Original interrupted transcript" not in html.text
    assert export.status_code == 404
    assert "校对文本文件不存在" in export.text
    assert "Original interrupted transcript" not in export.text
    # The original transcript stays reachable through its own export entry point.
    assert raw_transcript.status_code == 200
    assert "Original interrupted transcript" in raw_transcript.text
    assert export_transcript.status_code == 200
    assert "Original interrupted transcript" in export_transcript.text


@pytest.mark.parametrize("transcript_kind", ["capswriter", "funasr"])
def test_interrupted_original_only_task_routes_exports_by_selected_source(
    tmp_path, transcript_kind
):
    """Real resolver: an original-only interrupted task must not fill the calibrated export."""
    original = "Original interrupted transcript body " * 20
    use_speaker = transcript_kind == "funasr"
    cm = CacheManager(cache_dir=str(tmp_path / "cache"))
    app = FastAPI()
    app.include_router(views_mod.router)
    try:
        transcript_data = (
            {"segments": [{"text": original}]} if use_speaker else original
        )
        saved = cm.save_cache(
            platform="youtube",
            url="https://example.com/original-only",
            media_id="original-only",
            use_speaker_recognition=use_speaker,
            transcript_data=transcript_data,
            transcript_type=transcript_kind,
            title="Original Only",
            author="Author",
        )
        task = cm.create_task(
            url="https://example.com/original-only",
            platform="youtube",
            media_id="original-only",
            use_speaker_recognition=use_speaker,
        )
        cm.update_task_status(
            task["task_id"],
            "failed",
            platform="youtube",
            media_id="original-only",
            error_message="orphan recovered after deploy restart",
        )
        assert saved["files_loc"]
        token = task["view_token"]

        with patch.object(views_mod, "cache_manager", cm), patch(
            "video_transcript_api.api.routes.views.get_config",
            return_value={"web": {}, "llm": {"structured_calibration_for_plain": True}},
        ):
            client = TestClient(app)
            page = client.get(f"/view/{token}")
            raw = client.get(f"/view/{token}?raw=calibrated")
            html = client.get(f"/view/{token}?page=calibrated")
            export = client.get(f"/export/{token}/calibrated")
            raw_transcript = client.get(f"/view/{token}?raw=transcript")
            export_transcript = client.get(f"/export/{token}/transcript")

        assert page.status_code == 200
        assert "Original interrupted transcript" in page.text
        assert "No text available" not in page.text
        assert "?raw=calibrated" not in page.text
        assert "?raw=transcript" in page.text
        for resp in (raw, html, export):
            assert resp.status_code == 404
            assert "校对文本文件不存在" in resp.text
            assert "Original interrupted transcript" not in resp.text
        for resp in (raw_transcript, export_transcript):
            assert resp.status_code == 200
            assert "Original interrupted transcript" in resp.text
    finally:
        cm.close()


def test_view_and_three_exports_share_single_resolver_source(tmp_path):
    """View page and all three exports must obey resolver's single selected source."""
    cm = CacheManager(cache_dir=str(tmp_path / "cache"))
    app = FastAPI()
    app.include_router(views_mod.router)
    try:
        # 1a. FunASR same-generation speaker-refreshed structured artifact:
        # llm_calibrated.txt keeps pre-refresh label while llm_processed.json
        # carries refreshed speaker + matching llm_status generation proof.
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
        pre_refresh_calibrated = "Speaker1：Canonical structured dialog body"
        chunk_stats = {
            "total_chunks": 1,
            "success_count": 1,
            "partial_count": 0,
            "fallback_count": 0,
            "failed_count": 0,
            "dialog_counts": {
                "applied": 1,
                "kept_original": 0,
                "unknown_id": 0,
                "duplicate_id": 0,
                "malformed": 0,
            },
            "calibration_status": "full",
        }
        (funasr_dir / "llm_calibrated.txt").write_text(
            pre_refresh_calibrated, encoding="utf-8"
        )
        (funasr_dir / "llm_processed.json").write_text(
            json.dumps(
                {
                    "dialogs": [
                        {
                            "speaker_id": "Speaker1",
                            "speaker": "Alice",
                            "text": "Canonical structured dialog body",
                        }
                    ],
                    "calibration_stats": chunk_stats,
                }
            ),
            encoding="utf-8",
        )
        (funasr_dir / "llm_status.json").write_text(
            json.dumps(
                {
                    "calibration_status": "full",
                    "calibration_stats": chunk_stats,
                    "artifact_provenance": {
                        "schema_version": "artifact-provenance-v1",
                        "layers": {
                            "calibration": {
                                "schema_version": "artifact-record-v1",
                                "recipe_version": "calibration-v1",
                                "source_fingerprint": "a" * 64,
                                "output_sha256": hashlib.sha256(
                                    pre_refresh_calibrated.encode("utf-8")
                                ).hexdigest(),
                            }
                        },
                    },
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
            assert "Alice" in resp.text
            assert "Speaker1：" not in resp.text
            assert "Raw FunASR original body" not in resp.text
        assert 'class="dialog-container"' in page.text

        # 1b. Divergent calibrated text without generation proof: calibrated wins
        (funasr_dir / "llm_status.json").unlink()
        (funasr_dir / "llm_calibrated.txt").write_text(
            "Divergent newer calibrated txt", encoding="utf-8"
        )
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
            assert "Divergent newer calibrated txt" in resp.text
            assert "Canonical structured dialog body" not in resp.text
        assert 'class="dialog-container"' not in page.text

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
        plain_body = "Plain structured dialog body"
        (plain_dir / "llm_calibrated.txt").write_text(plain_body, encoding="utf-8")
        (plain_dir / "llm_processed.json").write_text(
            json.dumps(
                {
                    "mode": "plain_structured",
                    "dialogs": [{"text": plain_body}],
                    "calibration_stats": chunk_stats,
                }
            ),
            encoding="utf-8",
        )
        (plain_dir / "llm_status.json").write_text(
            json.dumps(
                {
                    "calibration_status": "full",
                    "calibration_stats": chunk_stats,
                    "artifact_provenance": {
                        "schema_version": "artifact-provenance-v1",
                        "layers": {
                            "calibration": {
                                "schema_version": "artifact-record-v1",
                                "recipe_version": "calibration-v1",
                                "source_fingerprint": "b" * 64,
                                "output_sha256": hashlib.sha256(
                                    plain_body.encode("utf-8")
                                ).hexdigest(),
                            }
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        plain_token = plain_task["view_token"]

        for enabled, expect_dlg in ((False, False), (True, True)):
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
                assert plain_body in resp.text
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


@pytest.mark.parametrize("mode", ["funasr", "plain_structured"])
def test_two_round_recalibrate_uses_new_calibrated_across_view_and_exports(
    tmp_path, mode
):
    """Real two-round producer chain: structured round 1, then calibrate-only round 2.

    Round 1 runs the real LLMCoordinator + llm_ops._handle_llm_task to persist
    llm_processed.json, llm_calibrated.txt, and llm_status.json. Round 2 runs a
    calibrate-only plain-text round that updates llm_calibrated.txt and
    llm_status.json while leaving round 1's llm_processed.json on disk. The
    view page and all three exports must serve round 2's calibrated body.
    """
    from video_transcript_api.api.services import llm_ops
    from video_transcript_api.llm.coordinator import LLMCoordinator
    from video_transcript_api.llm.core.speaker_inferencer import SpeakerInferencer
    from video_transcript_api.utils.llm_status import (
        TRANSCRIPT_SOURCE_FINGERPRINT_KEY, transcript_source_fingerprint,
    )
    from video_transcript_api.utils.task_status import TaskStatus

    use_speaker = mode == "funasr"
    platform = "youtube"
    media_id = f"two-round-{mode}"
    url = f"https://example.com/{media_id}"

    round1_first = "First round structured opening paragraph."
    round1_second = "First round structured closing paragraph."
    round2_calibrated = "Second round recalibrated plain body content."

    cm = CacheManager(cache_dir=str(tmp_path / f"cache-{mode}"))
    app = FastAPI()
    app.include_router(views_mod.router)
    try:
        if use_speaker:
            raw_segments = [
                {
                    "speaker": "Speaker1",
                    "text": "Raw speaker one opening sentence.",
                    "start_time": 0.0,
                    "end_time": 4.0,
                },
                {
                    "speaker": "Speaker2",
                    "text": "Raw speaker two closing sentence.",
                    "start_time": 4.2,
                    "end_time": 8.0,
                },
            ]
            raw_transcript = (
                "Speaker1: Raw speaker one opening sentence.\n"
                "Speaker2: Raw speaker two closing sentence."
            )
            saved = cm.save_cache(
                platform=platform,
                url=url,
                media_id=media_id,
                use_speaker_recognition=True,
                transcript_data={"segments": raw_segments},
                transcript_type="funasr",
                title="Two Round Demo",
                author="Author",
            )
        else:
            raw_segments = [
                {
                    "text": "first round structured opening paragraph",
                    "start": 0.0,
                    "end": 4.0,
                },
                {
                    "text": "first round structured closing paragraph",
                    "start": 7.0,
                    "end": 11.0,
                },
            ]
            raw_transcript = "\n".join(seg["text"] for seg in raw_segments)
            saved = cm.save_cache(
                platform=platform,
                url=url,
                media_id=media_id,
                use_speaker_recognition=False,
                transcript_data=raw_transcript,
                transcript_type="capswriter",
                title="Two Round Demo",
                author="Author",
                extra_json_data=raw_segments,
            )

        coordinator = LLMCoordinator(
            config_dict={
                "llm": {
                    "api_key": "test-key",
                    "base_url": "https://example.invalid",
                    "calibrate_model": "test-model",
                    "summary_model": "test-model",
                    "min_chapters_threshold": 100000,
                    "min_summary_threshold": 100000,
                }
            },
            cache_dir=str(tmp_path / f"llm-cache-{mode}"),
            media_cache_manager=cm,
            usage_recorder=_UsageRecorderMock(),
        )

        round_state = {"num": 1}

        def _fake_llm_call(**kwargs):
            task_type = kwargs.get("task_type")
            if task_type == "key_info":
                return SimpleNamespace(text="", structured_output={})
            if task_type == "calibrate_chunk":
                replacements = [round1_first, round1_second]
                corrections = []
                for line in kwargs["user_prompt"].splitlines():
                    match = re.match(r"^\[(\d+)\]", line.strip())
                    if match:
                        idx = int(match.group(1))
                        corrections.append(
                            {
                                "id": idx,
                                "text": replacements[idx % len(replacements)],
                            }
                        )
                return SimpleNamespace(
                    text="", structured_output={"corrections": corrections}
                )
            if task_type in ("calibrate_segment", "calibrate_segment_retry"):
                if not use_speaker and round_state["num"] == 1:
                    return SimpleNamespace(
                        text=f"{round1_first}\n\n{round1_second}",
                        structured_output=None,
                    )
                return SimpleNamespace(text=round2_calibrated, structured_output=None)
            raise AssertionError(f"unexpected LLM call: task_type={task_type!r}")

        coordinator.llm_client.call = MagicMock(side_effect=_fake_llm_call)

        source = cm.get_cache_strict(platform, media_id, use_speaker_recognition=use_speaker, exact_variant=True)

        def _run_round(task_id, *, switch_on, calibrate_only, transcription_data):
            task_payload = {
                "task_id": task_id,
                "expected_files_loc": saved["files_loc"],
                TRANSCRIPT_SOURCE_FINGERPRINT_KEY: transcript_source_fingerprint(source["transcript_data"]),
                "url": url,
                "display_url": url,
                "platform": platform,
                "media_id": media_id,
                "video_title": "Two Round Demo",
                "author": "Author",
                "description": "",
                "transcript": raw_transcript,
                "use_speaker_recognition": use_speaker,
                "transcription_data": transcription_data,
                "is_generic": False,
                "wechat_webhook": None,
                "notification_channel": None,
                "notification_webhooks": {},
                "calibrate_only": calibrate_only,
                "processing_options": {
                    "calibrate": True,
                    "summarize": False,
                    "chapters": False,
                },
            }
            fake_infer = lambda self, **kw: {
                "mapping": {"Speaker1": "Alice", "Speaker2": "Bob"},
                "meta": {},
                "source": "llm",
            }
            with patch.object(llm_ops, "cache_manager", cm), patch.object(
                llm_ops, "llm_coordinator", coordinator
            ), patch.object(llm_ops, "llm_task_queue", MagicMock()), patch.object(
                llm_ops, "_render_completion_body", MagicMock()
            ), patch.object(
                llm_ops, "get_notification_router", lambda: MagicMock()
            ), patch.object(
                llm_ops, "_generate_title_if_needed", lambda t, title, tr: title
            ), patch.object(
                llm_ops,
                "config",
                {"llm": {"structured_calibration_for_plain": switch_on}},
            ), patch.object(
                SpeakerInferencer, "infer", fake_infer
            ):
                llm_ops._handle_llm_task(task_payload)

        # Round 1: produce structured artifact + calibrated text + llm_status.json
        task1 = cm.create_task(
            url=url,
            platform=platform,
            media_id=media_id,
            use_speaker_recognition=use_speaker,
        )
        cm.update_task_status(
            task1["task_id"],
            TaskStatus.CALIBRATING,
            platform=platform,
            media_id=media_id,
        )
        _run_round(
            task1["task_id"],
            switch_on=True,
            calibrate_only=False,
            transcription_data={"segments": raw_segments} if use_speaker else None,
        )
        assert cm.get_task_by_id(task1["task_id"])["status"] == "success"

        active = cm.get_cache(platform, media_id, use_speaker_recognition=use_speaker, exact_variant=True)
        cache_dir = Path(active["file_path"])
        round1_dir = cache_dir
        assert active["lineage"] == saved["files_loc"] and active["files_loc"] != saved["files_loc"]
        assert (cache_dir / "llm_processed.json").exists()
        assert (cache_dir / "llm_calibrated.txt").exists()
        assert (cache_dir / "llm_status.json").exists()

        token = task1["view_token"]
        with patch.object(views_mod, "cache_manager", cm), patch(
            "video_transcript_api.api.routes.views.get_config",
            return_value={"web": {}, "llm": {"structured_calibration_for_plain": True}},
        ):
            client = TestClient(app)
            page1 = client.get(f"/view/{token}")
            raw1 = client.get(f"/view/{token}?raw=calibrated")
            html1 = client.get(f"/view/{token}?page=calibrated")
            export1 = client.get(f"/export/{token}/calibrated")

        for resp in (page1, raw1, html1, export1):
            assert resp.status_code == 200
            assert round1_first in resp.text
        assert 'id="dlg-0"' in page1.text

        # Round 2: calibrate-only plain-text round; leaves round 1 llm_processed.json on disk
        round_state["num"] = 2
        task2 = cm.create_task(
            url=url,
            platform=platform,
            media_id=media_id,
            use_speaker_recognition=use_speaker,
        )
        cm.update_task_status(
            task2["task_id"],
            TaskStatus.CALIBRATING,
            platform=platform,
            media_id=media_id,
        )
        _run_round(
            task2["task_id"],
            switch_on=False,
            calibrate_only=True,
            transcription_data=None,
        )
        assert cm.get_task_by_id(task2["task_id"])["status"] == "success"
        active = cm.get_cache(platform, media_id, use_speaker_recognition=use_speaker, exact_variant=True)
        cache_dir = Path(active["file_path"])
        assert cache_dir != round1_dir and active["lineage"] == saved["files_loc"]

        # Producer state check: stale llm_processed.json remains while calibrated & status updated
        stale_processed = json.loads(
            (cache_dir / "llm_processed.json").read_text(encoding="utf-8")
        )
        assert any(
            round1_first in d.get("text", "") for d in stale_processed["dialogs"]
        )
        assert (cache_dir / "llm_calibrated.txt").read_text(encoding="utf-8") == (
            round2_calibrated
        )
        round2_status = json.loads(
            (cache_dir / "llm_status.json").read_text(encoding="utf-8")
        )
        assert "total_segments" in (round2_status.get("calibration_stats") or {})
        assert "total_chunks" not in (round2_status.get("calibration_stats") or {})
        assert stale_processed.get("calibration_generation")
        assert round2_status.get("calibration_generation")
        assert (
            stale_processed["calibration_generation"]
            != round2_status["calibration_generation"]
        )

        # View and all three exports must now serve round 2's calibrated body,
        # even with structured_calibration_for_plain enabled.
        with patch.object(views_mod, "cache_manager", cm), patch(
            "video_transcript_api.api.routes.views.get_config",
            return_value={"web": {}, "llm": {"structured_calibration_for_plain": True}},
        ):
            client = TestClient(app)
            page2 = client.get(f"/view/{token}")
            raw2 = client.get(f"/view/{token}?raw=calibrated")
            html2 = client.get(f"/view/{token}?page=calibrated")
            export2 = client.get(f"/export/{token}/calibrated")

        for resp in (page2, raw2, html2, export2):
            assert resp.status_code == 200
            assert round2_calibrated in resp.text
            assert round1_first not in resp.text
            assert round1_second not in resp.text
        assert 'id="dlg-0"' not in page2.text
    finally:
        cm.close()


def test_missing_export_artifact_returns_404_and_preserves_selected_body(tmp_path):
    """An absent optional artifact is 404 but never hides the selected body."""
    selected = "Resolver selected body without disk path"
    view_data = _funasr_view_data(tmp_path, selected, "calibrated")

    assert views_mod._read_export_content(view_data, "summary") is None
    assert views_mod._read_export_content(view_data, "calibrated") == selected

    resolver = MagicMock()
    resolver.get_view_data_by_token.return_value = view_data
    app = FastAPI()
    app.include_router(views_mod.router)
    with patch.object(views_mod, "ViewTokenResolver", return_value=resolver), patch(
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


def test_short_summary_still_exports_after_service_language_switch(tmp_path, monkeypatch):
    from video_transcript_api.utils.logging.logger import load_config

    manager = CacheManager(str(tmp_path / "cache"))
    monkeypatch.setattr(views_mod, "cache_manager", manager)
    config = load_config()
    monkeypatch.setitem(config, "language", "zh-CN")
    variant = {"platform": "youtube", "media_id": "short-summary", "use_speaker_recognition": False}
    url = "https://www.youtube.com/watch?v=short-summary"
    body = "Stored short summary fallback."
    try:
        saved = manager.save_cache(**variant, url=url, transcript_type="capswriter", transcript_data=body)
        assert manager.save_llm_result(
            **variant, expected_files_loc=saved["files_loc"], llm_type="summary", content=body,
        )
        manager.save_llm_status(
            **variant, expected_files_loc=saved["files_loc"], summary_status="skipped_short",
            artifact_provenance={
                "schema_version": "artifact-provenance-v1",
                "layers": {"summary": {"language": "zh-CN"}},
            },
        )
        task = manager.create_task(**variant, url=url)
        manager.update_task_status(task["task_id"], "success")
        token = task["view_token"]
        app = FastAPI()
        app.include_router(views_mod.router)
        with TestClient(app) as client:
            assert body in client.get(f"/export/{token}/summary").text
            monkeypatch.setitem(config, "language", "en")
            for path in (f"/view/{token}?raw=summary", f"/view/{token}?page=summary", f"/export/{token}/summary"):
                response = client.get(path)
                assert response.status_code == 200, path
                assert body in response.text, path
    finally:
        manager.close()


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
        "artifact_snapshot": _read_artifact_snapshot(tmp_path),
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
    from video_transcript_api.utils.timeutil import format_datetime_for_display

    assert format_datetime_for_display("2026-09-21 13:04:00") in body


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


def test_writer_stamps_same_calibration_generation_and_rejects_stale_structured(
    tmp_path,
):
    """#502: _save_llm_results stamps the same calibration_generation onto
    llm_status.json and llm_processed.json; a later round mints a new tag so
    view/exports reject stale structured artifacts even when stats match."""
    from src.video_transcript_api.api.services import llm_ops
    from src.video_transcript_api.api.services.view_token_resolver import (
        ViewTokenResolver,
    )
    from src.video_transcript_api.utils.llm_status import (
        CALIBRATION_GENERATION_KEY,
        CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY,
        SUMMARY_TRANSCRIPT_FINGERPRINT_KEY,
        TRANSCRIPT_SOURCE_FINGERPRINT_KEY,
        CalibrationStatus,
        transcript_source_fingerprint,
    )

    cm = CacheManager(cache_dir=str(tmp_path / "cache"))
    try:
        platform = "youtube"
        media_id = "vid-gen-writer-502"
        url = f"https://www.youtube.com/watch?v={media_id}"
        transcript_data = {
            "segments": [
                {"speaker": "Speaker1", "text": "Raw opening line", "start": 0.0, "end": 4.0},
            ]
        }
        published = cm.save_cache(
            platform=platform,
            url=url,
            media_id=media_id,
            use_speaker_recognition=True,
            transcript_data=transcript_data,
            transcript_type="funasr",
            title="Gen Tag Writer Test",
            author="Host",
        )
        gen_loc = published["files_loc"]
        task = cm.create_task(
            url=url, platform=platform, media_id=media_id, use_speaker_recognition=True,
        )
        cm.update_task_status(
            task["task_id"], "success", platform=platform, media_id=media_id,
        )
        shared_stats = {
            "total_chunks": 1,
            "success_count": 1,
            "partial_count": 0,
            "fallback_count": 0,
            "failed_count": 0,
            "calibration_status": "full",
        }
        raw_fp = transcript_source_fingerprint(transcript_data)

        with patch.object(llm_ops, "cache_manager", cm):
            llm_ops._save_llm_results(
                task_id="round-1",
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=True,
                result_dict={
                    "expected_files_loc": gen_loc,
                    "校对文本": "Alice：Round one text",
                    "内容总结": None,
                    "skip_summary": True,
                    "summary_status": None,
                    "structured_data": {
                        "dialogs": [
                            {
                                "speaker_id": "Speaker1",
                                "speaker": "Alice",
                                "text": "Round one text",
                            }
                        ],
                        "speaker_mapping": {"Speaker1": "Alice"},
                    },
                    "stats": {
                        "calibration_status": CalibrationStatus.FULL,
                        "calibration_stats": shared_stats,
                    },
                    TRANSCRIPT_SOURCE_FINGERPRINT_KEY: raw_fp,
                },
                calibrate_only=True,
                processing_options={"calibrate": True, "summarize": False, "chapters": False},
            )

        round1 = cm.get_cache(platform, media_id, use_speaker_recognition=True, exact_variant=True)
        cache_dir = Path(round1["file_path"])
        status_r1 = json.loads((cache_dir / "llm_status.json").read_text(encoding="utf-8"))
        processed_r1 = json.loads((cache_dir / "llm_processed.json").read_text(encoding="utf-8"))
        gen_r1 = status_r1.get(CALIBRATION_GENERATION_KEY)
        assert isinstance(gen_r1, str) and gen_r1
        assert processed_r1.get(CALIBRATION_GENERATION_KEY) == gen_r1
        assert status_r1.get(CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY) == raw_fp
        assert SUMMARY_TRANSCRIPT_FINGERPRINT_KEY not in status_r1
        assert processed_r1.get(TRANSCRIPT_SOURCE_FINGERPRINT_KEY) == raw_fp

        view_r1 = ViewTokenResolver(cm).get_view_data_by_token(task["view_token"])
        assert view_r1["transcript_source"] == "structured"
        assert "Round one text" in view_r1["transcript"]

        # Round 2 rewrites calibrated text without structured_data (plain fallback),
        # even carrying identical calibration_stats -> new generation rejects stale processed.
        with patch.object(llm_ops, "cache_manager", cm):
            llm_ops._save_llm_results(
                task_id="round-2",
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=True,
                result_dict={
                    "expected_files_loc": gen_loc,
                    "校对文本": "Alice：Round two calibrated body",
                    "内容总结": None,
                    "skip_summary": True,
                    "summary_status": None,
                    "structured_data": None,
                    "stats": {
                        "calibration_status": CalibrationStatus.FULL,
                        "calibration_stats": shared_stats,
                    },
                    TRANSCRIPT_SOURCE_FINGERPRINT_KEY: raw_fp,
                },
                calibrate_only=True,
                processing_options={"calibrate": True, "summarize": False, "chapters": False},
            )

        round2 = cm.get_cache(platform, media_id, use_speaker_recognition=True, exact_variant=True)
        assert round2["lineage"] == gen_loc and round2["files_loc"] != round1["files_loc"]
        cache_dir = Path(round2["file_path"])
        status_r2 = json.loads((cache_dir / "llm_status.json").read_text(encoding="utf-8"))
        gen_r2 = status_r2.get(CALIBRATION_GENERATION_KEY)
        assert isinstance(gen_r2, str) and gen_r2 != gen_r1

        view_r2 = ViewTokenResolver(cm).get_view_data_by_token(task["view_token"])
        assert view_r2["transcript_source"] == "calibrated"
        assert view_r2["transcript"] == "Alice：Round two calibrated body"
        assert view_r2["transcript_structured"] is None
    finally:
        cm.close()
