"""Integration test: /api/resummarize's summary-only llm_task must regenerate
ONLY the summary layer -- the already-persisted calibration/chapters layers
(files AND llm_status.json values) must stay untouched.

The llm_task built here mirrors exactly what routes/tasks.py::resummarize
puts on the LLM queue (fixed processing_options={"calibrate": False,
"summarize": True, "infer_speaker_names": False, "chapters": False},
transcript taken from the cached llm_calibrated text, transcription_data=
None, no calibrate_only flag). _handle_llm_task/_save_llm_results need no
changes for this: suppress_calibration = calibrated_exists_before and not
calibrate_requested protects the calibrated layer, and llm_status.json's
merge-on-write semantics preserve the untouched layers' old values.

All console output must be in English only (no emoji, no Chinese).
"""
import asyncio
import json
import os
from unittest.mock import MagicMock, patch

import pytest
from starlette.requests import Request

from video_transcript_api.api.routes import views

from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.utils.task_status import TaskStatus
from src.video_transcript_api.utils.llm_status import (
    CalibrationStatus,
    ChaptersStatus,
    NotesStatus,
    SummaryStatus,
    transcript_source_fingerprint,
)
from src.video_transcript_api.api.services import llm_ops
from src.video_transcript_api.api.processing_options import normalize_processing_options


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


def _seed_prior_run_with_failed_summary(cm):
    """Simulate a prior full-flow run: real calibrated layer + chapters both
    persisted with honest statuses, but the summary layer FAILED (the exact
    production incident /api/resummarize exists to repair)."""
    generation = cm.save_cache(
        platform="youtube",
        url="https://example.com/v1",
        media_id="vid1",
        use_speaker_recognition=False,
        transcript_data="raw transcript text",
        transcript_type="capswriter",
        title="Demo",
        author="Alice",
    )["files_loc"]
    cm.save_llm_result(
        platform="youtube", media_id="vid1", use_speaker_recognition=False,
        expected_files_loc=generation,
        llm_type="calibrated", content="REAL calibrated text from a genuine LLM pass",
    )
    cm.save_llm_result(
        platform="youtube", media_id="vid1", use_speaker_recognition=False,
        expected_files_loc=generation,
        llm_type="chapters", content={"chapters": [{"title": "Chapter"}]},
    )
    cm.save_llm_result(
        platform="youtube", media_id="vid1", use_speaker_recognition=False,
        expected_files_loc=generation,
        llm_type="notes", content="## Chapter\n- Existing notes.",
    )
    cm.save_llm_status(
        platform="youtube", media_id="vid1", use_speaker_recognition=False,
        expected_files_loc=generation,
        calibration_status=CalibrationStatus.FULL,
        calibration_stats={"total_segments": 3},
        summary_status=SummaryStatus.FAILED,
        chapters_status=ChaptersStatus.GENERATED,
        notes_status=NotesStatus.GENERATED,
        artifact_provenance={
            "schema_version": "artifact-provenance-v1",
            "layers": {"chapters": {"kind": "chapters"}, "notes": {"kind": "notes"}},
        },
    )
    cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
    status_path = os.path.join(cache_data["file_path"], "llm_status.json")
    with open(status_path, encoding="utf-8") as file:
        status = json.load(file)
    status["future_layer_status"] = "generated"
    with open(status_path, "w", encoding="utf-8") as file:
        json.dump(status, file, ensure_ascii=False)
    return generation


