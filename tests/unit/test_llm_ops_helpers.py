"""
llm_ops helper function unit tests.

Covers:
- _generate_title_if_needed
- _prepare_llm_content
- _build_result_dict
- _build_calibration_warning

All console output must be in English only (no emoji, no Chinese).
"""

import copy
import queue
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

from video_transcript_api.api.services import llm_ops, transcription
from video_transcript_api.api.services.llm_handoff import _handoff_to_llm_stage
from video_transcript_api.api.services.llm_ops import (
    _handle_llm_task,
    _prepare_llm_content,
    _build_result_dict,
    _build_calibration_warning,
    _save_llm_results,
    _restore_cached_summary_for_notification,
    _replace_speaker_labels_in_text,
)
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.llm_status import (
    CalibrationStatus,
    LayerValidity,
    SummaryStatus,
    artifact_layer_validity,
)
from video_transcript_api.utils.perf_tracker import PerfTracker
from video_transcript_api.utils.task_status import TaskStatus


@pytest.mark.parametrize("payload", [{}, {"task_id": None}, {"task_id": "  "}, {"task_id": 123}])
def test_llm_job_and_worker_reject_missing_or_invalid_task_id(payload):
    from video_transcript_api.api.services.llm_handoff import LLMJob

    with pytest.raises(ValueError, match="^llm-job-missing-task-id$"):
        LLMJob.from_mapping(payload)
    with pytest.raises(ValueError, match="^llm-job-missing-task-id$"):
        _handle_llm_task(payload)


def test_llm_job_mapping_round_trip_preserves_presence_and_extensions():
    from video_transcript_api.api.services.llm_handoff import LLMJob

    tracker = PerfTracker(task_id="typed-job")
    payload = {
        "task_id": "typed-job",
        "transcript": "Sample transcript",
        "display_url": None,
        "use_speaker_recognition": False,
        "cached_speaker_count": 2,
        "processing_options": {"chapters": True},
        "perf_tracker": tracker,
        "timeline_segments": [{"start": 0.0, "end": 1.0, "text": "Sample transcript"}],
        "timeline_segments_kind": "segments",
        "provider_extension": {"version": 2},
    }
    job = LLMJob.from_mapping(payload)

    assert job.task_id == job["task_id"] == "typed-job"
    assert job.use_speaker_recognition is job.get("use_speaker_recognition") is False
    assert type(job.cached_speaker_count) is int and job.cached_speaker_count == 2
    assert job.perf_tracker is job["perf_tracker"] is tracker
    assert job.timeline_segments is job["timeline_segments"] is payload["timeline_segments"]
    assert job.extra == {"provider_extension": payload["provider_extension"]}
    assert "display_url" in job and job.get("display_url", "default") is None
    assert "author" not in job and job.get("author", "default") == "default"
    assert job.keys() == payload.keys()
    assert tuple(job) == tuple(payload)
    assert dict(job.items()) == job.to_dict() == payload
    assert LLMJob.from_mapping(job) is job

    with pytest.raises(FrozenInstanceError):
        job.task_id = "other-job"
    with pytest.raises(TypeError):
        job["task_id"] = "other-job"
    with pytest.raises(TypeError):
        job.extra["provider_extension"] = None
    copy_of_payload = job.to_dict()
    copy_of_payload["task_id"] = "other-job"
    assert job.task_id == "typed-job"


def test_llm_job_direct_construction_omits_default_fields():
    from video_transcript_api.api.services.llm_handoff import LLMJob

    direct = LLMJob(task_id="t1")
    assert dict(direct) == {"task_id": "t1"}
    assert direct.to_dict() == {"task_id": "t1"}
    assert "calibrate_only" not in direct
    assert "url" not in direct

    explicit_defaults = LLMJob(task_id="t1", calibrate_only=False, display_url=None)
    assert "calibrate_only" in explicit_defaults
    assert explicit_defaults.get("calibrate_only", True) is False
    assert "display_url" in explicit_defaults
    assert explicit_defaults.get("display_url", "fallback") is None
    assert explicit_defaults == {"task_id": "t1", "calibrate_only": False, "display_url": None}

    explicit = LLMJob.from_mapping({"task_id": "t1", "calibrate_only": False})
    assert dict(explicit) == {"task_id": "t1", "calibrate_only": False}
    assert "calibrate_only" in explicit and explicit["calibrate_only"] is False

    with_non_default = LLMJob(task_id="t1", transcript="hi", extra={"ext": 1})
    assert dict(with_non_default) == {"task_id": "t1", "transcript": "hi", "ext": 1}

    explicit_empty = LLMJob(task_id="t1", _payload_keys=())
    assert dict(explicit_empty) == {}
    assert explicit_empty.task_id == "t1"

    with pytest.raises(ValueError, match="^llm-job-extra-overlaps-field$"):
        LLMJob(task_id="t1", extra={"url": "https://example.com"})


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"task_id": "handoff", "transcript": "Text", "provider_extension": True}, None),
        ({"transcript": "Text"}, "llm-job-missing-task-id"),
        ({"task_id": "other"}, "llm-job-task-id-mismatch"),
    ],
)
def test_transcription_handoff_publishes_llm_job_only_for_valid_task_id(monkeypatch, payload, error):
    from video_transcript_api.i18n import t

    output = queue.Queue()
    cache_manager = MagicMock()
    register = MagicMock()
    finalize = MagicMock()
    monkeypatch.setattr(transcription, "llm_task_queue", output)
    monkeypatch.setattr(transcription, "cache_manager", cache_manager)
    monkeypatch.setattr(transcription, "_register_llm_handoff", register)
    monkeypatch.setattr(transcription, "finalize_terminal_status_and_notify", finalize)
    kwargs = {
        "calibrating_status_kwargs": {}, "task_notifier": None,
        "log_context": "test", "observability": {},
    }

    if error:
        with pytest.raises(ValueError, match=f"^{error}$"):
            _handoff_to_llm_stage("handoff", payload, _facade=transcription, **kwargs)
        finalize.assert_called_once_with(
            "handoff",
            TaskStatus.FAILED,
            error_message=t("error.task_failure.calibrating_status_write_failed", error=error),
            terminal_snapshot={"observability": {}},
            cache_manager=cache_manager,
            notify_via=None,
        )
        cache_manager.update_task_status.assert_not_called()
        register.assert_not_called()
        assert output.empty()
    else:
        assert _handoff_to_llm_stage("handoff", payload, _facade=transcription, **kwargs) is None
        finalize.assert_not_called()
        cache_manager.update_task_status.assert_called_once_with("handoff", TaskStatus.CALIBRATING)
        register.assert_called_once_with("handoff")
        job = output.get_nowait()
        from video_transcript_api.api.services.llm_handoff import LLMJob

        assert isinstance(job, LLMJob)
        assert job.to_dict() == payload
        assert output.empty()


