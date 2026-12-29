"""Unit tests for T6 chapters pipeline wiring.

Covers:
- chapters normalize / title gate (R7)
- need_chapters layer satisfaction matrix (R3)
- _save_llm_results chapters merge / suppress / GENERATED file write
- recalibrate force-recompute when prior GENERATED (R6)

Console output must be English only (no emoji, no Chinese).
"""

from __future__ import annotations

from unittest.mock import Mock as _UsageRecorderMock

from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from video_transcript_api.api.processing_options import normalize_processing_options
from video_transcript_api.api.services import llm_ops
from video_transcript_api.utils.llm_status import ChaptersStatus, SummaryStatus


# ---------------------------------------------------------------------------
# R7: chapters alone must not require title LLM
# ---------------------------------------------------------------------------

class TestRequiresLlmTitleChapters:
    def test_chapters_only_does_not_require_title(self):
        assert (
            llm_ops._requires_llm_title(
                {
                    "calibrate": False,
                    "summarize": False,
                    "infer_speaker_names": False,
                    "chapters": True,
                },
                use_speaker_recognition=False,
            )
            is False
        )

    def test_summarize_still_requires_title(self):
        assert (
            llm_ops._requires_llm_title(
                {
                    "calibrate": False,
                    "summarize": True,
                    "infer_speaker_names": False,
                    "chapters": False,
                },
                use_speaker_recognition=False,
            )
            is True
        )


# ---------------------------------------------------------------------------
# R3: need_chapters satisfaction matrix (pure helper logic mirror)
# ---------------------------------------------------------------------------

def _chapters_layer_satisfied(cached_status, has_file: bool) -> bool:
    """Mirror of transcription.py need_chapters satisfaction table."""
    if cached_status == ChaptersStatus.GENERATED and has_file:
        return True
    if cached_status in (
        ChaptersStatus.SKIPPED_SHORT,
        ChaptersStatus.SKIPPED_NO_TIMELINE,
    ):
        return True
    return False


class TestNeedChaptersMatrix:
    @pytest.mark.parametrize(
        "status,has_file,expected",
        [
            (ChaptersStatus.GENERATED, True, True),
            (ChaptersStatus.GENERATED, False, False),  # status/file mismatch
            (ChaptersStatus.SKIPPED_SHORT, False, True),
            (ChaptersStatus.SKIPPED_NO_TIMELINE, False, True),
            (ChaptersStatus.FAILED, False, False),
            (ChaptersStatus.DISABLED, False, False),
            (None, False, False),
            (None, True, False),  # file without status
            (ChaptersStatus.FAILED, True, False),
        ],
    )
    def test_layer_satisfaction(self, status, has_file, expected):
        assert _chapters_layer_satisfied(status, has_file) is expected

    def test_need_chapters_false_when_satisfied_and_requested(self):
        requested = True
        satisfied = _chapters_layer_satisfied(ChaptersStatus.GENERATED, True)
        assert (requested and not satisfied) is False

    def test_need_chapters_true_when_failed_and_requested(self):
        requested = True
        satisfied = _chapters_layer_satisfied(ChaptersStatus.FAILED, False)
        assert (requested and not satisfied) is True

    def test_need_chapters_false_when_not_requested(self):
        requested = False
        satisfied = _chapters_layer_satisfied(ChaptersStatus.FAILED, False)
        assert (requested and not satisfied) is False


# ---------------------------------------------------------------------------
# _save_llm_results chapters branches
# ---------------------------------------------------------------------------