def _resummarize_task(task_id, generation):
    """Mirrors the llm_task built by routes/tasks.py::resummarize:
    summary-only processing_options, transcript from the cached
    llm_calibrated text, transcription_data=None, no calibrate_only."""
    return {
        "task_id": task_id,
        "url": "https://example.com/v1",
        "display_url": "https://example.com/v1",
        "platform": "youtube",
        "media_id": "vid1",
        "expected_files_loc": generation,
        "video_title": "Demo",
        "author": "Alice",
        "description": "",
        "transcript": "REAL calibrated text from a genuine LLM pass",
        "use_speaker_recognition": False,
        "transcription_data": None,
        "cached_speaker_count": None,
        "is_generic": False,
        "wechat_webhook": None,
        "notification_channel": None,
        "notification_webhooks": {},
        "processing_options": {
            "calibrate": False,
            "summarize": True,
            "infer_speaker_names": False,
            "chapters": False,
        },
    }


def _patches(cm, coordinator):
    """Patch only the true external I/O boundaries (LLM coordinator, queue,
    notifications) -- cache_manager and _save_llm_results stay REAL so the
    layered-cache suppression + llm_status.json merge semantics actually run,
    which is exactly what this test asserts."""
    return [
        patch.object(llm_ops, "cache_manager", cm),
        patch.object(llm_ops, "llm_coordinator", coordinator),
        patch.object(llm_ops, "llm_task_queue", MagicMock()),
        patch.object(llm_ops, "_render_completion_body", MagicMock()),
        patch.object(llm_ops, "get_notification_router", lambda: MagicMock()),
        patch.object(llm_ops, "_generate_title_if_needed", lambda t, title, tr: title),
        patch.object(llm_ops, "_prepare_llm_content", lambda t, tr, spk: tr),
    ]


class TestResummarizeOnlyTouchesSummaryLayer:
    def test_summary_regenerated_calibrated_layer_untouched(self, cm, monkeypatch):
        generation = _seed_prior_run_with_failed_summary(cm)
        task_id = cm.create_task(
            url="https://example.com/v1", platform="youtube", media_id="vid1",
        )["task_id"]
        cm.update_task_status(task_id, TaskStatus.CALIBRATING)

        cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        calibrated_path = os.path.join(cache_data["file_path"], "llm_calibrated.txt")
        notes_path = os.path.join(cache_data["file_path"], "llm_notes.txt")
        with open(notes_path, "rb") as file:
            notes_before = file.read()
        with open(calibrated_path, "r", encoding="utf-8") as f:
            calibrated_before = f.read()
        calibrated_mtime_before = os.path.getmtime(calibrated_path)

        coordinator = MagicMock()
        # Real coordinator.process(skip_calibration=True) behavior: calibration
        # comes back DISABLED (this round didn't touch it), a real summary is
        # produced. Chapters were not requested this round.
        coordinator.process.return_value = {
            "calibrated_text": "disabled placeholder text",
            "summary_text": "a real fresh summary",
            "stats": {
                "calibration_status": CalibrationStatus.DISABLED,
                "summary_status": SummaryStatus.GENERATED,
            },
            "models_used": {},
        }

        ctxs = _patches(cm, coordinator)
        for c in ctxs:
            c.start()
        try:
            llm_ops._handle_llm_task(_resummarize_task(task_id, generation))
        finally:
            for c in ctxs:
                c.stop()

        row = cm.get_task_by_id(task_id)
        assert row["status"] == "success"

        # Summary layer: regenerated on disk and in llm_status.json.
        cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        summary_path = os.path.join(cache_data["file_path"], "llm_summary.txt")
        with open(summary_path, "r", encoding="utf-8") as f:
            assert f.read() == "a real fresh summary"
        assert cache_data["llm_status"]["summary_status"] == SummaryStatus.GENERATED

        # Calibrated layer: file content AND mtime untouched -- the
        # placeholder text from this skip-calibration round must never be
        # written over the real calibrated text.
        with open(calibrated_path, "r", encoding="utf-8") as f:
            assert f.read() == calibrated_before
        assert os.path.getmtime(calibrated_path) == calibrated_mtime_before

        # llm_status.json merge semantics: the untouched layers keep their
        # old values, only summary_status moves failed -> generated.
        assert cache_data["llm_status"]["calibration_status"] == CalibrationStatus.FULL
        assert cache_data["llm_status"]["chapters_status"] == ChaptersStatus.GENERATED
        assert cache_data["llm_status"]["notes_status"] == NotesStatus.GENERATED
        assert cache_data["llm_status"]["future_layer_status"] == "generated"
        with open(notes_path, "rb") as file:
            assert file.read() == notes_before

        status_path = os.path.join(cache_data["file_path"], "llm_status.json")
        with open(status_path, encoding="utf-8") as file:
            persisted_status = json.load(file)
        assert persisted_status["notes_status"] == NotesStatus.GENERATED
        assert persisted_status["future_layer_status"] == "generated"

        monkeypatch.setattr(views, "cache_manager", cm)
        request = Request({
            "type": "http",
            "method": "GET",
            "path": f"/view/{cm.get_task_by_id(task_id)['view_token']}",
            "query_string": b"raw=notes",
            "headers": [],
            "client": ("127.0.0.1", 12345),
        })
        response = asyncio.run(views.view_transcript(
            view_token=cm.get_task_by_id(task_id)["view_token"],
            request=request,
            raw="notes",
        ))
        assert response.status_code == 200

    def test_rewriting_chapters_clears_stale_notes_status_and_provenance(self, cm):
        generation = _seed_prior_run_with_failed_summary(cm)
        result = {
            "expected_files_loc": generation,
            "校对文本": "unused because calibration is suppressed",
            "stats": {"calibration_status": CalibrationStatus.DISABLED},
            "chapters_status": ChaptersStatus.GENERATED,
            "chapters": [{"title": "Rewritten chapter"}],
        }

        with patch.object(llm_ops, "cache_manager", cm):
            llm_ops._save_llm_results(
                task_id="chapter-rewrite",
                platform="youtube",
                media_id="vid1",
                use_speaker_recognition=False,
                result_dict=result,
                calibrate_only=False,
                processing_options={
                    "calibrate": False,
                    "summarize": False,
                    "chapters": True,
                },
            )

        cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        status = cache_data["llm_status"]
        assert "notes_status" not in status
        assert "notes" not in status["artifact_provenance"]["layers"]
        assert status["chapters_status"] == ChaptersStatus.GENERATED