class PublicationCase:
    """Seed exact inputs, then inspect the real staged writes and committed bytes."""

    def __init__(self, cache, monkeypatch, existing=None):
        self.cache = cache
        self.existing = existing or {}
        self.artifact_write = Mock(wraps=cache.write_llm_artifact)
        self.status_write = Mock(wraps=cache.write_llm_status)
        self.read = Mock(wraps=cache.get_cache_strict)
        monkeypatch.setattr(llm_ops, "cache_manager", cache)
        monkeypatch.setattr(cache, "write_llm_artifact", self.artifact_write)
        monkeypatch.setattr(cache, "write_llm_status", self.status_write)
        monkeypatch.setattr(cache, "get_cache_strict", self.read)

    def publish(self, *, platform, media_id, use_speaker_recognition, result_dict, **kwargs):
        self.variant = dict(platform=platform, media_id=media_id, use_speaker_recognition=use_speaker_recognition)
        original = self.existing.get("transcript_data", "raw source")
        self.lineage = self.cache.save_cache(
            **self.variant, url="https://example.com/publication", transcript_data=original,
            transcript_type="funasr" if isinstance(original, dict) else "capswriter",
        )["files_loc"]
        seed = {name: self.existing[name] for name in ("llm_calibrated", "llm_summary", "llm_processed", "llm_status")
                if name in self.existing}
        if seed:
            with self.cache.stage_llm_publication(**self.variant, expected_files_loc=self.lineage) as staged:
                for key, layer in {"llm_calibrated": "calibrated", "llm_summary": "summary", "llm_processed": "structured"}.items():
                    if key in seed:
                        self.cache.write_llm_artifact(staged, layer, seed[key])
                if "llm_status" in seed:
                    self.cache.write_llm_status(staged, seed["llm_status"])
        self.artifact_write.reset_mock()
        self.status_write.reset_mock()
        result = _save_llm_results(
            **self.variant, result_dict={**result_dict, "expected_files_loc": self.lineage}, **kwargs,
        )
        self.publication = Path(self.status_write.call_args.args[0])
        return result

    def writes(self, layer):
        return [args[2] for args, _ in self.artifact_write.call_args_list if args[1] == layer]

    def status(self):
        return self.status_write.call_args.args[1]


@pytest.fixture
def publication_cache(tmp_path):
    with_cache = CacheManager(str(tmp_path / "cache"))
    try:
        yield with_cache
    finally:
        with_cache.close()


class TestPrepareLLMContent:
    """Test _prepare_llm_content."""

    def test_plain_text_without_speaker(self):
        """No speaker recognition should return transcript as-is."""
        result = _prepare_llm_content(
            llm_task={"transcription_data": None},
            transcript="hello world",
            use_speaker_recognition=False,
        )
        assert result == "hello world"

    def test_speaker_with_dict_segments(self):
        """Dict transcription_data should extract segments."""
        result = _prepare_llm_content(
            llm_task={"transcription_data": {"segments": [{"text": "hi"}]}},
            transcript="fallback",
            use_speaker_recognition=True,
        )
        assert result == [{"text": "hi"}]

    def test_speaker_with_list_data(self):
        """List transcription_data should be used directly."""
        data = [{"text": "a"}, {"text": "b"}]
        result = _prepare_llm_content(
            llm_task={"transcription_data": data},
            transcript="fallback",
            use_speaker_recognition=True,
        )
        assert result == data

    def test_speaker_with_unexpected_type_falls_back(self):
        """Unexpected type should fall back to transcript text."""
        result = _prepare_llm_content(
            llm_task={"transcription_data": "unexpected string"},
            transcript="fallback text",
            use_speaker_recognition=True,
        )
        assert result == "fallback text"

    def test_speaker_without_data(self):
        """No transcription_data should return transcript."""
        result = _prepare_llm_content(
            llm_task={},
            transcript="text only",
            use_speaker_recognition=True,
        )
        assert result == "text only"


class TestBuildResultDict:
    """Test _build_result_dict."""

    def test_basic_result(self):
        """Should build result dict from coordinator result."""
        coordinator_result = {
            "calibrated_text": "calibrated",
            "summary_text": "summary",
            "stats": {"original_length": 100},
            "models_used": {"calibrate_model": "test"},
        }
        result = _build_result_dict(coordinator_result)
        assert result["calibrate_success"] is True
        assert result["summary_success"] is True
        assert result["skip_summary"] is False

    def test_no_summary(self):
        """None summary should set skip_summary=True."""
        coordinator_result = {
            "calibrated_text": "cal",
            "summary_text": None,
            "stats": {},
            "models_used": {},
        }
        result = _build_result_dict(coordinator_result)
        assert result["skip_summary"] is True
        assert result["summary_success"] is False

    def test_structured_data_included(self):
        """structured_data should be passed through."""
        coordinator_result = {
            "calibrated_text": "cal",
            "summary_text": "sum",
            "stats": {},
            "models_used": {},
            "structured_data": {"key": "value"},
        }
        result = _build_result_dict(coordinator_result)
        assert result["structured_data"] == {"key": "value"}

    def test_calibration_status_none_marks_calibrate_failure(self):
        """calibrate_success is now derived from calibration_status: when the
        whole calibration degraded to raw fallback (NONE), it must be False
        instead of the old hardcoded True."""
        coordinator_result = {
            "calibrated_text": "raw fallback text",
            "summary_text": "summary",
            "stats": {"calibration_status": CalibrationStatus.NONE},
            "models_used": {},
        }
        result = _build_result_dict(coordinator_result)
        assert result["calibrate_success"] is False

    def test_calibration_status_partial_still_counts_as_success(self):
        """PARTIAL still means some real calibration happened -> calibrate_success stays True."""
        coordinator_result = {
            "calibrated_text": "partially calibrated text",
            "summary_text": "summary",
            "stats": {"calibration_status": CalibrationStatus.PARTIAL},
            "models_used": {},
        }
        result = _build_result_dict(coordinator_result)
        assert result["calibrate_success"] is True

    def test_summary_status_passed_through(self):
        """summary_status from coordinator stats must be surfaced on the result dict."""
        coordinator_result = {
            "calibrated_text": "cal",
            "summary_text": None,
            "stats": {"summary_status": SummaryStatus.FAILED},
            "models_used": {},
        }
        result = _build_result_dict(coordinator_result)
        assert result["summary_status"] == SummaryStatus.FAILED