class TestSaveLlmResultsChapters:
    def _patch_cm(self, monkeypatch, *, snapshot=None, old_status=None):
        mock_cm = MagicMock()
        mock_cm.media_lock.return_value.__enter__ = MagicMock(return_value=None)
        mock_cm.media_lock.return_value.__exit__ = MagicMock(return_value=False)
        mock_cm.get_cache_strict.return_value = snapshot or {
            "file_path": "/tmp/cache/x",
        }
        mock_cm.invalidate_llm_status.return_value = old_status or {}
        mock_cm.save_llm_result.return_value = True
        monkeypatch.setattr(llm_ops, "cache_manager", mock_cm)
        return mock_cm

    def _base_result(self, **overrides):
        d = {
            "校对文本": "calibrated body",
            "内容总结": "summary body",
            "skip_summary": False,
            "summary_status": SummaryStatus.GENERATED,
            "stats": {"calibration_status": "full"},
            "models_used": {},
            "calibrate_success": True,
            "summary_success": True,
        }
        d.update(overrides)
        return d

    def test_generated_writes_chapters_file_and_status(self, monkeypatch):
        mock_cm = self._patch_cm(monkeypatch)
        chapters = [
            {
                "index": 0,
                "title": "Intro",
                "gist": "Hello",
                "start_seg": 0,
                "end_seg": 2,
                "start_time": 0.0,
                "end_time": 10.0,
            }
        ]
        result = llm_ops._save_llm_results(
            task_id="t1",
            platform="youtube",
            media_id="m1",
            use_speaker_recognition=False,
            result_dict=self._base_result(
                chapters_status=ChaptersStatus.GENERATED,
                chapters=chapters,
                chapters_fingerprint="fp1",
                chapters_segment_count=3,
                chapters_source_kind="segments",
            ),
            calibrate_only=False,
            processing_options={
                "calibrate": True,
                "summarize": True,
                "infer_speaker_names": True,
                "chapters": True,
            },
        )
        chapters_calls = [
            c
            for c in mock_cm.save_llm_result.call_args_list
            if c.kwargs.get("llm_type") == "chapters"
        ]
        assert len(chapters_calls) == 1
        payload = chapters_calls[0].kwargs["content"]
        assert payload["format_version"] == "v1"
        assert payload["chapters"][0]["start_seg"] == 0
        assert payload["source"]["fingerprint"] == "fp1"
        assert result["chapters_status"] == ChaptersStatus.GENERATED
        assert (
            mock_cm.save_llm_status.call_args.kwargs["chapters_status"]
            == ChaptersStatus.GENERATED
        )

        assert result["chapters_status"] == ChaptersStatus.GENERATED
        assert (
            mock_cm.save_llm_status.call_args.kwargs["chapters_status"]
            == ChaptersStatus.GENERATED
        )

    def test_failed_passes_chapters_error_to_save_llm_status(self, monkeypatch):
        """FAILED layer must carry ChaptersResult.error into save_llm_status so
        the failure reason lands in llm_status.json (not only in app.log).
        Production incident task_1f8a978a: the reason was invisible on disk."""
        mock_cm = self._patch_cm(monkeypatch)
        llm_ops._save_llm_results(
            task_id="t-cherr-failed",
            platform="youtube",
            media_id="m1",
            use_speaker_recognition=False,
            result_dict=self._base_result(
                chapters_status=ChaptersStatus.FAILED,
                chapters=[],
                chapters_error="Semantic validation failed after retry: boom",
            ),
            calibrate_only=False,
            processing_options=normalize_processing_options(
                {"chapters": True, "summarize": True}
            ),
        )
        kwargs = mock_cm.save_llm_status.call_args.kwargs
        assert kwargs["chapters_status"] == ChaptersStatus.FAILED
        assert kwargs["chapters_error"] == (
            "Semantic validation failed after retry: boom"
        )

    def test_chapters_error_falls_back_to_stats(self, monkeypatch):
        """Coordinator writes the error into stats["chapters_error"]; a result_dict
        without a top-level key must still pick it up from stats."""
        mock_cm = self._patch_cm(monkeypatch)
        llm_ops._save_llm_results(
            task_id="t-cherr-stats",
            platform="youtube",
            media_id="m1",
            use_speaker_recognition=False,
            result_dict=self._base_result(
                chapters_status=ChaptersStatus.FAILED,
                chapters=[],
                stats={
                    "calibration_status": "full",
                    "chapters_error": "from coordinator stats",
                },
            ),
            calibrate_only=False,
            processing_options=normalize_processing_options(
                {"chapters": True, "summarize": True}
            ),
        )
        kwargs = mock_cm.save_llm_status.call_args.kwargs
        assert kwargs["chapters_error"] == "from coordinator stats"

    def test_generated_passes_none_error(self, monkeypatch):
        """GENERATED round carries no error (chapters_error=None); clearing the
        stale failure reason is enforced inside save_llm_status, keyed on the
        generated status itself."""
        mock_cm = self._patch_cm(monkeypatch)
        llm_ops._save_llm_results(
            task_id="t-cherr-gen",
            platform="youtube",
            media_id="m1",
            use_speaker_recognition=False,
            result_dict=self._base_result(
                chapters_status=ChaptersStatus.GENERATED,
                chapters=[
                    {
                        "index": 0,
                        "title": "Intro",
                        "gist": "Hello",
                        "start_seg": 0,
                        "end_seg": 2,
                        "start_time": 0.0,
                        "end_time": 10.0,
                    }
                ],
                chapters_fingerprint="fp1",
                chapters_segment_count=3,
                chapters_source_kind="segments",
            ),
            calibrate_only=False,
            processing_options=normalize_processing_options(
                {"chapters": True, "summarize": True}
            ),
        )
        kwargs = mock_cm.save_llm_status.call_args.kwargs
        assert kwargs["chapters_status"] == ChaptersStatus.GENERATED
        assert kwargs["chapters_error"] is None

    def test_untouched_layer_refills_stale_chapters_error(self, monkeypatch):
        """Layer-untouched round (resummarize / generate_notes) must refill the
        historical chapters_error. invalidate_llm_status is write-ahead: the old
        llm_status.json is already gone when save_llm_status merges, so passing
        the raw round value (None) silently drops the persisted failure
        diagnostic while the refilled chapters_status stays FAILED."""
        old = {
            "chapters_status": ChaptersStatus.FAILED,
            "chapters_error": "stale semantic validation failure",
        }
        snapshot = {
            "file_path": "/tmp/cache/x",
            "llm_chapters": {"chapters": [{"title": "Old"}]},
            "llm_status": old,
        }
        mock_cm = self._patch_cm(monkeypatch, snapshot=snapshot, old_status=old)
        result = llm_ops._save_llm_results(
            task_id="t-cherr-refill",
            platform="youtube",
            media_id="m1",
            use_speaker_recognition=False,
            result_dict=self._base_result(
                chapters_status=None,
                chapters=[],
            ),
            calibrate_only=False,
            processing_options={
                "calibrate": False,
                "summarize": True,
                "infer_speaker_names": False,
                "chapters": False,
            },
        )
        assert result["chapters_status"] is None
        kwargs = mock_cm.save_llm_status.call_args.kwargs
        assert kwargs["chapters_status"] is None
        assert kwargs["chapters_error"] is None
        assert isinstance(kwargs["base_status"].get("calibration_generation"), str)
        assert kwargs["base_status"]["calibration_generation"]
        assert {
            k: v
            for k, v in kwargs["base_status"].items()
            if k != "calibration_generation"
        } == old
        assert kwargs.get("clear_fields") is None

    def test_skipped_does_not_write_chapters_file(self, monkeypatch):
        mock_cm = self._patch_cm(monkeypatch)
        llm_ops._save_llm_results(
            task_id="t2",
            platform="youtube",
            media_id="m1",
            use_speaker_recognition=False,
            result_dict=self._base_result(
                chapters_status=ChaptersStatus.SKIPPED_SHORT,
                chapters=[],
            ),
            calibrate_only=False,
            processing_options=normalize_processing_options(
                {"chapters": True, "summarize": True}
            ),
        )
        chapters_calls = [
            c
            for c in mock_cm.save_llm_result.call_args_list
            if c.kwargs.get("llm_type") == "chapters"
        ]
        assert chapters_calls == []
        assert (
            mock_cm.save_llm_status.call_args.kwargs["chapters_status"]
            == ChaptersStatus.SKIPPED_SHORT
        )

    def test_suppress_does_not_overwrite_generated(self, monkeypatch):
        """Existing GENERATED + chapters=false must not rewrite file/status."""
        old = {"chapters_status": ChaptersStatus.GENERATED, "summary_status": "generated"}
        snapshot = {
            "file_path": "/tmp/cache/x",
            "llm_calibrated": "old",
            "llm_summary": "old sum",
            "llm_chapters": {"chapters": [{"title": "Old"}]},
            "llm_status": old,
        }
        mock_cm = self._patch_cm(monkeypatch, snapshot=snapshot, old_status=old)
        result = llm_ops._save_llm_results(
            task_id="t3",
            platform="youtube",
            media_id="m1",
            use_speaker_recognition=False,
            result_dict=self._base_result(
                chapters_status=None,
                chapters=[],
            ),
            calibrate_only=False,
            processing_options={
                "calibrate": True,
                "summarize": True,
                "infer_speaker_names": True,
                "chapters": False,
            },
        )
        chapters_calls = [
            c
            for c in mock_cm.save_llm_result.call_args_list
            if c.kwargs.get("llm_type") == "chapters"
        ]
        assert chapters_calls == []
        # effective None => preserve the existing generated chapters status.
        assert result["chapters_status"] is None
        kwargs = mock_cm.save_llm_status.call_args.kwargs
        assert kwargs["chapters_status"] is None
        assert isinstance(kwargs["base_status"].get("calibration_generation"), str)
        assert kwargs["base_status"]["calibration_generation"]
        assert {
            k: v
            for k, v in kwargs["base_status"].items()
            if k != "calibration_generation"
        } == old
        assert kwargs.get("clear_fields") is None
        # calibration/summary still written (not wiped)
        assert kwargs["summary_status"] is not None

    def test_disabled_when_no_prior_and_not_requested(self, monkeypatch):
        mock_cm = self._patch_cm(monkeypatch, old_status={})
        result = llm_ops._save_llm_results(
            task_id="t4",
            platform="youtube",
            media_id="m1",
            use_speaker_recognition=False,
            result_dict=self._base_result(chapters_status=None, chapters=[]),
            calibrate_only=False,
            processing_options={
                "calibrate": True,
                "summarize": True,
                "infer_speaker_names": True,
                "chapters": False,
            },
        )
        assert result["chapters_status"] == ChaptersStatus.DISABLED
        assert (
            mock_cm.save_llm_status.call_args.kwargs["chapters_status"]
            == ChaptersStatus.DISABLED
        )

    def test_save_does_not_wipe_calibration_summary_when_writing_chapters(
        self, monkeypatch
    ):
        mock_cm = self._patch_cm(
            monkeypatch,
            old_status={
                "calibration_status": "full",
                "summary_status": "generated",
            },
        )
        llm_ops._save_llm_results(
            task_id="t5",
            platform="youtube",
            media_id="m1",
            use_speaker_recognition=False,
            result_dict=self._base_result(
                chapters_status=ChaptersStatus.GENERATED,
                chapters=[{"index": 0, "title": "A", "gist": "g", "start_seg": 0, "end_seg": 1, "start_time": 0, "end_time": 1}],
                chapters_fingerprint="x",
                chapters_segment_count=2,
                chapters_source_kind="dialogs",
            ),
            calibrate_only=False,
            processing_options=normalize_processing_options(None),
        )
        kwargs = mock_cm.save_llm_status.call_args.kwargs
        assert kwargs["calibration_status"] == "full"
        assert kwargs["summary_status"] == SummaryStatus.GENERATED
        assert kwargs["chapters_status"] == ChaptersStatus.GENERATED

    def test_chapters_recompute_preserves_other_generation_notes(
        self, monkeypatch, tmp_path
    ):
        """Recomputing chapters for stale expected_files_loc must never unlink
        llm_notes.txt belonging to a newer cache generation."""
        gen_v2_dir = tmp_path / "gen-v2"
        gen_v2_dir.mkdir()
        notes_path = gen_v2_dir / "llm_notes.txt"
        notes_path.write_text("fresh v2 notes", encoding="utf-8")
        snapshot = {
            "file_path": str(gen_v2_dir),
            "files_loc": "2026/youtube/m1-v2",
            "llm_status": {"notes_status": "generated"},
        }
        self._patch_cm(
            monkeypatch,
            snapshot=snapshot,
            old_status={"notes_status": "generated"},
        )
        warnings = []
        monkeypatch.setattr(
            llm_ops.logger, "warning", lambda msg, *_a, **_k: warnings.append(str(msg))
        )

        llm_ops._save_llm_results(
            task_id="t-stale-gen",
            platform="youtube",
            media_id="m1",
            use_speaker_recognition=False,
            result_dict=self._base_result(
                expected_files_loc="2026/youtube/m1-v1",
                chapters_status=ChaptersStatus.GENERATED,
                chapters=[
                    {
                        "index": 0,
                        "title": "A",
                        "gist": "g",
                        "start_seg": 0,
                        "end_seg": 1,
                        "start_time": 0,
                        "end_time": 1,
                    }
                ],
                chapters_fingerprint="x",
                chapters_segment_count=2,
                chapters_source_kind="dialogs",
            ),
            calibrate_only=False,
            processing_options=normalize_processing_options(None),
        )

        assert notes_path.exists()
        assert notes_path.read_text(encoding="utf-8") == "fresh v2 notes"
        assert any(
            "notes-invalidation-generation-mismatch" in msg for msg in warnings
        ), f"expected mismatch warning, got: {warnings}"


