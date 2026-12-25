"""Unit tests for ViewTokenResolver extracted from CacheManager contracts."""

import hashlib
from pathlib import Path

import pytest

from src.video_transcript_api.api.services.view_token_resolver import (
    ViewTokenResolver,
)
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.errors import StorageReadError


@pytest.fixture
def cm(tmp_path):
    """Create an isolated CacheManager backed by a temporary cache directory."""
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


@pytest.fixture
def resolver(cm):
    """Create the resolver with the existing CacheManager instance."""
    return ViewTokenResolver(cm)


def _save_sample_capswriter(cm, media_id="vid1"):
    """Save a minimal transcript cache entry for a successful task."""
    return cm.save_cache(
        platform="youtube",
        url=f"https://example.com/{media_id}",
        media_id=media_id,
        use_speaker_recognition=False,
        transcript_data="Hello world. This is a test transcript.",
        transcript_type="capswriter",
        title="Test Video",
        author="Author",
        description="A test video",
    )


def _make_success_task(cm, media_id="vid1"):
    """Create a successful task linked to a saved cache entry."""
    generation = _save_sample_capswriter(cm, media_id)["files_loc"]
    task = cm.create_task(
        url=f"https://example.com/{media_id}",
        platform="youtube",
        media_id=media_id,
    )
    cm.update_task_status(
        task["task_id"], "success", platform="youtube", media_id=media_id
    )
    return {**task, "files_loc": generation}


def _save_variant_cache(cm, media_id, use_speaker_recognition, transcript):
    """Persist one cache variant with an independently verifiable transcript."""
    return cm.save_cache(
        platform="youtube",
        url=f"https://www.youtube.com/watch?v={media_id}",
        media_id=media_id,
        use_speaker_recognition=use_speaker_recognition,
        transcript_data=transcript,
        transcript_type="capswriter",
        title="Variant Video",
        author="Author",
        description="A variant test video",
    )


def _make_variant_task(cm, media_id, use_speaker_recognition):
    """Create a completed task for one variant of a generic media URL."""
    task = cm.create_task(
        url=f"https://www.youtube.com/watch?v={media_id}",
        use_speaker_recognition=use_speaker_recognition,
        platform="youtube",
        media_id=media_id,
    )
    cm.update_task_status(
        task["task_id"], "success", platform="youtube", media_id=media_id
    )
    return task


def _content_view_task_info(task):
    """Build the task_info shape `_assemble_content_view` reads directly.

    `create_task` only echoes task_id/view_token; the public path normally
    supplies the full DB row. Direct calls need created_at spelled out.
    """
    return {
        "task_id": task["task_id"],
        "view_token": task["view_token"],
        "created_at": "2026-09-21 12:00:00",
    }


def _make_failed_task(cm, media_id, error_message, *, save_transcript=None):
    """Create a failed task, optionally with a CapsWriter cache body."""
    if save_transcript is not None:
        cm.save_cache(
            platform="youtube",
            url=f"https://example.com/{media_id}",
            media_id=media_id,
            use_speaker_recognition=False,
            transcript_data=save_transcript,
            transcript_type="capswriter",
            title="Failed Video",
            author="Author",
            description="A failed video",
        )
    task = cm.create_task(
        url=f"https://example.com/{media_id}",
        platform="youtube",
        media_id=media_id,
    )
    cm.update_task_status(
        task["task_id"],
        "failed",
        platform="youtube",
        media_id=media_id,
        error_message=error_message,
    )
    return task