class TestBuildCalibrationWarning:
    """Test _build_calibration_warning."""

    def test_no_stats(self):
        """No calibration_stats should return empty string."""
        assert _build_calibration_warning({}) == ""

    def test_all_success(self):
        """All success should return empty string."""
        stats = {
            "calibration_stats": {
                "total_chunks": 5,
                "success_count": 5,
                "failed_count": 0,
                "fallback_count": 0,
            }
        }
        assert _build_calibration_warning(stats) == ""

    def test_total_failure(self):
        """All chunks failed should return total failure warning."""
        stats = {
            "calibration_stats": {
                "total_chunks": 3,
                "success_count": 0,
                "failed_count": 3,
                "fallback_count": 0,
            }
        }
        warning = _build_calibration_warning(stats)
        assert "completely failed" in warning.lower() or "完全失败" in warning

    def test_partial_failure(self):
        """Some failures should return partial warning."""
        stats = {
            "calibration_stats": {
                "total_chunks": 5,
                "success_count": 3,
                "failed_count": 1,
                "fallback_count": 1,
            }
        }
        warning = _build_calibration_warning(stats)
        assert "3/5" in warning
        assert "1" in warning  # fallback count

    def test_plain_text_shape_all_success(self):
        """Plain-text (segment-shaped) stats: all calibrated -> no warning."""
        stats = {
            "calibration_stats": {
                "total_segments": 4,
                "calibrated_segments": 4,
                "fallback_segments": 0,
                "low_quality_segments": 0,
            }
        }
        assert _build_calibration_warning(stats) == ""

    def test_plain_text_shape_total_failure(self):
        """Plain-text shape: every segment fell back to raw original -> total failure warning."""
        stats = {
            "calibration_stats": {
                "total_segments": 3,
                "calibrated_segments": 0,
                "fallback_segments": 3,
                "low_quality_segments": 0,
            }
        }
        warning = _build_calibration_warning(stats)
        assert "完全失败" in warning

    def test_plain_text_shape_partial_with_low_quality(self):
        """Plain-text shape: a low_quality segment must still surface a warning
        (this is exactly the visibility gap the honest status model fixes --
        the plain-text path used to have NO calibration_stats at all)."""
        stats = {
            "calibration_stats": {
                "total_segments": 4,
                "calibrated_segments": 4,
                "fallback_segments": 0,
                "low_quality_segments": 1,
            }
        }
        warning = _build_calibration_warning(stats)
        assert warning != ""
        assert "4/4" in warning

    def test_calibration_disabled_by_processing_options_surfaces_notice(self):
        """calibrate=False (processing_options) leaves no chunk/segment stats
        at all -- but the notification must still say so, otherwise a
        calibrate:false, summarize:true task silently ships a summary built
        from unedited ASR text with zero indication to the user (ci-gate
        review: this case was invisible because the function only inspected
        calibration_stats, never calibration_status)."""
        stats = {
            "calibration_status": CalibrationStatus.DISABLED,
            "calibration_stats": None,
        }
        warning = _build_calibration_warning(stats)
        assert "未启用" in warning

    def test_calibration_disabled_takes_priority_over_absent_stats_shortcut(self):
        """Sanity check: DISABLED must be detected even when calibration_stats
        key is entirely missing (not just None), matching how it's actually
        populated by the disabled code path."""
        stats = {"calibration_status": CalibrationStatus.DISABLED}
        warning = _build_calibration_warning(stats)
        assert warning != ""

    def test_calibration_full_status_does_not_trigger_disabled_notice(self):
        """Regression guard: a normal, successful calibration (status=full)
        must not accidentally show the 'disabled' notice."""
        stats = {
            "calibration_status": CalibrationStatus.FULL,
            "calibration_stats": {
                "total_chunks": 5,
                "success_count": 5,
                "failed_count": 0,
                "fallback_count": 0,
            },
        }
        warning = _build_calibration_warning(stats)
        assert "未启用" not in warning
        assert warning == ""


class TestRecalibrateSummaryValidity:
    """Recalibrate's summary backfill decision uses the single judge
    ``artifact_layer_validity`` instead of file-presence checks (#442)."""

    def test_generated_summary_is_satisfied(self):
        assert (
            artifact_layer_validity(
                {
                    "llm_summary": "real summary",
                    "llm_status": {"summary_status": SummaryStatus.GENERATED},
                },
                layer="summary",
            )
            is LayerValidity.SATISFIED
        )

    def test_failed_summary_is_redo(self):
        assert (
            artifact_layer_validity(
                {
                    "llm_summary": "",
                    "llm_status": {"summary_status": SummaryStatus.FAILED},
                },
                layer="summary",
            )
            is LayerValidity.REDO
        )

    def test_missing_status_is_redo_even_when_file_present(self):
        assert (
            artifact_layer_validity(
                {"llm_summary": "legacy summary without status"},
                layer="summary",
            )
            is LayerValidity.REDO
        )
        assert (
            artifact_layer_validity({}, layer="summary")
            is LayerValidity.REDO
        )

    def test_disabled_summary_stays_disabled(self):
        assert (
            artifact_layer_validity(
                {"llm_status": {"summary_status": SummaryStatus.DISABLED}},
                layer="summary",
            )
            is LayerValidity.DISABLED
        )


class _PublicationTests:
    @pytest.fixture(autouse=True)
    def _bind_publication_cache(self, publication_cache):
        self.cache = publication_cache

    def _patch_cache_manager(self, monkeypatch, existing=None):
        return PublicationCase(self.cache, monkeypatch, existing)


class TestSaveLLMResultsSummaryStatus(_PublicationTests):
    """Test _save_llm_results branching on the new summary_status three-state model.

    Regression coverage for the root-cause bug: the old code derived
    skip_summary and summary_success as exact complements of each other
    (both from `summary_text is None`), so the "text too short -> save
    calibrated text as a stand-in summary" branch was dead code in every real
    coordinator-driven call (skip_summary=True always implied
    summary_success=False, so the `elif summary_success:` gate never let
    execution reach it). That's the actual mechanism behind the permanent
    "总结处理中..." placeholder: llm_summary.txt was simply never written for
    short texts.
    """

    def test_legacy_skip_summary_flag_saves_calibrated_text_as_summary(self, monkeypatch):
        """Regression test for the dead-code bug: a legacy caller (no
        summary_status key) with skip_summary=True/summary_success=False must
        still write the calibrated text as a stand-in summary."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="legacy1",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "calibrated body",
                "内容总结": None,
                "skip_summary": True,
                "stats": {},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": False,
            },
            calibrate_only=False,
            summary_backfill=False,
        )

        assert mock_cm.writes("summary") == ["calibrated body"]

    def test_summary_status_failed_does_not_copy_calibrated_text(self, monkeypatch):
        """status=failed must NOT fabricate a summary file from the calibrated
        text -- that's exactly the honesty violation being fixed."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="fail1",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "calibrated body",
                "内容总结": None,
                "skip_summary": True,
                "summary_status": SummaryStatus.FAILED,
                "stats": {},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": False,
            },
            calibrate_only=False,
            summary_backfill=False,
        )

        assert mock_cm.writes("summary") == []

    def test_summary_status_skipped_short_saves_calibrated_text(self, monkeypatch):
        """status=skipped_short keeps the existing behavior: calibrated text
        stands in for the summary."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="skip1",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "calibrated body",
                "内容总结": None,
                "skip_summary": True,
                "summary_status": SummaryStatus.SKIPPED_SHORT,
                "stats": {},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": False,
            },
            calibrate_only=False,
            summary_backfill=False,
        )

        assert mock_cm.writes("summary") == ["calibrated body"]

    def test_summary_status_generated_saves_real_summary(self, monkeypatch):
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="gen1",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "calibrated body",
                "内容总结": "a real summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": True,
            },
            calibrate_only=False,
            summary_backfill=False,
        )

        assert mock_cm.writes("summary") == ["a real summary"]

    def test_publishes_calibration_and_summary_status(self, monkeypatch):
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="status1",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "calibrated body",
                "内容总结": "a real summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {
                    "calibration_status": CalibrationStatus.FULL,
                    "calibration_stats": {"total_segments": 2},
                },
                "models_used": {},
                "calibrate_success": True,
                "summary_success": True,
            },
            calibrate_only=False,
            summary_backfill=False,
        )

        mock_cm.status_write.assert_called_once()
        call_kwargs = mock_cm.status()
        assert call_kwargs["calibration_status"] == CalibrationStatus.FULL
        assert call_kwargs["calibration_stats"] == {"total_segments": 2}
        assert call_kwargs["summary_status"] == SummaryStatus.GENERATED

    def test_calibrate_only_no_backfill_passes_none_summary_status_to_preserve(self, monkeypatch):
        """When calibrate_only=True and no backfill, the coordinator's
        summary_status is None ("not attempted this round"). That None must
        reach save_llm_status unchanged so its merge semantics preserve the
        prior summary_status instead of erasing it."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="preserve1",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "recalibrated body",
                "内容总结": None,
                "skip_summary": True,
                "summary_status": None,  # explicit: coordinator did not attempt summary
                "stats": {"calibration_status": CalibrationStatus.FULL},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": False,
            },
            calibrate_only=True,
            summary_backfill=False,
        )

        assert mock_cm.writes("summary") == []
        mock_cm.status_write.assert_called_once()
        assert mock_cm.status()["summary_status"] is None