# ---------------------------------------------------------------------------
# Recalibrate chapters gate through the real _handle_llm_task path
# ---------------------------------------------------------------------------

class TestRecalibrateChaptersSkipGate:
    """Assert the skip_chapters flag the coordinator actually receives.

    The recalibrate route (tasks.py) builds llm_task with calibrate_only=True
    and processing_options=normalize_processing_options(None), so
    chapters_requested is always True on that path and must not decide the
    chapters gate. Only a prior GENERATED status forces recompute; any other
    prior state (SKIPPED_*/FAILED/DISABLED/no status) must reach the
    coordinator with skip_chapters=True to avoid unbudgeted LLM spend.
    """

    def _run_handle_llm_task(self, monkeypatch, *, old_status=None,
                             task_overrides=None):
        captured = {}

        mock_cm = MagicMock()
        mock_cm.media_lock.return_value.__enter__ = MagicMock(return_value=None)
        mock_cm.media_lock.return_value.__exit__ = MagicMock(return_value=False)
        llm_status = {}
        if old_status is not None:
            llm_status["chapters_status"] = old_status
        mock_cm.get_cache_strict.return_value = {
            # no file_path -> _should_backfill_summary deterministically False
            "llm_status": llm_status,
            "llm_processed": {
                "dialogs": [
                    {"speaker": "A", "start_time": 0.0, "end_time": 1.0,
                     "text": "x"},
                    {"speaker": "A", "start_time": 1.0, "end_time": 2.0,
                     "text": "y"},
                ],
            },
        }
        mock_cm.invalidate_llm_status.return_value = {}
        mock_cm.save_llm_result.return_value = True
        mock_cm.save_llm_status.return_value = True
        mock_cm.get_task_by_id.return_value = {"view_token": "tok"}
        mock_cm.update_task_status.return_value = True

        def fake_process(**kwargs):
            captured.update(kwargs)
            return {
                "calibrated_text": "calibrated",
                "summary_text": "summary",
                "stats": {
                    "calibration_status": "full",
                    "summary_status": SummaryStatus.GENERATED,
                },
                "models_used": {},
            }

        mock_coordinator = MagicMock()
        mock_coordinator.process = fake_process

        class _FakeQueue:
            def task_done(self):
                pass

        class _FakeRouter:
            def send_text(self, content, **kwargs):
                return {"fake": True}

            def notify_task_status(self, **kwargs):
                return {"fake": True}

        @contextmanager
        def noop_lock(task_id):
            yield

        monkeypatch.setattr(llm_ops, "llm_task_queue", _FakeQueue())
        monkeypatch.setattr(llm_ops, "cache_manager", mock_cm)
        monkeypatch.setattr(llm_ops, "llm_coordinator", mock_coordinator)
        monkeypatch.setattr(llm_ops, "task_lock", noop_lock)
        monkeypatch.setattr(
            llm_ops, "get_notification_router", lambda: _FakeRouter()
        )

        llm_task = {
            # Mirrors the recalibrate route payload (tasks.py): calibrate_only
            # + normalized default processing_options (chapters_requested is
            # therefore always True on this path).
            "task_id": "task-recal",
            "expected_files_loc": "recalibration-generation",
            "url": "https://example.com/v/1",
            "platform": "youtube",
            "media_id": "vid-1",
            "video_title": "Video 1",
            "author": "author",
            "description": "desc",
            "transcript": "transcript",
            "use_speaker_recognition": False,
            "transcription_data": None,
            "wechat_webhook": None,
            "notification_webhooks": {},
            "is_generic": False,
            "calibrate_only": True,
            "processing_options": normalize_processing_options(None),
        }
        if task_overrides:
            llm_task.update(task_overrides)

        llm_ops._handle_llm_task(llm_task)
        return captured

    @pytest.mark.parametrize(
        "old_status",
        [
            ChaptersStatus.SKIPPED_SHORT,
            ChaptersStatus.SKIPPED_NO_TIMELINE,
            ChaptersStatus.FAILED,
            ChaptersStatus.DISABLED,
            None,
        ],
    )
    def test_recalibrate_skips_chapters_unless_prior_generated(
        self, monkeypatch, old_status
    ):
        captured = self._run_handle_llm_task(monkeypatch, old_status=old_status)
        assert captured["skip_chapters"] is True
        assert captured["timeline_segments"] is None

    def test_recalibrate_prior_generated_forces_recompute(self, monkeypatch):
        captured = self._run_handle_llm_task(
            monkeypatch, old_status=ChaptersStatus.GENERATED
        )
        assert captured["skip_chapters"] is False
        # chapters actually runs: timeline seed resolved from cached dialogs
        assert captured["timeline_segments"] == [
            {"speaker": "A", "start_time": 0.0, "end_time": 1.0, "text": "x"},
            {"speaker": "A", "start_time": 1.0, "end_time": 2.0, "text": "y"},
        ]

    def test_non_recalibrate_chapters_requested_still_runs(self, monkeypatch):
        captured = self._run_handle_llm_task(
            monkeypatch, task_overrides={"calibrate_only": False}
        )
        assert captured["skip_chapters"] is False

    def test_non_recalibrate_chapters_not_requested_still_skips(
        self, monkeypatch
    ):
        captured = self._run_handle_llm_task(
            monkeypatch,
            task_overrides={
                "calibrate_only": False,
                "processing_options": normalize_processing_options(
                    {"chapters": False}
                ),
            },
        )
        assert captured["skip_chapters"] is True