def _recalibrate_task(generation):
    """Mirrors the llm_task built by routes/tasks.py::recalibrate: calibrate_only
    with the normalized default processing_options, transcript taken from the
    cached transcript_data."""
    return {
        "task_id": None,
        "expected_files_loc": generation,
        "url": "https://example.com/v1",
        "display_url": "https://example.com/v1",
        "platform": "youtube",
        "media_id": "vid1",
        "video_title": "Demo",
        "author": "Alice",
        "description": "",
        "transcript": "raw transcript text",
        "use_speaker_recognition": False,
        "transcription_data": None,
        "is_generic": False,
        "wechat_webhook": None,
        "notification_webhooks": {},
        "calibrate_only": True,
        "processing_options": normalize_processing_options(None),
    }


def _seed_recalibrate_cache(cm, *, summary_text=None, summary_status=None):
    """Seed a cache whose calibration layer is only the locally formatted
    disabled placeholder (a prior calibrate=False run) plus an optional
    summary layer with optional honest status."""
    generation = cm.save_cache(
        platform="youtube",
        url="https://example.com/v1",
        media_id="vid1",
        use_speaker_recognition=False,
        transcript_data="raw transcript text",
        transcript_type="capswriter",
        title="Demo",
        author="Alice",
    )["files_loc"]
    cm.save_llm_result(
        platform="youtube", media_id="vid1", use_speaker_recognition=False,
        expected_files_loc=generation, llm_type="calibrated",
        content="locally formatted placeholder text",
    )
    if summary_text is not None:
        cm.save_llm_result(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            expected_files_loc=generation, llm_type="summary",
            content=summary_text,
        )
    if summary_status is not None:
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            expected_files_loc=generation,
            calibration_status=CalibrationStatus.DISABLED,
            summary_status=summary_status,
        )
    return generation