class TestSaveLLMResultsLayeredCacheSuppression(_PublicationTests):
    """Test the "don't overwrite an already-satisfied layer" protection added
    for per-task processing depth (processing_options.calibrate/summarize).

    The guard only activates when processing_options explicitly requests
    calibrate=False or summarize=False AND the corresponding cache file
    already existed before this round started.
    """

    def test_default_processing_options_validate_and_publish(self, monkeypatch):
        """Omitting processing_options runs the unconditional pre-write strict
        validation and still writes both calibrated and summary layers."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="t1",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "calibrated body",
                "内容总结": "a summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {"calibration_status": CalibrationStatus.FULL},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": True,
            },
            calibrate_only=False,
            summary_backfill=False,
        )

        mock_cm.read.assert_called_once_with(
            "youtube", "abc", use_speaker_recognition=False,
            exact_variant=True, include_optional_card=False,
        )
        assert mock_cm.writes("calibrated") == ["calibrated body"]
        assert mock_cm.writes("summary") == ["a summary"]

    def test_calibrate_false_with_existing_calibrated_file_suppresses_write(
        self, monkeypatch
    ):
        """calibrate=False this round + calibrated layer already exists ->
        must NOT overwrite llm_calibrated.txt, and must pass
        calibration_status=None to save_llm_status (preserve the real status,
        not the disabled placeholder this round's skip_calibration produced)."""
        mock_cm = self._patch_cache_manager(monkeypatch, {
            "llm_calibrated": "existing REAL calibrated text",
            "llm_summary": "existing summary",
        })

        result = mock_cm.publish(
            task_id="t2",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "disabled placeholder text",
                "内容总结": "fresh summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {"calibration_status": CalibrationStatus.DISABLED},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": True,
            },
            calibrate_only=False,
            summary_backfill=False,
            processing_options={"calibrate": False, "summarize": True},
        )

        assert mock_cm.writes("calibrated") == []
        assert (mock_cm.publication / "llm_calibrated.txt").read_bytes() == b"existing REAL calibrated text"
        assert mock_cm.writes("summary") == ["fresh summary"]
        mock_cm.status_write.assert_called_once()
        assert mock_cm.status()["calibration_status"] is None
        assert mock_cm.status()["calibration_stats"] is None
        assert result["calibration_status"] is None

    def test_calibrate_false_no_existing_file_writes_disabled_placeholder(
        self, monkeypatch
    ):
        """calibrate=False this round but NO prior calibrated layer -> this is
        a genuine first-time disable; the disabled/formatted text must still
        be written (it's the only "calibrated" artifact this task will ever
        produce) and calibration_status=DISABLED must be persisted."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        result = mock_cm.publish(
            task_id="t3",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "formatted passthrough text",
                "内容总结": None,
                "skip_summary": True,
                "summary_status": None,
                "stats": {"calibration_status": CalibrationStatus.DISABLED},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": False,
            },
            calibrate_only=False,
            summary_backfill=False,
            processing_options={"calibrate": False, "summarize": False},
        )

        assert mock_cm.writes("calibrated") == ["formatted passthrough text"]
        assert result["calibration_status"] == CalibrationStatus.DISABLED

    def test_summarize_false_no_existing_summary_marks_disabled_no_write(
        self, monkeypatch
    ):
        """summarize=False + no prior summary file -> DISABLED status, and
        (unlike skipped_short) the calibrated text must NOT be copied in as a
        stand-in summary file."""
        mock_cm = self._patch_cache_manager(monkeypatch, {"llm_calibrated": "some calibrated text"})

        result = mock_cm.publish(
            task_id="t4",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "calibrated body",
                "内容总结": None,
                "skip_summary": True,
                "summary_status": None,  # coordinator's raw skip_summary output
                "stats": {"calibration_status": CalibrationStatus.FULL},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": False,
            },
            calibrate_only=False,
            summary_backfill=False,
            processing_options={"calibrate": True, "summarize": False},
        )

        assert mock_cm.writes("summary") == []
        assert result["summary_status"] == SummaryStatus.DISABLED
        mock_cm.status_write.assert_called_once()
        assert mock_cm.status()["summary_status"] == SummaryStatus.DISABLED

    def test_summarize_false_with_existing_summary_preserves_old_value(
        self, monkeypatch
    ):
        """summarize=False this round but a real summary already exists (from
        an earlier full run) -> must NOT overwrite, and must pass
        summary_status=None to preserve the existing GENERATED value rather
        than stamping DISABLED over it."""
        mock_cm = self._patch_cache_manager(monkeypatch, {
            "llm_calibrated": "old calibrated text", "llm_summary": "old real summary",
            "llm_status": {"summary_status": SummaryStatus.GENERATED},
        })

        result = mock_cm.publish(
            task_id="t5",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "freshly recalibrated text",
                "内容总结": None,
                "skip_summary": True,
                "summary_status": None,
                "stats": {"calibration_status": CalibrationStatus.FULL},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": False,
            },
            calibrate_only=False,
            summary_backfill=False,
            processing_options={"calibrate": True, "summarize": False},
        )

        assert mock_cm.writes("summary") == []
        assert (mock_cm.publication / "llm_summary.txt").read_bytes() == b"old real summary"
        assert result["summary_status"] is None
        mock_cm.status_write.assert_called_once()
        assert mock_cm.status()["summary_status"] is None

    def test_recalibrate_bypasses_suppression_even_if_layer_exists(self, monkeypatch):
        """calibrate_only=True (the /api/recalibrate endpoint) never sets
        processing_options, so it defaults to calibrate=True -- the
        suppression guard must never engage for it, preserving the existing
        "recalibrate always overwrites" contract."""
        mock_cm = self._patch_cache_manager(monkeypatch, {"llm_calibrated": "old calibrated text"})

        mock_cm.publish(
            task_id="t6",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "recalibrated body",
                "内容总结": "fresh summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {"calibration_status": CalibrationStatus.FULL},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": True,
            },
            calibrate_only=True,
            summary_backfill=True,
            # processing_options intentionally omitted, matching the real
            # recalibrate call site in tasks.py.
        )

        mock_cm.read.assert_called_once_with(
            "youtube", "abc", use_speaker_recognition=False,
            exact_variant=True, include_optional_card=False,
        )
        assert mock_cm.writes("calibrated") == ["recalibrated body"]

    def test_structured_data_none_does_not_crash_when_not_suppressed(self, monkeypatch):
        """codex-review R4 #1: structured_data can legitimately be None when
        this round routes through the plain-text path (_prepare_llm_content
        falls back to str whenever transcription_data is missing/malformed,
        e.g. calibrate_only=True recalibrate on a funasr task whose cached
        transcript_data isn't the expected dict/list shape) while
        use_speaker_recognition stays True and suppress_calibration is False
        (calibrate_only always defaults processing_options to calibrate=True,
        which unconditionally bypasses suppression -- see
        test_recalibrate_bypasses_suppression_even_if_layer_exists above).
        The old code did `structured_data["calibration_stats"] = ...`
        unconditionally whenever the "structured_data" key was present,
        crashing with TypeError on None and marking an otherwise-successful
        task as failed. Must instead skip the structured-data save (leaving
        whatever already exists in the cache untouched) without raising."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        result = mock_cm.publish(
            task_id="t7",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=True,
            result_dict={
                "校对文本": "calibrated body from the plain-text fallback route",
                "内容总结": "fresh summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {
                    "calibration_status": CalibrationStatus.DISABLED,
                    "calibration_stats": {"total_segments": 0},
                },
                "models_used": {},
                "calibrate_success": True,
                "summary_success": True,
                "structured_data": None,
            },
            calibrate_only=True,
            summary_backfill=True,
            # processing_options omitted -> defaults to calibrate=True,
            # matching the real recalibrate call site (suppression bypassed).
        )

        assert mock_cm.writes("structured") == []
        assert result["calibration_status"] == CalibrationStatus.DISABLED