class TestBuildResultDictChapters:
    def test_chapters_fields_pass_through(self):
        result = llm_ops._build_result_dict(
            {
                "calibrated_text": "c",
                "summary_text": "s",
                "stats": {
                    "chapters_status": ChaptersStatus.GENERATED,
                    "chapters": [{"index": 0, "title": "T", "gist": "g", "start_seg": 0, "end_seg": 1, "start_time": 0.0, "end_time": 1.0}],
                    "chapters_fingerprint": "fp",
                    "chapters_segment_count": 2,
                    "chapters_source_kind": "dialogs",
                },
                "models_used": {},
            }
        )
        assert result["chapters_status"] == ChaptersStatus.GENERATED
        assert result["chapters"][0]["title"] == "T"
        assert result["chapters_fingerprint"] == "fp"


class TestRealCacheManagerChaptersRoundtrip:
    """End-to-end file write via real CacheManager + _save_llm_results."""

    def test_generated_persists_llm_chapters_json(self, tmp_path, monkeypatch):
        from video_transcript_api.cache.cache_manager import CacheManager

        cm = CacheManager(cache_dir=str(tmp_path / "cache"))
        monkeypatch.setattr(llm_ops, "cache_manager", cm)
        published = cm.save_cache(
            platform="youtube",
            url="https://example.com/v",
            media_id="vid-chapters",
            use_speaker_recognition=False,
            transcript_data="hello world transcript",
            transcript_type="capswriter",
            title="T",
            author="A",
            description="",
        )
        chapters = [
            {
                "index": 0,
                "title": "Opening",
                "gist": "Starts here.",
                "start_seg": 0,
                "end_seg": 3,
                "start_time": 0.0,
                "end_time": 42.0,
            }
        ]
        effective = llm_ops._save_llm_results(
            task_id="task-ch",
            platform="youtube",
            media_id="vid-chapters",
            use_speaker_recognition=False,
            result_dict={
                "expected_files_loc": published["files_loc"],
                "校对文本": "calibrated",
                "内容总结": "summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "chapters_status": ChaptersStatus.GENERATED,
                "chapters": chapters,
                "chapters_fingerprint": "fp-real",
                "chapters_segment_count": 4,
                "chapters_source_kind": "segments",
                "stats": {"calibration_status": "full"},
                "models_used": {},
                "calibrate_success": True,
                "summary_success": True,
            },
            calibrate_only=False,
            processing_options=normalize_processing_options(None),
        )
        assert effective["chapters_status"] == ChaptersStatus.GENERATED
        cached = cm.get_cache(
            platform="youtube", media_id="vid-chapters", use_speaker_recognition=False
        )
        assert "llm_chapters" in cached
        assert cached["llm_chapters"]["format_version"] == "v1"
        assert cached["llm_chapters"]["chapters"][0]["start_seg"] == 0
        assert cached["llm_status"]["chapters_status"] == ChaptersStatus.GENERATED
        on_disk = Path(cached["file_path"]) / "llm_chapters.json"
        assert on_disk.exists()
        cm.close()