class TestViewTokenResolver:
    """Direct contracts moved from CacheManager's view-token methods."""

    @pytest.mark.parametrize(
        ("summary_status", "expected_state"),
        [
            ("skipped_short", "skipped_short"),
            ("failed", "failed"),
            ("pending", "pending"),
            ("disabled", "disabled"),
        ],
    )
    def test_non_generated_summary_states_have_no_placeholder(
        self, cm, resolver, summary_status, expected_state
    ):
        task = _make_success_task(cm, f"vid-{summary_status}")
        cm.save_llm_status(
            platform="youtube",
            media_id=f"vid-{summary_status}",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            summary_status=summary_status,
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["summary_state"] == expected_state
        assert view_data["summary"] is None

    def test_generated_summary_returns_real_text(self, cm, resolver):
        task = _make_success_task(cm, "vid-generated")
        cm.save_llm_result(
            platform="youtube",
            media_id="vid-generated",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            llm_type="summary",
            content="A real generated summary.",
        )
        cm.save_llm_status(
            platform="youtube",
            media_id="vid-generated",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            summary_status="generated",
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["summary_state"] == "generated"
        assert view_data["summary"] == "A real generated summary."

    def test_generated_notes_returns_real_text(self, cm, resolver):
        task = _make_success_task(cm, "vid-notes-generated")
        cm.save_llm_result(
            platform="youtube",
            media_id="vid-notes-generated",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            llm_type="notes",
            content="## Chapter\n- Detailed note.",
        )
        cm.save_llm_status(
            platform="youtube",
            media_id="vid-notes-generated",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            notes_status="generated",
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["notes_state"] == "generated"
        assert view_data["notes"] == "## Chapter\n- Detailed note."

    def test_view_keeps_zh_summary_and_notes_when_language_switches_to_en(
        self, cm, resolver
    ):
        """Switching language must not hide already-generated artifacts on the view page."""
        from video_transcript_api.utils.logging.logger import load_config

        task = _make_success_task(cm, "vid-zh-view")
        cm.save_llm_result(
            platform="youtube",
            media_id="vid-zh-view",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            llm_type="summary",
            content="cached-zh-summary",
        )
        cm.save_llm_result(
            platform="youtube",
            media_id="vid-zh-view",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            llm_type="notes",
            content="cached-zh-notes",
        )
        cm.save_llm_status(
            platform="youtube",
            media_id="vid-zh-view",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            summary_status="generated",
            notes_status="generated",
            artifact_provenance={
                "schema_version": "artifact-provenance-v1",
                "layers": {
                    "summary": {"language": "zh-CN"},
                    "notes": {"language": "zh-CN"},
                },
            },
        )
        config = load_config()
        had_key = "language" in config
        original = config.get("language")
        config["language"] = "en"
        try:
            view_data = resolver.get_view_data_by_token(task["view_token"])
            assert view_data["summary"] == "cached-zh-summary"
            assert view_data["notes"] == "cached-zh-notes"
        finally:
            if had_key:
                config["language"] = original
            else:
                config.pop("language", None)

    def test_failed_notes_has_no_placeholder_text(self, cm, resolver):
        task = _make_success_task(cm, "vid-notes-failed")
        cm.save_llm_status(
            platform="youtube",
            media_id="vid-notes-failed",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            notes_status="failed",
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["notes_state"] == "failed"
        assert view_data["notes"] is None

    def test_notes_artifact_without_generated_status_is_hidden(self, cm, resolver):
        task = _make_success_task(cm, "vid-notes-orphan")
        cm.save_llm_result(
            platform="youtube",
            media_id="vid-notes-orphan",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            llm_type="notes",
            content="orphan notes artifact",
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["notes_state"] is None
        assert view_data["notes"] is None

    def test_legacy_summary_without_status_is_skipped_short(self, cm, resolver):
        task = _make_success_task(cm, "vid-legacy")

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["summary_state"] == "skipped_short"
        assert view_data["summary"] is None

    def test_cache_data_by_token_includes_task_info(self, cm, resolver):
        task = _make_success_task(cm, "vid-cache")

        cache_data = resolver.get_cache_by_view_token(task["view_token"])

        assert cache_data is not None
        assert cache_data["task_info"]["task_id"] == task["task_id"]
        assert cache_data["transcript_data"].startswith("Hello world")

    def test_view_tokens_resolve_each_persisted_variant(self, cm, resolver):
        media_id = "vid-variant-binding"
        transcripts = {
            False: "ordinary transcript artifact",
            True: "speaker transcript artifact",
        }
        _save_variant_cache(cm, media_id, False, transcripts[False])
        _save_variant_cache(cm, media_id, True, transcripts[True])
        tasks = {
            variant: _make_variant_task(cm, media_id, variant)
            for variant in (False, True)
        }

        resolved_paths = {}
        for variant, task in tasks.items():
            view_data = resolver.get_view_data_by_token(task["view_token"])
            cache_data = resolver.get_cache_by_view_token(task["view_token"])

            assert view_data["status"] == "success"
            assert view_data["transcript"] == transcripts[variant]
            assert cache_data["transcript_data"] == transcripts[variant]
            assert bool(cache_data["use_speaker_recognition"]) is variant
            view_artifact = Path(view_data["cache_dir"]) / "transcript_capswriter.txt"
            cache_artifact = Path(cache_data["file_path"]) / "transcript_capswriter.txt"
            assert view_artifact.read_text(encoding="utf-8") == transcripts[variant]
            assert cache_artifact.read_bytes() == transcripts[variant].encode("utf-8")
            resolved_paths[variant] = cache_artifact

        assert resolved_paths[False] != resolved_paths[True]

    @pytest.mark.parametrize(
        "use_speaker_recognition", [False, 0], ids=["false", "sqlite-zero"]
    )
    def test_ordinary_task_falls_back_to_only_speaker_cache(
        self, cm, resolver, use_speaker_recognition
    ):
        media_id = "vid-speaker-cache-fallback"
        transcript = "reused speaker transcript artifact"
        _save_variant_cache(cm, media_id, True, transcript)
        task = _make_variant_task(cm, media_id, use_speaker_recognition)

        view_data = resolver.get_view_data_by_token(task["view_token"])
        cache_data = resolver.get_cache_by_view_token(task["view_token"])

        assert view_data["status"] == "success"
        assert view_data["transcript"] == transcript
        assert cache_data["transcript_data"] == transcript
        assert cache_data["use_speaker_recognition"] == 1

    @pytest.mark.parametrize(
        "use_speaker_recognition", [True, 1], ids=["true", "sqlite-one"]
    )
    def test_speaker_task_does_not_fall_back_to_only_ordinary_cache(
        self, cm, resolver, use_speaker_recognition
    ):
        media_id = "vid-no-speaker-fallback"
        _save_variant_cache(cm, media_id, False, "ordinary transcript artifact")
        task = _make_variant_task(cm, media_id, use_speaker_recognition)

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "file_cleaned"
        assert resolver.get_cache_by_view_token(task["view_token"]) is None

    def test_missing_view_token_returns_none(self, resolver):
        assert resolver.get_view_data_by_token("missing") is None
        assert resolver.get_cache_by_view_token("missing") is None

    def test_llm_config_falls_back_to_latest_task_for_shared_token(self, cm, resolver):
        _save_sample_capswriter(cm, "vid-config")
        config = {"calibrate_model": "test-model", "summary_model": "test-model"}
        original = cm.create_task(
            url="https://example.com/vid-config",
            platform="youtube",
            media_id="vid-config",
        )
        cm.update_task_status(
            original["task_id"], "success", platform="youtube", media_id="vid-config"
        )
        cm.update_task_llm_config(original["task_id"], config)
        cache_hit = cm.create_task(
            url="https://example.com/vid-config",
            platform="youtube",
            media_id="vid-config",
        )
        cm.update_task_status(
            cache_hit["task_id"], "success", platform="youtube", media_id="vid-config"
        )

        view_data = resolver.get_view_data_by_token(cache_hit["view_token"])

        assert view_data["llm_config"] == config

    def test_failed_task_with_transcript_returns_interrupted(self, cm, resolver):
        """Red E: failed task row + non-empty cache body -> interrupted."""
        reason = "orphan recovered after deploy restart"
        task = _make_failed_task(
            cm,
            "vid-interrupted-body",
            reason,
            save_transcript="Hello world. This is a test transcript.",
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "interrupted"
        assert view_data["transcript"]
        assert "Hello world" in view_data["transcript"]
        assert view_data["interrupted_reason"] == reason
        assert view_data["interrupted_at"]
        assert view_data["llm_config"] is None or isinstance(view_data["llm_config"], dict)
        assert view_data["cache_dir"]

    @pytest.mark.parametrize("has_plain_cache", [True, False])
    def test_failed_plain_task_reads_only_its_variant(self, cm, resolver, has_plain_cache):
        media_id = "vid-failed-variant"
        reason = "summary failed"
        assert _save_variant_cache(cm, media_id, True, "speaker transcript")
        if has_plain_cache:
            assert _save_variant_cache(cm, media_id, False, "plain transcript")
        task = _make_failed_task(cm, media_id, reason)

        view = resolver.get_view_data_by_token(task["view_token"])

        if has_plain_cache:
            assert view["status"] == "interrupted"
            assert view["transcript"].encode("utf-8") == b"plain transcript"
        else:
            assert view["status"] == "failed"
            assert "transcript" not in view
            assert view["message"] == reason

    def test_failed_task_with_calibrated_text_returns_interrupted(
        self, cm, resolver
    ):
        """Red E variant: llm_calibrated.txt is also a usable payload."""
        reason = "killed during summary stage"
        task = _make_failed_task(
            cm,
            "vid-interrupted-calibrated",
            reason,
            save_transcript="raw transcript body",
        )
        cm.save_llm_result(
            platform="youtube",
            media_id="vid-interrupted-calibrated",
            use_speaker_recognition=False,
            expected_files_loc=cm.get_cache("youtube", "vid-interrupted-calibrated", exact_variant=True)["files_loc"],
            llm_type="calibrated",
            content="calibrated transcript body",
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "interrupted"
        assert view_data["transcript"] == "calibrated transcript body"
        assert view_data["transcript_source"] == "calibrated"
        assert view_data["interrupted_reason"] == reason

    def test_interrupted_unknown_summary_and_original_fallback_are_honest(
        self, cm, resolver, monkeypatch
    ):
        task = _make_failed_task(
            cm,
            "vid-interrupted-unknown-summary",
            "interrupted before summary",
            save_transcript="long original transcript " * 30,
        )

        info_messages = []
        monkeypatch.setattr(
            "src.video_transcript_api.api.services.view_token_resolver.logger.info",
            lambda message, *args: info_messages.append(str(message)),
        )
        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "interrupted"
        assert view_data["summary_state"] is None
        assert view_data["transcript_source"] == "original"
        assert any(
            "view-source-fallback-original" in message for message in info_messages
        )

        cm.save_llm_status(
            platform="youtube",
            media_id="vid-interrupted-unknown-summary",
            use_speaker_recognition=False,
            expected_files_loc=cm.get_cache(
                "youtube", "vid-interrupted-unknown-summary", exact_variant=True
            )["files_loc"],
            summary_status="skipped_short",
        )
        explicit = resolver.get_view_data_by_token(task["view_token"])
        assert explicit["summary_state"] == "skipped_short"

    def test_failed_task_with_empty_transcript_stays_failed(self, cm, resolver):
        """Reverse red: cache hit without body text must stay failed."""
        reason = "orphan recovered after deploy restart"
        task = _make_failed_task(
            cm,
            "vid-empty-shell",
            reason,
            save_transcript="",
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "failed"
        assert view_data["message"] == reason
        assert "transcript" not in view_data

    def test_failed_cache_dir_without_text_fields_stays_failed(
        self, cm, resolver, monkeypatch
    ):
        """Reverse red: directory existence must not count as usable payload."""
        reason = "orphan recovered after deploy restart"
        task = _make_failed_task(cm, "vid-dir-only", reason)
        cache_dir = Path(cm.cache_dir) / "shell-only"
        cache_dir.mkdir(parents=True)
        (cache_dir / "key_info.json").write_text("{}", encoding="utf-8")

        def fake_get_cache(**kwargs):
            return {
                "title": "Shell",
                "author": "",
                "description": "",
                "file_path": str(cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": False,
                "llm_calibrated": "",
                "transcript_data": "",
            }

        monkeypatch.setattr(cm, "get_cache", fake_get_cache)

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "failed"
        assert view_data["message"] == reason
        assert "transcript" not in view_data

    @pytest.mark.parametrize("blank_calibrated", ["\n", "   "])
    def test_failed_whitespace_calibrated_falls_back_to_transcript(
        self, cm, resolver, monkeypatch, blank_calibrated
    ):
        reason = "orphan recovered after deploy restart"
        body = "actual transcript body from capswriter"
        task = _make_failed_task(cm, "vid-blank-calibrated", reason)

        def fake_get_cache(**kwargs):
            return {
                "title": "Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": False,
                "llm_calibrated": blank_calibrated,
                "transcript_data": body,
            }

        monkeypatch.setattr(cm, "get_cache", fake_get_cache)
        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "interrupted"
        assert body in view_data["transcript"]
        assert view_data["transcript"].strip() == body
        assert "转录文本获取中" not in view_data["transcript"]

    @pytest.mark.parametrize(
        ("llm_calibrated", "transcript_data"),
        [("", ""), ("\n", "   "), ("   ", "")],
    )
    def test_failed_whitespace_only_payload_stays_failed(
        self, cm, resolver, monkeypatch, llm_calibrated, transcript_data
    ):
        reason = "orphan recovered after deploy restart"
        task = _make_failed_task(cm, "vid-whitespace-only", reason)

        def fake_get_cache(**kwargs):
            return {
                "title": "Shell",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": False,
                "llm_calibrated": llm_calibrated,
                "transcript_data": transcript_data,
            }

        monkeypatch.setattr(cm, "get_cache", fake_get_cache)
        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "failed"
        assert view_data["message"] == reason

    @pytest.mark.parametrize(
        "transcript_data",
        [
            {
                "task_id": "t1",
                "segments": [
                    {"start_time": 0.0, "end_time": 1.2, "text": "hello from funasr"},
                    {"start_time": 1.2, "end_time": 2.0, "text": "second paragraph"},
                ],
            },
            [
                {"start_time": 0.0, "end_time": 1.2, "text": "hello from funasr"},
                {"start_time": 1.2, "end_time": 2.0, "text": "second paragraph"},
            ],
        ],
    )
    def test_failed_funasr_segments_return_interrupted(
        self, cm, resolver, monkeypatch, transcript_data
    ):
        reason = "orphan recovered after deploy restart"
        task = _make_failed_task(cm, "vid-funasr-ok", reason)

        def fake_get_cache(**kwargs):
            return {
                "title": "FunASR Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": True,
                "transcript_data": transcript_data,
            }

        monkeypatch.setattr(cm, "get_cache", fake_get_cache)
        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "interrupted"
        assert "hello from funasr" in view_data["transcript"]
        assert "second paragraph" in view_data["transcript"]
        assert view_data["transcript_source"] == "original"
        assert "{'" not in view_data["transcript"]
        assert "segments" not in view_data["transcript"]

    def test_failed_structured_dialogs_drive_body_without_calibrated(
        self, cm, resolver, monkeypatch
    ):
        task = _make_failed_task(
            cm, "vid-interrupted-structured", "interrupted after calibration"
        )

        def fake_get_cache(**kwargs):
            return {
                "title": "FunASR Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": True,
                "transcript_data": {"segments": [{"text": "raw original"}]},
                "llm_processed": {
                    "dialogs": [
                        {"speaker": "Alice", "text": "structured calibrated body"}
                    ]
                },
            }

        monkeypatch.setattr(cm, "get_cache", fake_get_cache)
        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "interrupted"
        assert view_data["transcript"] == "Alice: structured calibrated body"
        assert view_data["transcript_source"] == "structured"
        assert "raw original" not in view_data["transcript"]

    def test_plain_structured_artifact_respects_config_boundary(
        self, cm, resolver, monkeypatch
    ):
        failed_only_structured = _make_failed_task(
            cm, "vid-plain-structured-only", "interrupted after plain structured"
        )
        plain_structured_payload = {
            "mode": "plain_structured",
            "dialogs": [{"text": "Plain structured paragraph"}],
        }

        def fake_only_plain_structured(**kwargs):
            return {
                "title": "Plain Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": False,
                "transcript_data": "",
                "llm_processed": plain_structured_payload,
            }

        monkeypatch.setattr(cm, "get_cache", fake_only_plain_structured)
        monkeypatch.setattr(
            "src.video_transcript_api.api.services.view_token_resolver.get_config",
            lambda: {"llm": {"structured_calibration_for_plain": False}},
        )
        gated_off = resolver.get_view_data_by_token(
            failed_only_structured["view_token"]
        )
        assert gated_off["status"] == "failed"
        assert "transcript" not in gated_off

        monkeypatch.setattr(
            "src.video_transcript_api.api.services.view_token_resolver.get_config",
            lambda: {"llm": {"structured_calibration_for_plain": True}},
        )
        gated_on = resolver.get_view_data_by_token(
            failed_only_structured["view_token"]
        )
        assert gated_on["status"] == "interrupted"
        assert gated_on["transcript_source"] == "structured"
        assert gated_on["transcript"] == "Plain structured paragraph"
        assert gated_on["transcript_structured"] == plain_structured_payload

        def fake_plain_with_original(**kwargs):
            return {
                "title": "Plain Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": False,
                "transcript_data": "Raw original transcript",
                "llm_processed": plain_structured_payload,
            }

        monkeypatch.setattr(cm, "get_cache", fake_plain_with_original)
        monkeypatch.setattr(
            "src.video_transcript_api.api.services.view_token_resolver.get_config",
            lambda: {"llm": {"structured_calibration_for_plain": False}},
        )
        fallback_original = resolver.get_view_data_by_token(
            failed_only_structured["view_token"]
        )
        assert fallback_original["status"] == "interrupted"
        assert fallback_original["transcript_source"] == "original"
        assert fallback_original["transcript"] == "Raw original transcript"
        assert fallback_original["transcript_structured"] is None

        def fake_funasr_structured(**kwargs):
            return {
                "title": "FunASR Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": True,
                "transcript_data": {"segments": [{"text": "Raw funasr"}]},
                "llm_processed": {
                    "dialogs": [{"speaker": "Alice", "text": "FunASR dialog"}]
                },
            }

        monkeypatch.setattr(cm, "get_cache", fake_funasr_structured)
        funasr_still_structured = resolver.get_view_data_by_token(
            failed_only_structured["view_token"]
        )
        assert funasr_still_structured["transcript_source"] == "structured"
        assert funasr_still_structured["transcript"] == "Alice: FunASR dialog"

    def test_structured_requires_same_generation_link(
        self, cm, resolver, monkeypatch
    ):
        task = _make_success_task(cm, "vid-generation-link")
        chunk_stats = {
            "total_chunks": 1,
            "success_count": 1,
            "partial_count": 0,
            "fallback_count": 0,
            "failed_count": 0,
            "dialog_counts": {
                "applied": 2,
                "kept_original": 0,
                "unknown_id": 0,
                "duplicate_id": 0,
                "malformed": 0,
            },
            "calibration_status": "full",
        }
        plain_stats = {
            "total_segments": 1,
            "calibrated_segments": 1,
            "fallback_segments": 0,
            "low_quality_segments": 0,
        }
        same_gen_calibrated = "Alice：First line\n\nBob：Second line"
        pre_refresh_calibrated = "Speaker1：First line\n\nSpeaker2：Second line"
        structured_payload = {
            "dialogs": [
                {"speaker_id": "Speaker1", "speaker": "Alice", "text": "First line"},
                {"speaker_id": "Speaker2", "speaker": "Bob", "text": "Second line"},
            ],
            "calibration_stats": chunk_stats,
        }

        def _provenance(text: str) -> dict:
            return {
                "schema_version": "artifact-provenance-v1",
                "layers": {
                    "calibration": {
                        "schema_version": "artifact-record-v1",
                        "recipe_version": "calibration-v1",
                        "source_fingerprint": "a" * 64,
                        "output_sha256": hashlib.sha256(
                            text.encode("utf-8")
                        ).hexdigest(),
                    }
                },
            }

        def _cache(calibrated: str, llm_status: dict, processed: dict = structured_payload):
            return {
                "title": "Generation Link Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": True,
                "transcript_data": {"segments": [{"text": "Raw original"}]},
                "llm_calibrated": calibrated,
                "llm_processed": processed,
                "llm_status": llm_status,
            }

        # 1. Exact same generation -> structured wins
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: _cache(
                same_gen_calibrated,
                {
                    "calibration_status": "full",
                    "calibration_stats": chunk_stats,
                    "artifact_provenance": _provenance(same_gen_calibrated),
                },
            ),
        )
        same_gen = resolver.get_view_data_by_token(task["view_token"])
        assert same_gen["transcript_source"] == "structured"
        assert same_gen["transcript_structured"] == structured_payload

        # 2. Same generation after speaker-name refresh -> structured still wins
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: _cache(
                pre_refresh_calibrated,
                {
                    "calibration_status": "full",
                    "calibration_stats": chunk_stats,
                    "artifact_provenance": _provenance(pre_refresh_calibrated),
                },
            ),
        )
        refreshed = resolver.get_view_data_by_token(task["view_token"])
        assert refreshed["transcript_source"] == "structured"
        assert refreshed["transcript"] == "Alice: First line\nBob: Second line"

        # 3. Fast-track pending with matching disabled chunk stats -> structured wins
        fast_track_stats = {
            **chunk_stats,
            "total_chunks": 0,
            "success_count": 0,
            "calibration_status": "disabled",
        }
        fast_track_payload = {
            **structured_payload,
            "calibration_stats": fast_track_stats,
        }
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: _cache(
                same_gen_calibrated,
                {
                    "calibration_status": "pending",
                    "calibration_stats": fast_track_stats,
                    "artifact_provenance": _provenance(same_gen_calibrated),
                },
                processed=fast_track_payload,
            ),
        )
        fast_track_view = resolver.get_view_data_by_token(task["view_token"])
        assert fast_track_view["transcript_source"] == "structured"

        # 4. Plain-text recalibrate updated llm_status.calibration_stats -> calibrated wins
        # even if calibrated text happens to match round 1 dialogs
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: _cache(
                same_gen_calibrated,
                {
                    "calibration_status": "full",
                    "calibration_stats": plain_stats,
                    "artifact_provenance": _provenance(same_gen_calibrated),
                },
            ),
        )
        plain_recal = resolver.get_view_data_by_token(task["view_token"])
        assert plain_recal["transcript_source"] == "calibrated"
        assert plain_recal["transcript"] == same_gen_calibrated
        assert plain_recal["transcript_structured"] is None

        # 5. output_sha256 mismatch -> calibrated wins
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: _cache(
                "Updated calibrated outside status",
                {
                    "calibration_status": "full",
                    "calibration_stats": chunk_stats,
                    "artifact_provenance": _provenance(same_gen_calibrated),
                },
            ),
        )
        hash_mismatch = resolver.get_view_data_by_token(task["view_token"])
        assert hash_mismatch["transcript_source"] == "calibrated"
        assert hash_mismatch["transcript"] == "Updated calibrated outside status"
        assert hash_mismatch["transcript_structured"] is None

        # 6. No llm_status and divergent text -> calibrated wins
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: _cache("Divergent calibrated body", {}),
        )
        divergent = resolver.get_view_data_by_token(task["view_token"])
        assert divergent["transcript_source"] == "calibrated"
        assert divergent["transcript"] == "Divergent calibrated body"
        assert divergent["transcript_structured"] is None

    def test_structured_prefers_explicit_calibration_generation_tag(
        self, cm, resolver, monkeypatch
    ):
        """#502: explicit calibration_generation governs match/mismatch first;
        legacy caches without generation tags stay compatible."""
        from src.video_transcript_api.utils.llm_status import (
            CALIBRATION_GENERATION_KEY,
        )

        task = _make_success_task(cm, "vid-explicit-gen-tag")
        identical_stats = {
            "total_chunks": 1,
            "success_count": 1,
            "partial_count": 0,
            "fallback_count": 0,
            "failed_count": 0,
            "calibration_status": "full",
        }
        calibrated_text = "Alice：First line\n\nBob：Second line"
        base_processed = {
            "dialogs": [
                {"speaker_id": "Speaker1", "speaker": "Alice", "text": "First line"},
                {"speaker_id": "Speaker2", "speaker": "Bob", "text": "Second line"},
            ],
            "calibration_stats": identical_stats,
        }

        def _cache(llm_status: dict, processed: dict):
            return {
                "title": "Generation Tag Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": True,
                "transcript_data": {"segments": [{"text": "Raw"}]},
                "llm_calibrated": calibrated_text,
                "llm_processed": processed,
                "llm_status": llm_status,
            }

        # 1. Both carry mismatched calibration_generation -> reject even when
        #    calibration_stats and dialog text match identically.
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: _cache(
                {
                    "calibration_status": "full",
                    "calibration_stats": identical_stats,
                    CALIBRATION_GENERATION_KEY: "gen-round-2",
                },
                {**base_processed, CALIBRATION_GENERATION_KEY: "gen-round-1"},
            ),
        )
        mismatched = resolver.get_view_data_by_token(task["view_token"])
        assert mismatched["transcript_source"] == "calibrated"
        assert mismatched["transcript_structured"] is None

        # 2. Status carries generation tag, stale legacy processed lacks it -> reject.
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: _cache(
                {
                    "calibration_status": "full",
                    "calibration_stats": identical_stats,
                    CALIBRATION_GENERATION_KEY: "gen-round-2",
                },
                dict(base_processed),
            ),
        )
        unmarked_stale = resolver.get_view_data_by_token(task["view_token"])
        assert unmarked_stale["transcript_source"] == "calibrated"
        assert unmarked_stale["transcript_structured"] is None

        # 3. Both carry matching calibration_generation -> accept structured
        #    even without stats-based inference.
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: _cache(
                {
                    "calibration_status": "full",
                    CALIBRATION_GENERATION_KEY: "gen-round-2",
                },
                {
                    "dialogs": [
                        {"speaker": "Alice", "text": "Refreshed text"},
                    ],
                    CALIBRATION_GENERATION_KEY: "gen-round-2",
                },
            ),
        )
        matched = resolver.get_view_data_by_token(task["view_token"])
        assert matched["transcript_source"] == "structured"
        assert matched["transcript"] == "Alice: Refreshed text"

        # 4. Legacy cache lacking generation tags on both sides stays compatible.
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: _cache(
                {
                    "calibration_status": "full",
                    "calibration_stats": identical_stats,
                },
                dict(base_processed),
            ),
        )
        legacy = resolver.get_view_data_by_token(task["view_token"])
        assert legacy["transcript_source"] == "structured"

    def test_default_resolver_config_read_error_matches_view_and_export_routes(
        self, cm, resolver, monkeypatch
    ):
        from src.video_transcript_api.api.routes import views as views_mod

        success_task = _make_success_task(cm, "vid-config-err-success")
        failed_task = _make_failed_task(
            cm, "vid-config-err-failed", "interrupted during llm"
        )
        plain_structured_payload = {
            "mode": "plain_structured",
            "dialogs": [{"text": "Plain structured body"}],
        }
        warnings = []

        def _broken_config():
            raise RuntimeError("config unreadable")

        monkeypatch.setattr(
            "src.video_transcript_api.api.services.view_token_resolver.get_config",
            _broken_config,
        )
        monkeypatch.setattr(
            "src.video_transcript_api.api.routes.views.get_config",
            _broken_config,
        )
        monkeypatch.setattr(
            "src.video_transcript_api.api.services.view_token_resolver.logger.warning",
            lambda message, *args: warnings.append(str(message)),
        )

        # Parity with view/export route config helper: both fall back to False
        assert views_mod._read_plain_structured_enabled() is False

        # 1. plain_structured + calibrated -> falls back to calibrated, not None
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: {
                "title": "Plain Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": False,
                "transcript_data": "Original fallback text",
                "llm_calibrated": "Plain calibrated fallback",
                "llm_processed": plain_structured_payload,
            },
        )
        with_calibrated = resolver.get_view_data_by_token(
            success_task["view_token"]
        )
        assert with_calibrated is not None
        assert with_calibrated["status"] == "success"
        assert with_calibrated["transcript_source"] == "calibrated"
        assert with_calibrated["transcript"] == "Plain calibrated fallback"
        assert with_calibrated["transcript_structured"] is None
        assert any(
            "Failed to read llm.structured_calibration_for_plain" in msg
            for msg in warnings
        )

        # 2. Interrupted plain_structured + original -> falls back to original
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: {
                "title": "Plain Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": False,
                "transcript_data": "Original fallback text",
                "llm_processed": plain_structured_payload,
            },
        )
        with_original = resolver.get_view_data_by_token(failed_task["view_token"])
        assert with_original is not None
        assert with_original["status"] == "interrupted"
        assert with_original["transcript_source"] == "original"
        assert with_original["transcript"] == "Original fallback text"

        # 3. Interrupted plain_structured ONLY -> stays failed, not None
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: {
                "title": "Plain Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": False,
                "transcript_data": "",
                "llm_processed": plain_structured_payload,
            },
        )
        only_plain = resolver.get_view_data_by_token(failed_task["view_token"])
        assert only_plain is not None
        assert only_plain["status"] == "failed"

        # 4. FunASR structured ignores plain_structured config failure
        monkeypatch.setattr(
            cm,
            "get_cache",
            lambda **kw: {
                "title": "FunASR Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": True,
                "transcript_data": {"segments": [{"text": "Raw funasr"}]},
                "llm_processed": {
                    "dialogs": [{"speaker": "Alice", "text": "FunASR dialog"}]
                },
            },
        )
        funasr_view = resolver.get_view_data_by_token(failed_task["view_token"])
        assert funasr_view is not None
        assert funasr_view["status"] == "interrupted"
        assert funasr_view["transcript_source"] == "structured"
        assert funasr_view["transcript"] == "Alice: FunASR dialog"

    @pytest.mark.parametrize(
        "transcript_data",
        [
            {"task_id": "t1", "segments": []},
            {"task_id": "t1", "segments": [{"start_time": 0.0, "end_time": 1.0}]},
            {"task_id": "t1", "segments": [{"text": "   "}]},
        ],
    )
    def test_failed_funasr_dict_without_text_stays_failed(
        self, cm, resolver, monkeypatch, transcript_data
    ):
        reason = "orphan recovered after deploy restart"
        task = _make_failed_task(cm, "vid-funasr-empty", reason)

        def fake_get_cache(**kwargs):
            return {
                "title": "FunASR Video",
                "author": "",
                "description": "",
                "file_path": str(cm.cache_dir),
                "platform": "youtube",
                "use_speaker_recognition": True,
                "transcript_data": transcript_data,
            }

        monkeypatch.setattr(cm, "get_cache", fake_get_cache)
        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "failed"
        assert view_data["message"] == reason

    def test_success_funasr_dict_renders_segments_as_text(self, cm, resolver):
        """Red E: success + FunASR dict body -> segment text, never dict repr."""
        task = _make_success_task(cm, "vid-success-dict")

        payload = resolver._assemble_content_view(
            _content_view_task_info(task),
            {
                "title": "Speaker Recognition Video",
                "file_path": str(cm.cache_dir),
                "use_speaker_recognition": True,
                "transcript_data": {
                    "task_id": "t1",
                    "segments": [
                        {"start_time": 0.0, "end_time": 1.0, "text": "第一段"},
                        {"start_time": 1.0, "end_time": 2.0, "text": "第二段"},
                    ],
                },
            },
            "https://example.com/watch?v=vid-success-dict",
            status="success",
        )

        assert "第一段" in payload["transcript"]
        assert "第二段" in payload["transcript"]
        assert "{'" not in payload["transcript"]
        assert "segments" not in payload["transcript"]

    def test_success_funasr_dict_without_text_shows_placeholder(self, cm, resolver):
        """Red E: success + dict body with no usable text -> existing placeholder."""
        task = _make_success_task(cm, "vid-success-empty-dict")

        payload = resolver._assemble_content_view(
            _content_view_task_info(task),
            {
                "file_path": str(cm.cache_dir),
                "transcript_data": {"task_id": "t1", "segments": []},
            },
            "https://example.com/watch?v=vid-success-empty-dict",
            status="success",
        )

        assert payload["transcript"] == "转录文本获取中..."

    def test_failed_task_without_cache_keeps_default_failed_page(self, cm, resolver):
        task = _make_failed_task(cm, "vid-no-cache", "download failed")

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "failed"
        assert view_data["message"] == "download failed"
        assert "transcript" not in view_data

    def test_failed_task_without_error_message_uses_default_copy(self, cm, resolver):
        task = cm.create_task(
            url="https://example.com/vid-default-msg",
            platform="youtube",
            media_id="vid-default-msg",
        )
        cm.update_task_status(
            task["task_id"],
            "failed",
            platform="youtube",
            media_id="vid-default-msg",
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "failed"
        assert view_data["message"] == "转录任务失败，请重新提交"

    def test_success_task_still_returns_success(self, cm, resolver):
        task = _make_success_task(cm, "vid-still-success")

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "success"
        assert "interrupted_reason" not in view_data

    @pytest.mark.parametrize(
        ("task_status", "expected_view_status"),
        [
            ("queued", "processing"),
            ("processing", "processing"),
            ("calibrating", "processing"),
        ],
    )
    def test_in_flight_statuses_stay_processing(
        self, cm, resolver, task_status, expected_view_status
    ):
        _save_sample_capswriter(cm, f"vid-{task_status}")
        task = cm.create_task(
            url=f"https://example.com/vid-{task_status}",
            platform="youtube",
            media_id=f"vid-{task_status}",
        )
        cm.update_task_status(
            task["task_id"],
            task_status,
            platform="youtube",
            media_id=f"vid-{task_status}",
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == expected_view_status
        assert "transcript" not in view_data

    def test_success_without_cache_returns_file_cleaned(self, cm, resolver):
        task = cm.create_task(
            url="https://example.com/vid-cleaned",
            platform="youtube",
            media_id="vid-cleaned",
        )
        cm.update_task_status(
            task["task_id"],
            "success",
            platform="youtube",
            media_id="vid-cleaned",
        )

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "file_cleaned"

    def test_success_without_platform_returns_incomplete(self, cm, resolver):
        task = cm.create_task(url="https://example.com/vid-incomplete")
        cm.update_task_status(task["task_id"], "success")

        view_data = resolver.get_view_data_by_token(task["view_token"])

        assert view_data["status"] == "incomplete"


class TestDownloadSourceViewTokenIsolation:
    """ViewTokenResolver must read each download_source and native namespace separately."""

    def test_view_tokens_read_their_own_namespace_and_keep_display_url(self, cm, resolver):
        url = "https://www.youtube.com/watch?v=vid_vtr_iso"
        secret_a = "vtr_secret_tok_a"
        secret_b = "vtr_secret_tok_b"
        dl_a = f"https://cdn.example.com/vtr/a.mp4?token={secret_a}"
        dl_b = f"https://cdn.example.com/vtr/b.mp4?token={secret_b}"

        native_task = cm.create_task(url=url, platform="youtube", media_id="vid_vtr_iso")
        dl_a_task = cm.create_task(
            url=url, platform="youtube", media_id="vid_vtr_iso", download_url=dl_a
        )
        dl_b_task = cm.create_task(
            url=url, platform="youtube", media_id="vid_vtr_iso", download_url=dl_b
        )
        dl_a_spk_task = cm.create_task(
            url=url,
            platform="youtube",
            media_id="vid_vtr_iso",
            download_url=dl_a,
            use_speaker_recognition=True,
        )

        cm.save_cache(
            platform="youtube",
            url=url,
            media_id="vid_vtr_iso",
            use_speaker_recognition=False,
            transcript_data="native view body",
            transcript_type="capswriter",
            title="Native Title",
        )
        dl_a_cache = cm.save_cache(
            platform="youtube",
            url=url,
            media_id="vid_vtr_iso",
            use_speaker_recognition=False,
            transcript_data="download A view body",
            transcript_type="capswriter",
            title="Download A Title",
            download_url=dl_a,
        )
        dl_b_cache = cm.save_cache(
            platform="youtube",
            url=url,
            media_id="vid_vtr_iso",
            use_speaker_recognition=False,
            transcript_data="download B view body",
            transcript_type="capswriter",
            title="Download B Title",
            download_url=dl_b,
        )
        dl_a_spk_cache = cm.save_cache(
            platform="youtube",
            url=url,
            media_id="vid_vtr_iso",
            use_speaker_recognition=True,
            transcript_data={"segments": [{"speaker": "spk1", "text": "download A speaker body"}]},
            transcript_type="funasr",
            title="Download A Speaker Title",
            download_url=dl_a,
        )

        cm.update_task_status(
            native_task["task_id"], "success", platform="youtube", media_id="vid_vtr_iso"
        )
        cm.update_task_status(
            dl_a_task["task_id"],
            "success",
            platform=dl_a_cache["platform"],
            media_id=dl_a_cache["media_id"],
            download_url=dl_a,
        )
        cm.update_task_status(
            dl_b_task["task_id"],
            "success",
            platform=dl_b_cache["platform"],
            media_id=dl_b_cache["media_id"],
            download_url=dl_b,
        )
        cm.update_task_status(
            dl_a_spk_task["task_id"],
            "success",
            platform=dl_a_spk_cache["platform"],
            media_id=dl_a_spk_cache["media_id"],
            download_url=dl_a,
        )

        native_view = resolver.get_view_data_by_token(native_task["view_token"])
        dl_a_view = resolver.get_view_data_by_token(dl_a_task["view_token"])
        dl_b_view = resolver.get_view_data_by_token(dl_b_task["view_token"])
        dl_a_spk_view = resolver.get_view_data_by_token(dl_a_spk_task["view_token"])

        assert native_view["transcript"] == "native view body"
        assert native_view["url"] == url
        assert dl_a_view["transcript"] == "download A view body"
        assert dl_a_view["url"] == url
        assert secret_a not in (dl_a_view["cache_dir"] or "")
        assert dl_b_view["transcript"] == "download B view body"
        assert dl_b_view["url"] == url
        assert secret_b not in (dl_b_view["cache_dir"] or "")
        assert dl_a_spk_view["transcript"] == "download A speaker body"
        assert bool(dl_a_spk_view["use_speaker_recognition"]) is True

        assert (
            resolver.get_cache_by_view_token(native_task["view_token"])["transcript_data"]
            == "native view body"
        )
        assert (
            resolver.get_cache_by_view_token(dl_a_task["view_token"])["transcript_data"]
            == "download A view body"
        )
        assert (
            resolver.get_cache_by_view_token(dl_b_task["view_token"])["transcript_data"]
            == "download B view body"
        )

    def test_legacy_download_url_task_row_does_not_read_native_cache(self, cm, resolver):
        url = "https://www.youtube.com/watch?v=vid_vtr_legacy"
        legacy_dl = "https://cdn.example.com/vtr/legacy.mp4?sig=vtr_legacy_query_marker"

        cm.save_cache(
            platform="youtube",
            url=url,
            media_id="vid_vtr_legacy",
            use_speaker_recognition=False,
            transcript_data="native only content",
            transcript_type="capswriter",
            title="Native Only",
        )
        with cm._get_cursor() as cursor:
            cursor.execute(
                """INSERT INTO task_status
                   (task_id, view_token, url, download_url, use_speaker_recognition,
                    status, platform, media_id)
                   VALUES (?, ?, ?, ?, 0, 'success', 'youtube', 'vid_vtr_legacy')""",
                ("task_vtr_legacy_ok", "view_vtr_legacy_ok", url, legacy_dl),
            )
            cursor.execute(
                """INSERT INTO task_status
                   (task_id, view_token, url, download_url, use_speaker_recognition,
                    status, platform, media_id, error_message)
                   VALUES (?, ?, ?, ?, 0, 'failed', 'youtube', 'vid_vtr_legacy', 'dl failed')""",
                ("task_vtr_legacy_fail", "view_vtr_legacy_fail", url, legacy_dl),
            )
            cursor.execute(
                "INSERT INTO view_token_issued_source (view_token, issued_url) VALUES (?, ?)",
                ("view_vtr_legacy_ok", url),
            )
            cursor.execute(
                "INSERT INTO view_token_issued_source (view_token, issued_url) VALUES (?, ?)",
                ("view_vtr_legacy_fail", url),
            )

        ok_view = resolver.get_view_data_by_token("view_vtr_legacy_ok")
        fail_view = resolver.get_view_data_by_token("view_vtr_legacy_fail")

        assert ok_view["status"] == "file_cleaned"
        assert "transcript" not in ok_view
        assert resolver.get_cache_by_view_token("view_vtr_legacy_ok") is None
        assert fail_view["status"] == "failed"
        assert "transcript" not in fail_view

    @staticmethod
    def _insert_legacy_task_row(
        cm,
        *,
        task_id: str,
        view_token: str,
        url: str,
        download_url: str,
        status: str,
        platform: str,
        media_id: str,
        error_message: str = None,
        use_speaker_recognition: int = 0,
    ):
        """Insert a legacy task_status row + issued source URL directly."""
        with cm._get_cursor() as cursor:
            cursor.execute(
                """INSERT INTO task_status
                   (task_id, view_token, url, download_url, use_speaker_recognition,
                    status, platform, media_id, error_message)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    view_token,
                    url,
                    download_url,
                    use_speaker_recognition,
                    status,
                    platform,
                    media_id,
                    error_message,
                ),
            )
            cursor.execute(
                "INSERT INTO view_token_issued_source (view_token, issued_url) VALUES (?, ?)",
                (view_token, url),
            )

    def test_legacy_generic_download_url_success_reads_generic_cache_and_logs(
        self, cm, resolver, monkeypatch
    ):
        page_url = "https://page.example.com/item/legacy-generic"
        dl_url = "https://cdn.example.com/media/legacy-generic.mp4?token=secret_legacy"
        old_hex16 = "a1b2c3d4e5f60718"

        saved = cm.save_cache(
            platform="generic",
            url=page_url,
            media_id=old_hex16,
            use_speaker_recognition=False,
            transcript_data="legacy generic transcript body",
            transcript_type="capswriter",
            title="Legacy Generic Video",
        )
        cm.save_llm_result(
            platform="generic",
            media_id=old_hex16,
            use_speaker_recognition=False,
            expected_files_loc=saved["files_loc"],
            llm_type="summary",
            content="legacy generic summary body",
        )
        cm.save_llm_status(
            platform="generic",
            media_id=old_hex16,
            use_speaker_recognition=False,
            expected_files_loc=saved["files_loc"],
            summary_status="generated",
        )
        self._insert_legacy_task_row(
            cm,
            task_id="task_legacy_gen_ok",
            view_token="view_legacy_gen_ok",
            url=page_url,
            download_url=dl_url,
            status="success",
            platform="generic",
            media_id=old_hex16,
        )

        info_messages = []
        monkeypatch.setattr(
            "src.video_transcript_api.api.services.view_token_resolver.logger.info",
            lambda message, *args: info_messages.append(str(message)),
        )

        view_data = resolver.get_view_data_by_token("view_legacy_gen_ok")
        cache_data = resolver.get_cache_by_view_token("view_legacy_gen_ok")

        assert view_data["status"] == "success"
        assert view_data["transcript"] == "legacy generic transcript body"
        assert view_data["summary_state"] == "generated"
        assert view_data["summary"] == "legacy generic summary body"
        assert view_data["url"] == page_url
        assert cache_data is not None
        assert cache_data["platform"] == "generic"
        assert cache_data["media_id"] == old_hex16
        assert cache_data["transcript_data"] == "legacy generic transcript body"
        assert cache_data["task_info"]["task_id"] == "task_legacy_gen_ok"
        assert any(
            "legacy-generic-download-url-view-fallback" in msg
            for msg in info_messages
        )
        assert all("secret_legacy" not in msg for msg in info_messages)

    def test_legacy_generic_download_url_failed_with_cache_returns_interrupted(
        self, cm, resolver
    ):
        page_url = "https://page.example.com/item/legacy-generic-fail"
        dl_url = "https://cdn.example.com/media/legacy-generic-fail.mp4"
        old_hex16 = "1122334455667788"

        cm.save_cache(
            platform="generic",
            url=page_url,
            media_id=old_hex16,
            use_speaker_recognition=False,
            transcript_data="legacy interrupted transcript",
            transcript_type="capswriter",
            title="Legacy Generic Interrupted",
        )
        self._insert_legacy_task_row(
            cm,
            task_id="task_legacy_gen_fail",
            view_token="view_legacy_gen_fail",
            url=page_url,
            download_url=dl_url,
            status="failed",
            platform="generic",
            media_id=old_hex16,
            error_message="summary timeout",
        )

        # Exact-variant boundary: failed plain task with only legacy speaker cache stays failed
        speaker_only_id = "2233445566778899"
        cm.save_cache(
            platform="generic",
            url=page_url,
            media_id=speaker_only_id,
            use_speaker_recognition=True,
            transcript_data={"segments": [{"speaker": "spk1", "text": "speaker only"}]},
            transcript_type="funasr",
            title="Speaker Only",
        )
        self._insert_legacy_task_row(
            cm,
            task_id="task_legacy_gen_fail_spk",
            view_token="view_legacy_gen_fail_spk",
            url=page_url,
            download_url="https://cdn.example.com/media/legacy-generic-fail-spk.mp4",
            status="failed",
            platform="generic",
            media_id=speaker_only_id,
            error_message="failed before plain",
            use_speaker_recognition=0,
        )

        view_data = resolver.get_view_data_by_token("view_legacy_gen_fail")
        speaker_only_view = resolver.get_view_data_by_token("view_legacy_gen_fail_spk")

        assert view_data["status"] == "interrupted"
        assert view_data["transcript"] == "legacy interrupted transcript"
        assert view_data["interrupted_reason"] == "summary timeout"
        assert speaker_only_view["status"] == "failed"
        assert "transcript" not in speaker_only_view

    def test_faulty_exact_generation_does_not_fall_back(self, cm, resolver):
        media = {"platform": "generic", "media_id": "99aabbccddeeff00", "url": "https://example.com/view"}
        download_url = "https://cdn.example.com/video.mp4"
        self._insert_legacy_task_row(cm, **media, download_url=download_url, status="success",
                                     task_id="task-strict", view_token="view-strict")
        cm.save_cache(**media, use_speaker_recognition=False,
                      transcript_data="legacy body", transcript_type="capswriter")
        cm.save_cache(**media, download_url=download_url, use_speaker_recognition=True,
                      transcript_data="speaker body", transcript_type="capswriter")
        saved = cm.save_cache(**media, download_url=download_url, use_speaker_recognition=False,
                              transcript_data="exact body", transcript_type="capswriter")
        transcript = cm.cache_dir / saved["files_loc"] / "transcript_capswriter.txt"
        hidden = transcript.rename(transcript.with_suffix(".offline"))
        try:
            with pytest.raises(StorageReadError):
                resolver.get_view_data_by_token("view-strict")
            with pytest.raises(StorageReadError):
                resolver.get_cache_by_view_token("view-strict")
        finally:
            hidden.rename(transcript)
        assert resolver.get_view_data_by_token("view-strict")["transcript"] == "exact body"
        assert resolver.get_cache_by_view_token("view-strict")["transcript_data"] == "exact body"

    def test_corrupted_processed_sidecar_fails_strict_view_read(self, cm, resolver):
        task = _make_success_task(cm, "vid-corrupt-processed")
        cm.save_llm_result(
            platform="youtube",
            media_id="vid-corrupt-processed",
            use_speaker_recognition=False,
            expected_files_loc=task["files_loc"],
            llm_type="calibrated",
            content="calibrated fallback body",
        )
        processed_file = cm.cache_dir / task["files_loc"] / "llm_processed.json"
        processed_file.write_text("{corrupt", encoding="utf-8")

        with pytest.raises(StorageReadError) as view_err:
            resolver.get_view_data_by_token(task["view_token"])
        assert view_err.value.retryable is False
        with pytest.raises(StorageReadError) as cache_err:
            resolver.get_cache_by_view_token(task["view_token"])
        assert cache_err.value.retryable is False

    def test_legacy_generic_fallback_yields_to_new_download_source_cache(
        self, cm, resolver, monkeypatch
    ):
        page_url = "https://page.example.com/item/generic-both-ns"
        dl_url = "https://cdn.example.com/media/both-ns.mp4"
        old_hex16 = "99aabbccddeeff00"

        cm.save_cache(
            platform="generic",
            url=page_url,
            media_id=old_hex16,
            use_speaker_recognition=False,
            transcript_data="old generic namespace body",
            transcript_type="capswriter",
            title="Old Generic",
        )
        self._insert_legacy_task_row(
            cm,
            task_id="task_gen_both_ns",
            view_token="view_gen_both_ns",
            url=page_url,
            download_url=dl_url,
            status="success",
            platform="generic",
            media_id=old_hex16,
        )

        info_messages = []
        monkeypatch.setattr(
            "src.video_transcript_api.api.services.view_token_resolver.logger.info",
            lambda message, *args: info_messages.append(str(message)),
        )

        # Before new namespace exists, legacy generic cache is served
        legacy_view = resolver.get_view_data_by_token("view_gen_both_ns")
        assert legacy_view["status"] == "success"
        assert legacy_view["transcript"] == "old generic namespace body"
        assert any(
            "legacy-generic-download-url-view-fallback" in msg for msg in info_messages
        )

        # Once download_source cache exists, it takes precedence without fallback
        info_messages.clear()
        cm.save_cache(
            platform="generic",
            url=page_url,
            media_id=old_hex16,
            use_speaker_recognition=False,
            transcript_data="new download_source namespace body",
            transcript_type="capswriter",
            title="New Download Source",
            download_url=dl_url,
        )

        view_data = resolver.get_view_data_by_token("view_gen_both_ns")
        cache_data = resolver.get_cache_by_view_token("view_gen_both_ns")

        assert view_data["status"] == "success"
        assert view_data["transcript"] == "new download_source namespace body"
        assert cache_data is not None
        assert cache_data["platform"] == "download_source"
        assert cache_data["transcript_data"] == "new download_source namespace body"
        assert not any(
            "legacy-generic-download-url-view-fallback" in msg for msg in info_messages
        )


@pytest.mark.parametrize("platform,first,second,public", [
    ("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=SECRET#private", "https://youtu.be/dQw4w9WgXcQ?si=OTHER", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
    ("bilibili", "https://www.bilibili.com/video/BV1xx411c7mD?p=2&vd_source=SECRET", "https://www.bilibili.com/video/BV1xx411c7mD?p=2&share_source=OTHER", "https://www.bilibili.com/video/BV1xx411c7mD?p=2"),
    ("xiaohongshu", "https://www.xiaohongshu.com/explore/abc?xsec_token=SECRET", "https://www.xiaohongshu.com/explore/abc?xsec_token=OTHER", "https://www.xiaohongshu.com/explore/abc"),
])
def test_cross_account_issued_source_is_public_on_write_and_legacy_read(cm, resolver, platform, first, second, public):
    a = cm.create_task(url=first, platform=platform, media_id="same", submitted_by="user-a")
    b = cm.create_task(url=second, platform=platform, media_id="same", submitted_by="user-b")
    assert a["view_token"] == b["view_token"]
    with cm._get_cursor() as cursor:
        cursor.execute("SELECT issued_url FROM view_token_issued_source WHERE view_token=?", (a["view_token"],))
        assert cursor.fetchone()[0] == public
        cursor.execute("UPDATE view_token_issued_source SET issued_url=? WHERE view_token=?", (first, a["view_token"]))
    assert resolver.get_view_data_by_token(b["view_token"])["url"] == public


def test_orphan_cleanup_and_backfill_marker(cm, resolver):
    task = cm.create_task(url="https://example.com/a?private=1", platform="generic", media_id="g")
    token = task["view_token"]
    assert resolver.get_view_data_by_token(token)["url"] == "https://example.com/a?private=1"
    with cm._get_cursor() as cursor:
        cursor.execute("DELETE FROM task_status WHERE view_token=?", (token,))
    cm.cleanup_task_status(30)
    with cm._get_cursor() as cursor:
        assert cursor.execute("SELECT 1 FROM view_token_issued_source WHERE view_token=?", (token,)).fetchone() is None
        cursor.execute("INSERT INTO task_status (task_id, view_token, url, status) VALUES (?, ?, ?, ?)", ("later", token, "https://example.com/new", "queued"))
    cm._migrate_database()
    assert resolver._issued_request_url(token) == ""


def test_generic_and_download_source_redact_share_credentials(cm, resolver):
    generic_url = "https://alice:password@page.example/item?identity=keep#fragment"
    generic = cm.create_task(url=generic_url, platform="generic", media_id="generic-private")
    assert resolver.get_view_data_by_token(generic["view_token"])["url"] == "https://page.example/item?identity=keep"
    download_url = "https://cdn.example/media.mp4"
    source = cm.create_task(url=generic_url, platform="generic", media_id="generic-dl", download_url=download_url)
    assert resolver.get_view_data_by_token(source["view_token"])["url"] == "https://page.example/item"
    with cm._get_cursor() as cursor:
        cursor.execute("SELECT issued_url FROM view_token_issued_source WHERE view_token=?", (source["view_token"],))
        assert cursor.fetchone()[0] == "https://page.example/item"
        cursor.execute("UPDATE view_token_issued_source SET issued_url=? WHERE view_token=?", (generic_url, source["view_token"]))
    assert resolver.get_view_data_by_token(source["view_token"])["url"] == "https://page.example/item"