class TestSaveLLMResultsCalibrationNoneStillPersists(_PublicationTests):
    """codex-review R4 #2: total calibration failure (calibration_status=NONE)
    must still persist the fallback formatted-original text the processor
    returns -- skipping the save entirely (the old behavior) means the view
    page can only str() the raw dict, and the same request keeps re-running
    the LLM forever because the cache never has llm_calibrated.txt. The
    honest-status invariant is preserved: calibration_status is still
    recorded as NONE -- "an artifact exists" and "calibration succeeded" are
    two different facts."""

    def test_calibration_none_still_saves_fallback_calibrated_text(self, monkeypatch):
        mock_cm = self._patch_cache_manager(monkeypatch)

        result = mock_cm.publish(
            task_id="none1",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "fallback formatted original text",
                "内容总结": "a real summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {"calibration_status": CalibrationStatus.NONE},
                "models_used": {},
                "calibrate_success": False,
                "summary_success": True,
            },
            calibrate_only=False,
            summary_backfill=False,
        )

        assert mock_cm.writes("calibrated") == ["fallback formatted original text"]
        assert result["calibration_status"] == CalibrationStatus.NONE
        mock_cm.status_write.assert_called_once()
        assert mock_cm.status()["calibration_status"] == CalibrationStatus.NONE

    def test_calibration_none_skipped_short_still_saves_summary_standin(
        self, monkeypatch
    ):
        """NONE + SKIPPED_SHORT combo: the calibrated (fallback) text must
        still stand in as the summary file, otherwise llm_summary.txt is
        permanently missing and recalibrate's backfill mechanism would try
        to regenerate it forever."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="none2",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "fallback formatted original text",
                "内容总结": None,
                "skip_summary": True,
                "summary_status": SummaryStatus.SKIPPED_SHORT,
                "stats": {"calibration_status": CalibrationStatus.NONE},
                "models_used": {},
                "calibrate_success": False,
                "summary_success": False,
            },
            calibrate_only=False,
            summary_backfill=False,
        )

        assert mock_cm.writes("summary") == ["fallback formatted original text"]

    def test_calibration_none_with_speaker_recognition_still_saves_structured_data(
        self, monkeypatch
    ):
        """NONE + speaker recognition: structured_data (chunk-level fallback
        dialogs) must still be persisted, matching calibrated_text."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        structured = {"dialogs": [{"speaker": "S0", "text": "raw fallback"}]}
        mock_cm.publish(
            task_id="none3",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=True,
            result_dict={
                "校对文本": "fallback formatted original text",
                "内容总结": "a real summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {"calibration_status": CalibrationStatus.NONE},
                "models_used": {},
                "calibrate_success": False,
                "summary_success": True,
                "structured_data": structured,
            },
            calibrate_only=False,
            summary_backfill=False,
        )

        saved, = mock_cm.writes("structured")
        assert saved["dialogs"] == structured["dialogs"]

    def test_calibration_none_suppressed_still_skips_save(self, monkeypatch):
        """NONE this round but the calibrated layer already existed and this
        round didn't request (re)calibration -> suppression still wins, the
        existing real layer must not be clobbered by this round's NONE
        fallback text."""
        mock_cm = self._patch_cache_manager(monkeypatch, {"llm_calibrated": "existing REAL calibrated text"})

        mock_cm.publish(
            task_id="none4",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict={
                "校对文本": "this round's NONE fallback text",
                "内容总结": "a real summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {"calibration_status": CalibrationStatus.NONE},
                "models_used": {},
                "calibrate_success": False,
                "summary_success": True,
            },
            calibrate_only=False,
            summary_backfill=False,
            processing_options={"calibrate": False, "summarize": True},
        )

        assert mock_cm.writes("calibrated") == []
        assert (mock_cm.publication / "llm_calibrated.txt").read_bytes() == b"existing REAL calibrated text"