class TestResolveChaptersTimeline:
    def test_prefers_task_timeline_segments(self, monkeypatch):
        mock_cm = MagicMock()
        monkeypatch.setattr(llm_ops, "cache_manager", mock_cm)
        segs, kind = llm_ops._resolve_chapters_timeline_segments(
            llm_task={"timeline_segments": [{"text": "a", "start_time": 0}]},
            platform="youtube",
            media_id="m",
            use_speaker_recognition=False,
        )
        assert kind == "segments"
        assert segs[0]["text"] == "a"
        mock_cm.get_cache_strict.assert_not_called()

    def test_task_timeline_segments_kind_passthrough(self, monkeypatch):
        """Issue #227 last broken link: the kind recorded by transcription at
        seed-resolve time must survive the llm_task handoff instead of being
        relabeled "segments" by branch 1."""
        mock_cm = MagicMock()
        monkeypatch.setattr(llm_ops, "cache_manager", mock_cm)
        segs, kind = llm_ops._resolve_chapters_timeline_segments(
            llm_task={
                "timeline_segments": [{"text": "d0", "start_time": 0}],
                "timeline_segments_kind": "cached_dialogs",
            },
            platform="youtube",
            media_id="m",
            use_speaker_recognition=False,
        )
        assert kind == "cached_dialogs"
        assert segs[0]["text"] == "d0"
        mock_cm.get_cache_strict.assert_not_called()

    def test_uses_cached_dialogs(self, monkeypatch):
        mock_cm = MagicMock()
        mock_cm.get_cache_strict.return_value = {
            "llm_processed": {
                "dialogs": [
                    {"text": "d0", "start_time": "00:00:01"},
                    {"text": "d1", "start_time": "00:00:02"},
                ],
            },
            "file_path": "/tmp/x",
        }
        monkeypatch.setattr(llm_ops, "cache_manager", mock_cm)
        segs, kind = llm_ops._resolve_chapters_timeline_segments(
            llm_task={},
            platform="youtube",
            media_id="m",
            use_speaker_recognition=True,
        )
        assert kind == "cached_dialogs"
        assert segs[0]["text"] == "d0"