def _recording_coordinator(calls):
    """Coordinator double that records the skip_summary flag it receives and
    answers the way the real coordinator does: a skipped summary layer yields
    no text and no status, otherwise a real generated summary."""
    coordinator = MagicMock()

    def _process(**kwargs):
        calls.append(kwargs)
        summary_text = None
        summary_status = None
        artifact_sources = {
            "calibration": {
                "recipe_version": "calibration-v1",
                "source_fingerprint": "a" * 64,
                "generation_kind": "llm",
            }
        }
        if not kwargs.get("skip_summary"):
            summary_text = "a fresh summary from this round"
            summary_status = SummaryStatus.GENERATED
            artifact_sources["summary"] = {
                "recipe_version": "summary-v1",
                "source_fingerprint": "b" * 64,
                "generation_kind": "llm",
            }
        return {
            "calibrated_text": "REAL calibrated text from this round",
            "summary_text": summary_text,
            "stats": {
                "calibration_status": CalibrationStatus.FULL,
                "calibration_stats": {
                    "total_segments": 1, "calibrated_segments": 1,
                    "fallback_segments": 0, "low_quality_segments": 0,
                },
                "summary_status": summary_status,
            },
            "models_used": {},
            "artifact_sources": artifact_sources,
        }

    coordinator.process.side_effect = _process
    return coordinator


def _run_recalibrate(cm, task, coordinator):
    task_id = cm.create_task(
        url="https://example.com/v1", platform="youtube", media_id="vid1",
    )["task_id"]
    cm.update_task_status(task_id, TaskStatus.CALIBRATING)
    task["task_id"] = task_id
    ctxs = _patches(cm, coordinator)
    for ctx in ctxs:
        ctx.start()
    try:
        llm_ops._handle_llm_task(task)
    finally:
        for ctx in ctxs:
            ctx.stop()
    return task_id


class TestRecalibrateRespectsSummaryLayerState:
    """#442: recalibrate decides the summary layer from the honest status of
    the current media/variant, never from whether llm_summary.txt exists."""

    def test_disabled_summary_without_file_is_not_reopened(self, cm):
        generation = _seed_recalibrate_cache(
            cm, summary_status=SummaryStatus.DISABLED
        )
        calls = []
        _run_recalibrate(cm, _recalibrate_task(generation), _recording_coordinator(calls))

        # The user switched the summary layer off: this round only calibrates.
        assert calls[0]["skip_summary"] is True
        cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        assert cache_data["llm_status"]["summary_status"] == SummaryStatus.DISABLED
        assert cache_data["llm_status"]["calibration_status"] == CalibrationStatus.FULL
        assert not os.path.exists(
            os.path.join(cache_data["file_path"], "llm_summary.txt")
        )

        # Contrast in the same scenario: a summary that really was generated
        # is left untouched by the next recalibrate round.
        cm.save_llm_result(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            expected_files_loc=generation, llm_type="summary",
            content="EXISTING valid summary text",
        )
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            expected_files_loc=generation,
            calibration_status=CalibrationStatus.FULL,
            summary_status=SummaryStatus.GENERATED,
            artifact_provenance={
                "schema_version": "artifact-provenance-v1",
                "layers": {
                    "summary": {
                        "transcript_source_fingerprint": (
                            transcript_source_fingerprint("raw transcript text")
                        ),
                    }
                },
            },
        )
        calls.clear()
        _run_recalibrate(cm, _recalibrate_task(generation), _recording_coordinator(calls))

        assert calls[0]["skip_summary"] is True
        cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        assert cache_data["llm_summary"] == "EXISTING valid summary text"
        assert cache_data["llm_status"]["summary_status"] == SummaryStatus.GENERATED

    def test_generated_empty_summary_is_redone(self, cm):
        generation = _seed_recalibrate_cache(
            cm, summary_text="   ", summary_status=SummaryStatus.GENERATED
        )
        calls = []
        _run_recalibrate(cm, _recalibrate_task(generation), _recording_coordinator(calls))
        assert calls[0]["skip_summary"] is False
        cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        assert cache_data["llm_summary"] == "a fresh summary from this round"

    def test_legacy_summary_file_without_status_is_redone_once(self, cm):
        generation = _seed_recalibrate_cache(
            cm, summary_text="STALE legacy summary text"
        )
        calls = []
        _run_recalibrate(cm, _recalibrate_task(generation), _recording_coordinator(calls))

        # A legacy cache has no llm_status.json, so the summary layer carries
        # no trusted terminal state at all -- the leftover file alone no
        # longer counts as finished, the round backfills it exactly once and
        # the honest status gets written.
        assert calls[0]["skip_summary"] is False
        cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        assert cache_data["llm_summary"] == "a fresh summary from this round"
        assert cache_data["llm_status"]["summary_status"] == SummaryStatus.GENERATED

        # Once the state exists the same request leaves the summary alone.
        calls.clear()
        _run_recalibrate(cm, _recalibrate_task(generation), _recording_coordinator(calls))
        assert calls[0]["skip_summary"] is True