class TestRestoreCachedSummaryForNotification:
    """codex-review R9 P2: _restore_cached_summary_for_notification() must
    only copy the cached llm_summary.txt content into the notification
    result_dict when the MERGED (post-write) summary_status is actually
    GENERATED. The file existing on disk is not sufficient proof -- under
    the honest-state model, SKIPPED_SHORT also writes a non-empty
    llm_summary.txt, but its content is the full calibrated text saved as a
    fallback stand-in, not a real summary (see _save_llm_results'
    SKIPPED_SHORT branch). Restoring it unconditionally would mislabel a
    "只补校对" notification as a real summary and skip the calibrated-text
    branch's 5000-char truncation.
    """

    def _result_dict(self):
        # Mirrors _build_result_dict()'s output when the coordinator skipped
        # summary this round (processing_options.summarize=False): no
        # summary text produced this round, skip_summary=True.
        return {
            "校对文本": "this round's real calibrated text",
            "内容总结": None,
            "skip_summary": True,
            "stats": {},
        }

    def test_generated_status_restores_cached_summary(self):
        """The GENERATED case (the original R8 #1 scenario) must still
        restore -- this is the regression guard for the pre-existing
        behavior the R9 fix must not break."""
        result_dict = self._result_dict()
        merged_snapshot = {
            "llm_summary": "a real cached summary",
            "llm_status": {"summary_status": SummaryStatus.GENERATED},
        }

        _restore_cached_summary_for_notification(result_dict, merged_snapshot)

        assert result_dict["内容总结"] == "a real cached summary"
        assert result_dict["skip_summary"] is False
        assert result_dict["stats"]["summary_length"] == len("a real cached summary")

    @pytest.mark.parametrize(
        "summary_status",
        [
            SummaryStatus.SKIPPED_SHORT,
            SummaryStatus.FAILED,
            SummaryStatus.DISABLED,
            SummaryStatus.PENDING,
            None,
        ],
    )
    def test_non_generated_status_does_not_restore(self, summary_status):
        """SKIPPED_SHORT (the main R9 P2 bug case) and every other
        non-GENERATED status must leave result_dict untouched -- the file
        existing on disk with non-empty content is not enough."""
        result_dict = self._result_dict()
        merged_snapshot = {
            # For SKIPPED_SHORT this is realistically the fallback text
            # (== calibrated text), not a real summary.
            "llm_summary": "cached fallback text, not a real summary",
            "llm_status": {"summary_status": summary_status},
        }

        _restore_cached_summary_for_notification(result_dict, merged_snapshot)

        assert result_dict["内容总结"] is None
        assert result_dict["skip_summary"] is True
        assert "summary_length" not in result_dict["stats"]

    def test_missing_llm_status_key_does_not_restore(self):
        """merged_snapshot without an 'llm_status' key at all (defensive:
        should not happen in practice, but must not crash or restore)."""
        result_dict = self._result_dict()
        merged_snapshot = {"llm_summary": "cached fallback text"}

        _restore_cached_summary_for_notification(result_dict, merged_snapshot)

        assert result_dict["内容总结"] is None
        assert result_dict["skip_summary"] is True

    def test_already_has_summary_this_round_is_a_noop(self):
        """If this round DID produce a real summary, the cached value must
        never overwrite it, regardless of the cached status."""
        result_dict = {
            "校对文本": "calibrated",
            "内容总结": "fresh summary from this round",
            "skip_summary": False,
            "stats": {},
        }
        merged_snapshot = {
            "llm_summary": "a different cached summary",
            "llm_status": {"summary_status": SummaryStatus.GENERATED},
        }

        _restore_cached_summary_for_notification(result_dict, merged_snapshot)

        assert result_dict["内容总结"] == "fresh summary from this round"

    def test_no_cache_hit_is_a_noop(self):
        result_dict = self._result_dict()

        _restore_cached_summary_for_notification(result_dict, None)

        assert result_dict["内容总结"] is None
        assert result_dict["skip_summary"] is True


class TestReplaceSpeakerLabelsInText:
    """Y2 (PR3 review hardening 加固轮): _replace_speaker_labels_in_text must
    do a single-pass replacement (no cascading between old_label -> new_name
    pairs) and must never interpret backslash/group-reference syntax that
    happens to appear inside a replacement name."""

    def test_no_cascading_when_a_new_name_equals_another_old_label(self):
        """Chained mapping: "S1" -> "Speaker2" and "Speaker2" -> "Alice".
        Each occurrence in the original text must land on exactly the name
        assigned to its own original label -- the freshly substituted
        "Speaker2" produced for S1's lines must NOT be re-matched and
        re-substituted into "Alice" by the Speaker2 rule in the same call.
        """
        text = "S1：你好\n\nSpeaker2：在的"
        name_replacements = {"S1": "Speaker2", "Speaker2": "Alice"}

        result = _replace_speaker_labels_in_text(text, name_replacements)

        assert result == "Speaker2：你好\n\nAlice：在的"

    def test_replacement_name_containing_backslash_is_not_interpreted(self):
        """A literal backslash (or a "\\1"-shaped group reference) inside
        new_name must appear verbatim in the output, not be interpreted by
        re.sub as an escape/backreference (which would corrupt the text or
        raise re.error for a malformed group reference)."""
        text = "Speaker1：你好"
        name_replacements = {"Speaker1": r"Zhang\1San"}

        result = _replace_speaker_labels_in_text(text, name_replacements)

        assert result == "Zhang\\1San：你好"

    def test_replacement_name_with_group_reference_syntax_does_not_raise(self):
        text = "Speaker1：你好"
        name_replacements = {"Speaker1": r"\g<name>"}

        # Must not raise re.error and must substitute the literal string.
        result = _replace_speaker_labels_in_text(text, name_replacements)

        assert result == r"\g<name>：你好"

    def test_longer_label_is_not_shadowed_by_a_shorter_prefix_label(self):
        """If both "S1" and "S10" are keys, a line starting with "S10："
        must match the "S10" rule, not be cut short by "S1" matching just
        the first two characters and leaving a stray "0：" behind."""
        text = "S10：你好\n\nS1：在的"
        name_replacements = {"S1": "Alice", "S10": "Bob"}

        result = _replace_speaker_labels_in_text(text, name_replacements)

        assert result == "Bob：你好\n\nAlice：在的"

    def test_only_line_start_labels_are_replaced_not_mid_text_mentions(self):
        text = "Speaker1：Speaker1 提到了 Speaker2"
        name_replacements = {"Speaker1": "Alice", "Speaker2": "Bob"}

        result = _replace_speaker_labels_in_text(text, name_replacements)

        assert result == "Alice：Speaker1 提到了 Speaker2"

    def test_identity_and_empty_label_entries_are_skipped(self):
        text = "Speaker1：你好"
        name_replacements = {"Speaker1": "Speaker1", "": "Ignored"}

        result = _replace_speaker_labels_in_text(text, name_replacements)

        assert result == text

    def test_empty_text_or_empty_mapping_returns_input_unchanged(self):
        assert _replace_speaker_labels_in_text("", {"A": "B"}) == ""
        assert _replace_speaker_labels_in_text("A：hi", {}) == "A：hi"
        assert _replace_speaker_labels_in_text(None, {"A": "B"}) is None