class TestSingleSpeakerNoCalibrationTimeline:
    """#456 & #446: single-speaker skip_calibration keeps raw segments for
    chapters when dialogs collapse to 1 merged turn; estimated segments never
    masquerade as exact chapter anchors."""

    def _make_real_coordinator(self, tmp_path, cm):
        from video_transcript_api.llm.coordinator import LLMCoordinator

        coordinator = LLMCoordinator(
            config_dict={
                "llm": {
                    "api_key": "test-key",
                    "base_url": "https://example.invalid",
                    "calibrate_model": "test-model",
                    "summary_model": "test-model",
                    "min_summary_threshold": 10000,
                    "min_chapters_threshold": 20,
                    "contradiction_scan_enabled": False,
                }
            },
            cache_dir=str(tmp_path / "llm_cache"),
            media_cache_manager=cm,
            usage_recorder=_UsageRecorderMock(),
        )

        def _fake_call(**kwargs):
            task_type = kwargs.get("task_type")
            resp = MagicMock()
            if task_type == "chapters":
                resp.structured_output = {
                    "chapters": [
                        {"title": "Part One", "gist": "First part", "start_seg": 0},
                        {"title": "Part Two", "gist": "Second part", "start_seg": 1},
                    ]
                }
                resp.text = ""
                return resp
            if task_type == "key_info":
                resp.structured_output = {
                    "names": [], "places": [], "technical_terms": [],
                    "brands": [], "abbreviations": {}, "foreign_terms": [],
                    "other_entities": [],
                }
                resp.text = ""
                return resp
            if task_type == "speaker_inference":
                resp.structured_output = {
                    "speaker_mapping": {"Speaker1": "Alice"},
                    "confidence": {"Speaker1": 0.95},
                    "candidates": {
                        "Speaker1": [
                            {
                                "name": "Alice",
                                "evidence_type": "dialog_address",
                                "evidence_quote": "Welcome to part one",
                            }
                        ]
                    },
                }
                resp.text = ""
                return resp
            resp.structured_output = {}
            resp.text = ""
            return resp

        coordinator.llm_client.call = MagicMock(side_effect=_fake_call)
        return coordinator

    def _run_single_speaker_no_calibration(
        self, tmp_path, monkeypatch, media_id: str, raw_segments: list[dict]
    ):
        from video_transcript_api.cache.cache_manager import CacheManager

        cm = CacheManager(cache_dir=str(tmp_path / "cache"))
        published = cm.save_cache(
            platform="youtube", url=f"https://example.com/{media_id}", media_id=media_id,
            use_speaker_recognition=True, transcript_data={"segments": raw_segments},
            transcript_type="funasr", title="Single Speaker Talk", author="Alice", description="",
        )
        monkeypatch.setattr(llm_ops, "cache_manager", cm)
        seed, seed_kind = llm_ops._resolve_chapters_timeline_segments(
            llm_task={}, platform="youtube", media_id=media_id, use_speaker_recognition=True,
        )
        coordinator = self._make_real_coordinator(tmp_path, cm)
        coord_result = coordinator.process(
            content=raw_segments, title="Single Speaker Talk", author="Alice",
            platform="youtube", media_id=media_id, skip_summary=True, skip_calibration=True,
            infer_speaker_names=False, contradiction_scan=False,
            timeline_segments=seed, timeline_segments_kind=seed_kind,
            expected_files_loc=published["files_loc"], use_speaker_recognition=True,
        )
        return cm, published, coordinator, seed_kind, coord_result

    def test_single_speaker_no_calibration_multi_segment_generates_chapters(
        self, tmp_path, monkeypatch
    ):
        import json
        from video_transcript_api.api.routes import views as views_module
        from video_transcript_api.llm.processors.notes_processor import (
            compute_notes_anchor_fingerprint,
        )
        from video_transcript_api.utils.rendering import render_calibrated_content_smart

        raw_segments = [
            {"speaker": "Speaker1", "start_time": 0.0, "end_time": 60.0, "text": "Welcome to part one of this single speaker lecture."},
            {"speaker": "Speaker1", "start_time": 60.0, "end_time": 120.0, "text": "Now let us move into part two with concrete details.", "time_estimated": True},
            {"speaker": "Speaker1", "start_time": 120.0, "end_time": 180.0, "text": "Finally part three wraps up all remaining points.", "time_estimated": True},
        ]
        cm, published, _, seed_kind, coord_result = self._run_single_speaker_no_calibration(
            tmp_path, monkeypatch, "single-spk-1", raw_segments
        )
        assert seed_kind == "segments"
        assert coord_result["stats"]["chapters_status"] == ChaptersStatus.GENERATED
        assert coord_result["stats"]["chapters_source_kind"] == "dialogs"
        assert coord_result["stats"]["chapters_segment_count"] == 3
        assert len(coord_result["stats"]["chapters"]) == 2
        assert len(coord_result["structured_data"]["dialogs"]) == 3

        llm_ops._save_llm_results(
            task_id="t-single-spk", platform="youtube", media_id="single-spk-1",
            use_speaker_recognition=True, calibrate_only=False,
            result_dict={**llm_ops._build_result_dict(coord_result), "expected_files_loc": published["files_loc"]},
            processing_options=normalize_processing_options({"calibrate": False, "summarize": False, "chapters": True}),
        )
        cache_dir = Path(cm.get_cache("youtube", "single-spk-1", use_speaker_recognition=True)["file_path"])
        processed_on_disk = json.loads((cache_dir / "llm_processed.json").read_text(encoding="utf-8"))
        chapters_on_disk = json.loads((cache_dir / "llm_chapters.json").read_text(encoding="utf-8"))
        assert chapters_on_disk["source"]["kind"] == "dialogs"
        assert chapters_on_disk["source"]["fingerprint"] == compute_notes_anchor_fingerprint(
            processed_on_disk["dialogs"]
        )

        first, second = chapters_on_disk["chapters"]
        assert (first["start_time"], first["end_time"], first["time_estimated"]) == (0.0, 60.0, False)
        assert (second["start_time"], second["end_time"], second["time_estimated"]) == (60.0, 180.0, True)

        view_chapters = [
            {**ch, "jump_ok": views_module._compute_anchor_fingerprint(processed_on_disk["dialogs"]) == chapters_on_disk["source"]["fingerprint"]}
            for ch in chapters_on_disk["chapters"]
        ]
        rendered = render_calibrated_content_smart(str(cache_dir), chapters=view_chapters)
        assert rendered is not None
        a0 = rendered.find('id="chapter-anchor-0"')
        d0 = rendered.find('id="dlg-0"')
        a1 = rendered.find('id="chapter-anchor-1"')
        d1 = rendered.find('id="dlg-1"')
        assert -1 < a0 < d0 < a1 < d1
        cm.close()

    def test_mixed_exact_and_estimated_timeline_remains_usable_anchor_source(self):
        from video_transcript_api.llm.processors.chapters_processor import (
            has_usable_chapter_anchors,
        )

        mixed_two = [
            {"text": "Opening exact anchor segment.", "start_time": "00:00:00", "end_time": "00:00:30"},
            {"text": "Followup estimated segment.", "start_time": "00:00:30", "end_time": "00:01:00", "time_estimated": True},
        ]
        assert has_usable_chapter_anchors(mixed_two) is True
        assert has_usable_chapter_anchors([mixed_two[0]]) is False
        assert has_usable_chapter_anchors([mixed_two[1], {**mixed_two[1], "text": "Second est."}]) is False

    def test_single_speaker_no_calibration_single_raw_segment_still_skips(
        self, tmp_path, monkeypatch
    ):
        raw_segments = [
            {
                "speaker": "Speaker1",
                "start_time": 0.0,
                "end_time": 180.0,
                "text": "Single monolithic segment long enough to pass threshold alone.",
            }
        ]
        cm, _, coordinator, _, coord_result = self._run_single_speaker_no_calibration(
            tmp_path, monkeypatch, "single-seg-1", raw_segments
        )
        assert coord_result["stats"]["chapters_status"] == ChaptersStatus.SKIPPED_NO_TIMELINE
        coordinator.llm_client.call.assert_not_called()
        cm.close()

    def test_estimated_segments_are_not_exact_chapter_anchors(self):
        from video_transcript_api.llm.core.config import LLMConfig
        from video_transcript_api.llm.processors.chapters_processor import ChaptersProcessor

        cfg = LLMConfig(
            api_key="k",
            base_url="https://example.invalid",
            calibrate_model="m",
            summary_model="m",
            min_chapters_threshold=10,
        )
        llm_client = MagicMock()
        proc = ChaptersProcessor(llm_client=llm_client, config=cfg)

        all_estimated = [
            {"text": "Estimated part one text.", "start_time": "00:00:00", "end_time": "00:00:40", "time_estimated": True},
            {"text": "Estimated part two text.", "start_time": "00:00:40", "end_time": "00:01:20", "time_estimated": True},
        ]
        res_all_est = proc.process(all_estimated, title="All Estimated")
        assert res_all_est.status == ChaptersStatus.SKIPPED_NO_TIMELINE
        llm_client.call.assert_not_called()

        resp = MagicMock()
        resp.structured_output = {
            "chapters": [
                {"title": "Exact start", "gist": "First", "start_seg": 0},
                {"title": "Estimated start", "gist": "Second", "start_seg": 1},
            ]
        }
        llm_client.call.return_value = resp
        mixed = [
            {"text": "Exact anchor segment.", "start_time": "00:00:00", "end_time": "00:00:10"},
            {"text": "Estimated middle segment.", "start_time": "00:00:40", "end_time": "00:01:20", "time_estimated": True},
            {"text": "Exact closing segment.", "start_time": "00:01:20", "end_time": "00:02:00"},
        ]
        res_mixed = proc.process(mixed, title="Mixed")
        assert res_mixed.status == ChaptersStatus.GENERATED
        sent_prompt = llm_client.call.call_args.kwargs["user_prompt"]
        assert "[1] ~00:40 Estimated middle segment." in sent_prompt
        assert res_mixed.chapters[0].start_time == 0.0
        assert res_mixed.chapters[0].end_time == 10.0
        assert res_mixed.chapters[0].time_estimated is False
        assert res_mixed.chapters[1].start_time == 40.0
        assert res_mixed.chapters[1].end_time == 120.0
        assert res_mixed.chapters[1].time_estimated is True