class TestTwoPhaseCalibrationThenSummarySourceFingerprint:
    """Two-round flow (calibrate-only, then summary-only) must record summary's
    own transcript_source_fingerprint from the raw cached transcript -- never
    from the calibrated text input or from calibration's provenance record.
    """

    @pytest.mark.parametrize("use_speaker_recognition", [False, True])
    def test_two_phase_summary_validity_tracks_own_source_fingerprint(
        self, cm, tmp_path, use_speaker_recognition
    ):
        from types import SimpleNamespace

        from src.video_transcript_api.llm.coordinator import LLMCoordinator
        from src.video_transcript_api.utils.llm_status import (
            LayerValidity,
            artifact_layer_validity,
            transcript_source_fingerprint,
        )

        transcript_v1 = (
            {
                "segments": [
                    {"speaker": "SPEAKER_00", "text": "Original opening line.", "start": 0.0, "end": 2.0},
                    {"speaker": "SPEAKER_01", "text": "Original reply line.", "start": 2.0, "end": 4.0},
                ]
            }
            if use_speaker_recognition
            else "Original raw transcript text for two-phase test."
        )
        transcript_v2 = (
            {
                "segments": [
                    {"speaker": "SPEAKER_00", "text": "Replaced transcript opening.", "start": 0.0, "end": 2.0},
                    {"speaker": "SPEAKER_01", "text": "Replaced transcript reply.", "start": 2.0, "end": 4.0},
                ]
            }
            if use_speaker_recognition
            else "Replaced raw transcript text from a new transcription."
        )
        raw_text_v1 = (
            "SPEAKER_00: Original opening line.\nSPEAKER_01: Original reply line."
            if use_speaker_recognition
            else transcript_v1
        )
        raw_text_v2 = (
            "SPEAKER_00: Replaced transcript opening.\nSPEAKER_01: Replaced transcript reply."
            if use_speaker_recognition
            else transcript_v2
        )

        gen1 = cm.save_cache(
            platform="youtube",
            url="https://example.com/two-phase",
            media_id="two-phase-vid",
            use_speaker_recognition=use_speaker_recognition,
            transcript_data=transcript_v1,
            transcript_type="funasr" if use_speaker_recognition else "capswriter",
            title="Two Phase Demo",
            author="Alice",
        )["files_loc"]

        with (
            patch("src.video_transcript_api.llm.coordinator.LLMClient"),
            patch("src.video_transcript_api.llm.coordinator.KeyInfoExtractor"),
            patch("src.video_transcript_api.llm.coordinator.SpeakerInferencer"),
            patch("src.video_transcript_api.llm.coordinator.UnifiedQualityValidator"),
            patch("src.video_transcript_api.llm.coordinator.PlainTextProcessor"),
            patch("src.video_transcript_api.llm.coordinator.SpeakerAwareProcessor"),
            patch("src.video_transcript_api.llm.coordinator.SummaryProcessor"),
            patch("src.video_transcript_api.llm.coordinator.ChaptersProcessor"),
        ):
            coordinator = LLMCoordinator(
                config_dict={
                    "llm": {
                        "api_key": "test-key",
                        "base_url": "http://test.invalid",
                        "calibrate_model": "cal-model",
                        "summary_model": "sum-model",
                        "min_summary_threshold": 1,
                        "structured_calibration": {"min_chunk_length": 1},
                    }
                },
                cache_dir=str(tmp_path / "llm_cache"),
                media_cache_manager=cm,
            )

        coordinator.plain_text_processor.process = MagicMock(
            return_value={
                "calibrated_text": "CALIBRATED plain text (distinct from raw)",
                "key_info": {},
                "stats": {
                    "calibration_status": CalibrationStatus.FULL,
                    "total_segments": 1,
                    "calibrated_segments": 1,
                    "fallback_segments": 0,
                    "low_quality_segments": 0,
                },
            }
        )
        coordinator.speaker_aware_processor.process = MagicMock(
            return_value={
                "calibrated_text": "Alice: Original opening line.\nBob: Original reply line.",
                "key_info": {},
                "stats": {
                    "calibration_status": CalibrationStatus.FULL,
                    "calibration_stats": {"total_chunks": 1, "fallback_count": 0},
                },
                "structured_data": {
                    "dialogs": [
                        {"speaker": "Alice", "speaker_id": "SPEAKER_00", "text": "Original opening line."},
                        {"speaker": "Bob", "speaker_id": "SPEAKER_01", "text": "Original reply line."},
                    ],
                    "speaker_mapping": {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"},
                },
            }
        )
        coordinator.summary_processor.process = MagicMock(
            return_value=SimpleNamespace(
                text="Summary generated in round two.",
                status=SummaryStatus.GENERATED,
            )
        )

        def _run_llm(task_payload):
            tid = cm.create_task(
                url="https://example.com/two-phase",
                platform="youtube",
                media_id="two-phase-vid",
                use_speaker_recognition=use_speaker_recognition,
            )["task_id"]
            cm.update_task_status(tid, TaskStatus.CALIBRATING)
            task_payload["task_id"] = tid
            ctxs = [
                patch.object(llm_ops, "cache_manager", cm),
                patch.object(llm_ops, "llm_coordinator", coordinator),
                patch.object(llm_ops, "llm_task_queue", MagicMock()),
                patch.object(llm_ops, "_render_completion_body", MagicMock()),
                patch.object(llm_ops, "get_notification_router", lambda: MagicMock()),
                patch.object(llm_ops, "_generate_title_if_needed", lambda t, title, tr: title),
                patch.object(llm_ops, "config", {"llm": {}}),
            ]
            for ctx in ctxs:
                ctx.start()
            try:
                llm_ops._handle_llm_task(task_payload)
            finally:
                for ctx in ctxs:
                    ctx.stop()
            assert cm.get_task_by_id(tid)["status"] == TaskStatus.SUCCESS

        # Round 1: calibrate only (summarize=False).
        _run_llm({
            "expected_files_loc": gen1,
            "url": "https://example.com/two-phase",
            "display_url": "https://example.com/two-phase",
            "platform": "youtube",
            "media_id": "two-phase-vid",
            "video_title": "Two Phase Demo",
            "author": "Alice",
            "description": "",
            "transcript": raw_text_v1,
            "use_speaker_recognition": use_speaker_recognition,
            "transcription_data": transcript_v1 if use_speaker_recognition else None,
            "is_generic": False,
            "wechat_webhook": None,
            "notification_channel": None,
            "notification_webhooks": {},
            "processing_options": {
                "calibrate": True, "summarize": False, "chapters": False,
            },
        })

        after_round1 = cm.get_cache(
            "youtube", "two-phase-vid",
            use_speaker_recognition=use_speaker_recognition, exact_variant=True,
        )
        assert after_round1["llm_status"]["calibration_status"] == CalibrationStatus.FULL
        assert after_round1["llm_status"]["summary_status"] == SummaryStatus.DISABLED

        # Round 2: summary only, feeding cached calibrated text and
        # transcription_data=None (exact cache-hit partial-backfill / resummarize shape).
        _run_llm({
            "expected_files_loc": gen1,
            "url": "https://example.com/two-phase",
            "display_url": "https://example.com/two-phase",
            "platform": "youtube",
            "media_id": "two-phase-vid",
            "video_title": "Two Phase Demo",
            "author": "Alice",
            "description": "",
            "transcript": after_round1["llm_calibrated"],
            "use_speaker_recognition": use_speaker_recognition,
            "transcription_data": None,
            "is_generic": False,
            "wechat_webhook": None,
            "notification_channel": None,
            "notification_webhooks": {},
            "processing_options": {
                "calibrate": False, "summarize": True, "chapters": False,
            },
        })

        after_round2 = cm.get_cache(
            "youtube", "two-phase-vid",
            use_speaker_recognition=use_speaker_recognition, exact_variant=True,
        )
        expected_fp_v1 = transcript_source_fingerprint(transcript_v1)
        summary_layer_record = after_round2["llm_status"]["artifact_provenance"][
            "layers"
        ]["summary"]
        assert summary_layer_record["transcript_source_fingerprint"] == expected_fp_v1

        # Transcript unchanged -> summary is SATISFIED.
        assert artifact_layer_validity(
            after_round2, layer="summary", artifact_present=True,
        ) is LayerValidity.SATISFIED

        # Replace transcript and re-calibrate only (so calibration's own
        # fingerprint advances to v2 while summary still belongs to v1).
        gen2 = cm.save_cache(
            platform="youtube",
            url="https://example.com/two-phase",
            media_id="two-phase-vid",
            use_speaker_recognition=use_speaker_recognition,
            transcript_data=transcript_v2,
            transcript_type="funasr" if use_speaker_recognition else "capswriter",
            title="Two Phase Demo",
            author="Alice",
        )["files_loc"]
        _run_llm({
            "expected_files_loc": gen2,
            "url": "https://example.com/two-phase",
            "display_url": "https://example.com/two-phase",
            "platform": "youtube",
            "media_id": "two-phase-vid",
            "video_title": "Two Phase Demo",
            "author": "Alice",
            "description": "",
            "transcript": raw_text_v2,
            "use_speaker_recognition": use_speaker_recognition,
            "transcription_data": transcript_v2 if use_speaker_recognition else None,
            "is_generic": False,
            "wechat_webhook": None,
            "notification_channel": None,
            "notification_webhooks": {},
            "processing_options": {
                "calibrate": True, "summarize": False, "chapters": False,
            },
        })

        after_replace = cm.get_cache(
            "youtube", "two-phase-vid",
            use_speaker_recognition=use_speaker_recognition, exact_variant=True,
        )
        cal_record_v2 = after_replace["llm_status"]["artifact_provenance"]["layers"][
            "calibration"
        ]
        assert cal_record_v2["transcript_source_fingerprint"] == (
            transcript_source_fingerprint(transcript_v2)
        )
        assert artifact_layer_validity(
            after_replace, layer="calibration", artifact_present=True,
        ) is LayerValidity.SATISFIED
        # Summary's own fingerprint still points at v1 -> REDO despite
        # calibration matching v2.
        assert artifact_layer_validity(
            after_replace, layer="summary", artifact_present=True,
        ) is LayerValidity.REDO