class TestPrepareLLMContentPlainStructured:
    """T8 S4: plain-source structured calibration routing in _prepare_llm_content.

    The structured route for plain (no speaker recognition) sources must be
    gated on BOTH the `llm.structured_calibration_for_plain` switch AND this
    round requesting calibration (processing_options.calibrate, which
    recalibrate/calibrate_only tasks always carry as True). calibrate=false
    backfill tasks must keep the plain-text route so this round's
    un-calibrated paragraphs never clobber chapters input or permanently
    mismatch cached calibrated-paragraph fingerprints (permanent nolink).
    """

    def _patch_config(self, monkeypatch, enabled):
        from video_transcript_api.api.services import llm_ops

        monkeypatch.setattr(
            llm_ops,
            "config",
            {"llm": {"structured_calibration_for_plain": enabled}},
        )

    def _patch_cache_snapshot(self, monkeypatch, snapshot):
        from video_transcript_api.api.services import llm_ops

        mock_cm = MagicMock()
        mock_cm.get_cache_strict.return_value = snapshot
        monkeypatch.setattr(llm_ops, "cache_manager", mock_cm)
        return mock_cm

    def test_switch_off_with_segments_returns_str(self, monkeypatch):
        """Switch off: behavior unchanged even when segments are available."""
        self._patch_config(monkeypatch, False)
        result = _prepare_llm_content(
            llm_task={
                "transcription_data": [{"text": "a", "start_time": 0.0}],
                "processing_options": {"calibrate": True},
            },
            transcript="plain transcript",
            use_speaker_recognition=False,
        )
        assert result == "plain transcript"

    def test_switch_on_calibrate_true_list_data_returns_list(self, monkeypatch):
        self._patch_config(monkeypatch, True)
        data = [{"text": "a"}, {"text": "b"}]
        result = _prepare_llm_content(
            llm_task={
                "transcription_data": data,
                "processing_options": {"calibrate": True},
            },
            transcript="plain transcript",
            use_speaker_recognition=False,
        )
        assert result == data

    def test_switch_on_calibrate_true_dict_segments_returns_list(self, monkeypatch):
        self._patch_config(monkeypatch, True)
        result = _prepare_llm_content(
            llm_task={
                "transcription_data": {"segments": [{"text": "hi"}]},
                "processing_options": {"calibrate": True},
            },
            transcript="plain transcript",
            use_speaker_recognition=False,
        )
        assert result == [{"text": "hi"}]

    def test_switch_on_calibrate_false_returns_str(self, monkeypatch):
        """calibrate=false backfill tasks must stay on the plain-text route."""
        self._patch_config(monkeypatch, True)
        result = _prepare_llm_content(
            llm_task={
                "transcription_data": [{"text": "a"}],
                "processing_options": {"calibrate": False},
            },
            transcript="plain transcript",
            use_speaker_recognition=False,
        )
        assert result == "plain transcript"

    def test_switch_on_missing_processing_options_defaults_to_calibrate(
        self, monkeypatch
    ):
        """normalize_processing_options(None) defaults calibrate=True, which is
        also what recalibrate/calibrate_only tasks effectively request."""
        self._patch_config(monkeypatch, True)
        data = [{"text": "a"}]
        result = _prepare_llm_content(
            llm_task={"transcription_data": data},
            transcript="plain transcript",
            use_speaker_recognition=False,
        )
        assert result == data

    def test_switch_on_no_transcription_data_no_ids_returns_str(self, monkeypatch):
        """No segments anywhere (old plain cache shape) -> honest plain-text
        degradation, behavior unchanged."""
        self._patch_config(monkeypatch, True)
        result = _prepare_llm_content(
            llm_task={"processing_options": {"calibrate": True}},
            transcript="plain transcript",
            use_speaker_recognition=False,
        )
        assert result == "plain transcript"

    def test_switch_on_cache_segments_returns_list(self, monkeypatch):
        """Plain tasks do not carry transcription_data on the queue payload;
        segments come from the cache timeline sidecar (get_cache['segments'])."""
        self._patch_config(monkeypatch, True)
        segments = [{"text": "a", "start_time": 0.0, "end_time": 1.0}]
        mock_cm = self._patch_cache_snapshot(
            monkeypatch, {"transcript_type": "capswriter", "segments": segments}
        )
        result = _prepare_llm_content(
            llm_task={
                "platform": "youtube",
                "media_id": "abc",
                "processing_options": {"calibrate": True},
            },
            transcript="plain transcript",
            use_speaker_recognition=False,
        )
        assert result == segments
        assert mock_cm.get_cache_strict.call_args.kwargs["use_speaker_recognition"] is False

    def test_switch_on_cache_funasr_row_returns_str(self, monkeypatch):
        """get_cache(use_speaker_recognition=False) does not filter row type and
        prefers funasr rows; those segments carry speakers and are NOT a plain
        source -> stay on the plain-text route."""
        self._patch_config(monkeypatch, True)
        self._patch_cache_snapshot(
            monkeypatch,
            {
                "transcript_type": "funasr",
                "segments": [{"text": "a", "speaker": "1"}],
            },
        )
        result = _prepare_llm_content(
            llm_task={
                "platform": "youtube",
                "media_id": "abc",
                "processing_options": {"calibrate": True},
            },
            transcript="plain transcript",
            use_speaker_recognition=False,
        )
        assert result == "plain transcript"

    def test_switch_on_cache_without_segments_returns_str(self, monkeypatch):
        self._patch_config(monkeypatch, True)
        self._patch_cache_snapshot(
            monkeypatch, {"transcript_type": "capswriter"}
        )
        result = _prepare_llm_content(
            llm_task={
                "platform": "youtube",
                "media_id": "abc",
                "processing_options": {"calibrate": True},
            },
            transcript="plain transcript",
            use_speaker_recognition=False,
        )
        assert result == "plain transcript"

    def test_switch_on_cache_lookup_failure_returns_str(self, monkeypatch):
        self._patch_config(monkeypatch, True)
        mock_cm = self._patch_cache_snapshot(monkeypatch, None)
        mock_cm.get_cache_strict.side_effect = RuntimeError("db down")
        result = _prepare_llm_content(
            llm_task={
                "platform": "youtube",
                "media_id": "abc",
                "processing_options": {"calibrate": True},
            },
            transcript="plain transcript",
            use_speaker_recognition=False,
        )
        assert result == "plain transcript"

    def test_speaker_recognition_unaffected_by_switch(self, monkeypatch):
        """use_speaker_recognition=True keeps its existing behavior with the
        switch on: dict/list data routes structured, missing data falls back
        to transcript without ever touching the plain cache lookup."""
        self._patch_config(monkeypatch, True)
        result = _prepare_llm_content(
            llm_task={
                "transcription_data": {"segments": [{"text": "hi"}]},
                "processing_options": {"calibrate": True},
            },
            transcript="fallback",
            use_speaker_recognition=True,
        )
        assert result == [{"text": "hi"}]

        result = _prepare_llm_content(
            llm_task={"processing_options": {"calibrate": True}},
            transcript="text only",
            use_speaker_recognition=True,
        )
        assert result == "text only"