def test_unusable_persisted_timeline_does_not_fall_back_to_memory(tmp_path):
    from video_transcript_api.llm.coordinator import LLMCoordinator

    coordinator = LLMCoordinator(config_dict={"llm": {
        "api_key": "test-key", "base_url": "https://example.invalid",
        "calibrate_model": "test-model", "summary_model": "test-model",
        "min_chapters_threshold": 20, "contradiction_scan_enabled": False,
    }}, cache_dir=str(tmp_path / "cache"), media_cache_manager=MagicMock(), usage_recorder=_UsageRecorderMock())
    content = [
        {"text": "First in-memory segment with enough text.", "start_time": 0, "end_time": 10},
        {"text": "Second in-memory segment with enough text.", "start_time": 10, "end_time": 20},
    ]
    coordinator._route_to_calibration_processor = MagicMock(return_value={
        "calibrated_text": "First and second in-memory segment with enough text.",
        "structured_data": {"dialogs": [{"text": "no timestamps"}]}, "stats": {},
    })
    result = coordinator.process(
        content=content, title="Example", skip_summary=True, skip_calibration=True,
        infer_speaker_names=False, contradiction_scan=False,
        timeline_segments=[{"text": "Persisted without timestamps"}],
        timeline_segments_kind="segments", expected_files_loc=None, use_speaker_recognition=False,
    )
    assert result["stats"]["chapters_status"] == ChaptersStatus.SKIPPED_NO_TIMELINE