class TestSaveLLMResultsPlainStructuredProvenance(_PublicationTests):
    """T8 S4: structured save gate extension + plain_structured provenance.

    Plain structured artifacts must be persisted with a top-level
    "mode": "plain_structured" marker (dialog_renderer
    ._is_plain_structured_artifact keys off it for switch-off fallback),
    while FunASR / speaker-recognition artifacts must NEVER carry that key.
    """

    def _result_dict(self):
        return {
            "校对文本": "calibrated body",
            "内容总结": "a real summary",
            "skip_summary": False,
            "summary_status": SummaryStatus.GENERATED,
            "stats": {"calibration_status": CalibrationStatus.FULL},
            "models_used": {},
            "calibrate_success": True,
            "summary_success": True,
            "structured_data": {
                "dialogs": [
                    {
                        "text": "paragraph",
                        "start_time": "00:00:00",
                        "end_time": "00:00:05",
                    }
                ]
            },
        }

    def test_plain_structured_active_saves_with_mode_provenance(self, monkeypatch):
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="plain1",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict=self._result_dict(),
            calibrate_only=False,
            summary_backfill=False,
            plain_structured_active=True,
        )

        content, = mock_cm.writes("structured")
        assert content["mode"] == "plain_structured"
        assert mock_cm.cache.get_cache(**mock_cm.variant, exact_variant=True)["use_speaker_recognition"] == 0

    def test_speaker_artifact_never_carries_mode(self, monkeypatch):
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="spk1",
            platform="bilibili",
            media_id="BV1",
            use_speaker_recognition=True,
            result_dict=self._result_dict(),
            calibrate_only=False,
            summary_backfill=False,
        )

        content, = mock_cm.writes("structured")
        assert "mode" not in content

    def test_both_flags_true_still_no_mode(self, monkeypatch):
        """Pathological combination (speaker task somehow flagged as plain
        structured): the speaker artifact must not be mislabeled."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="spk2",
            platform="bilibili",
            media_id="BV2",
            use_speaker_recognition=True,
            result_dict=self._result_dict(),
            calibrate_only=False,
            summary_backfill=False,
            plain_structured_active=True,
        )

        content, = mock_cm.writes("structured")
        assert "mode" not in content

    def test_plain_task_without_active_flag_keeps_old_gate(self, monkeypatch):
        """Plain task that did NOT route structured this round (switch off or
        calibrate=false): the structured save gate stays closed, exactly as
        before T8."""
        mock_cm = self._patch_cache_manager(monkeypatch)

        mock_cm.publish(
            task_id="plain2",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict=self._result_dict(),
            calibrate_only=False,
            summary_backfill=False,
        )

        assert mock_cm.writes("structured") == []


class TestNameRestorationNoOpOnPlainStructuredArtifact(_PublicationTests):
    """T8 review R1 F1: speaker-name restoration must be a no-op on plain
    structured artifacts.

    A T8 plain_structured artifact (top-level ``"mode": "plain_structured"``)
    has dialogs without speaker/speaker_id keys and carries no
    speaker_mapping at all. Every name-restoration helper
    (``structured_artifact_is_refreshable``,
    ``_refresh_speaker_names_in_existing_structured_artifact``,
    ``_restore_real_names_after_identity_fallback``) must leave such an
    artifact untouched -- there are no speaker labels to restore and no
    mapping to apply -- and ``_save_llm_results`` must never even invoke the
    two restoration helpers on the plain structured route (their call sites
    stay gated on ``use_speaker_recognition``).
    """

    def _plain_structured_artifact(self):
        """T8 plain structured artifact shape: no speaker keys, no mapping,
        None timestamps allowed."""
        return {
            "format_version": "v3",
            "mode": "plain_structured",
            "dialogs": [
                {"text": "First plain paragraph.", "start_time": None, "end_time": None},
                {
                    "text": "Second plain paragraph.",
                    "start_time": "00:00:05",
                    "end_time": "00:00:11",
                },
            ],
        }

    def test_plain_artifact_is_not_refreshable(self):
        from video_transcript_api.api.services.llm_ops import (
            structured_artifact_is_refreshable,
        )

        artifact = self._plain_structured_artifact()
        # Schema layer (queue-side usage): no speaker_mapping field at all.
        assert structured_artifact_is_refreshable(artifact) is False
        # Mapping layer (helper-side usage): even a real fresh mapping that
        # would resolve any speaker_id cannot make it refreshable.
        assert (
            structured_artifact_is_refreshable(artifact, {"Speaker1": "Alice"})
            is False
        )

    def test_refresh_speaker_names_noop_writes_nothing(self, monkeypatch):
        from video_transcript_api.api.services import llm_ops

        mock_cm = MagicMock()
        monkeypatch.setattr(llm_ops, "cache_manager", mock_cm)

        artifact = self._plain_structured_artifact()
        artifact_before = copy.deepcopy(artifact)

        result = llm_ops._refresh_speaker_names_in_existing_structured_artifact(
            existing_snapshot={"llm_processed": artifact},
            new_speaker_mapping={"Speaker1": "Alice"},
            # "llm" is the most permissive source (a real fresh inference);
            # the no-op must come from the refreshability gate, not from the
            # identity_fallback early return.
            speaker_inference_source="llm",
        )

        assert result is None
        assert artifact == artifact_before, (
            "the plain structured artifact must be left byte-for-byte untouched"
        )
        assert not mock_cm.mock_calls

    def test_restore_real_names_returns_original_objects(self, monkeypatch):
        from video_transcript_api.api.services import llm_ops

        mock_cm = MagicMock()
        monkeypatch.setattr(llm_ops, "cache_manager", mock_cm)

        artifact = self._plain_structured_artifact()
        structured_data = self._plain_structured_artifact()
        structured_before = copy.deepcopy(structured_data)

        restored, name_replacements = (
            llm_ops._restore_real_names_after_identity_fallback(
                platform="youtube",
                media_id="abc",
                existing_snapshot={"llm_processed": artifact},
                structured_data=structured_data,
            )
        )

        # Function contract: when nothing is restored the ORIGINAL object is
        # returned as-is, with an empty replacement map.
        assert restored is structured_data
        assert name_replacements == {}
        assert structured_data == structured_before
        # The early return must fire before the fingerprint-verification
        # machinery (SpeakerInferencer + get_speaker_mapping) is reached.
        mock_cm.get_speaker_mapping.assert_not_called()

    def test_save_llm_results_never_invokes_name_restoration(self, monkeypatch):
        """Call-site level: on the plain structured route
        (use_speaker_recognition=False, plain_structured_active=True) both
        restoration helpers must see zero calls, while the structured save
        itself still happens with the plain_structured provenance marker."""
        from video_transcript_api.api.services import llm_ops

        mock_cm = self._patch_cache_manager(monkeypatch)
        spy_restore = MagicMock(
            wraps=llm_ops._restore_real_names_after_identity_fallback
        )
        spy_refresh = MagicMock(
            wraps=llm_ops._refresh_speaker_names_in_existing_structured_artifact
        )
        monkeypatch.setattr(
            llm_ops, "_restore_real_names_after_identity_fallback", spy_restore
        )
        monkeypatch.setattr(
            llm_ops,
            "_refresh_speaker_names_in_existing_structured_artifact",
            spy_refresh,
        )

        result_dict = {
            "校对文本": "calibrated body",
            "内容总结": "a real summary",
            "skip_summary": False,
            "summary_status": SummaryStatus.GENERATED,
            "stats": {"calibration_status": CalibrationStatus.FULL},
            "models_used": {},
            "calibrate_success": True,
            "summary_success": True,
            "structured_data": {
                "dialogs": [
                    {"text": "paragraph", "start_time": None, "end_time": None}
                ]
            },
        }

        mock_cm.publish(
            task_id="plain-nocall",
            platform="youtube",
            media_id="abc",
            use_speaker_recognition=False,
            result_dict=result_dict,
            calibrate_only=False,
            summary_backfill=False,
            plain_structured_active=True,
        )

        assert spy_restore.call_count == 0
        assert spy_refresh.call_count == 0
        content, = mock_cm.writes("structured")
        assert content["mode"] == "plain_structured"
