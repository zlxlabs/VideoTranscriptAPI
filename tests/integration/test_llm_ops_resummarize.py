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
from loguru import logger as loguru_logger
from starlette.requests import Request

from video_transcript_api.api.routes import views

from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.utils.task_status import TaskStatus
from src.video_transcript_api.utils.llm_status import (
    CalibrationStatus,
    ChaptersStatus,
    NotesStatus,
    SummaryStatus,
)
from src.video_transcript_api.api.services import llm_ops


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


def _recalibrate_task(task_id, generation):
    """Mirrors routes/tasks.py::recalibrate payload: calibrate_only=True with
    normalized default processing_options (summarize=True, chapters=True)."""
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
        "transcript": "raw transcript text",
        "use_speaker_recognition": False,
        "transcription_data": None,
        "cached_speaker_count": None,
        "is_generic": False,
        "wechat_webhook": None,
        "notification_channel": None,
        "notification_webhooks": {},
        "calibrate_only": True,
        "processing_options": {
            "calibrate": True,
            "summarize": True,
            "infer_speaker_names": True,
            "chapters": True,
        },
    }


def _seed_recalibrate_cache(cm, *, summary_status=None, summary_text=None, write_status=True):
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
        platform="youtube",
        media_id="vid1",
        use_speaker_recognition=False,
        expected_files_loc=generation,
        llm_type="calibrated",
        content="prior calibrated text",
    )
    if summary_text is not None:
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            expected_files_loc=generation,
            llm_type="summary",
            content=summary_text,
        )
    if write_status:
        cm.save_llm_status(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            expected_files_loc=generation,
            calibration_status=CalibrationStatus.FULL,
            summary_status=summary_status,
            chapters_status=ChaptersStatus.DISABLED,
        )
    return generation


class TestRecalibrateSummaryDecision:
    """Issue #442: recalibrate summary backfill is decided by the single
    status-based judge, never by llm_summary.txt file presence."""

    def test_recalibrate_keeps_disabled_summary_closed_when_file_missing(self, cm):
        generation = _seed_recalibrate_cache(
            cm, summary_status=SummaryStatus.DISABLED, summary_text=None
        )
        task_id = cm.create_task(
            url="https://example.com/v1", platform="youtube", media_id="vid1",
        )["task_id"]
        cm.update_task_status(task_id, TaskStatus.CALIBRATING)

        captured_kwargs = {}

        def fake_process(**kwargs):
            captured_kwargs.update(kwargs)
            return {
                "calibrated_text": "recalibrated text",
                "summary_text": None if kwargs["skip_summary"] else "unwanted summary",
                "stats": {
                    "calibration_status": CalibrationStatus.FULL,
                    "summary_status": (
                        None if kwargs["skip_summary"] else SummaryStatus.GENERATED
                    ),
                },
                "models_used": {},
            }

        coordinator = MagicMock()
        coordinator.process.side_effect = fake_process

        ctxs = _patches(cm, coordinator)
        for c in ctxs:
            c.start()
        try:
            llm_ops._handle_llm_task(_recalibrate_task(task_id, generation))
        finally:
            for c in ctxs:
                c.stop()

        assert captured_kwargs["skip_calibration"] is False
        assert captured_kwargs["skip_summary"] is True, (
            "explicitly DISABLED summary must stay closed during recalibrate"
        )
        cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        assert cache_data["llm_calibrated"] == "recalibrated text"
        assert "llm_summary" not in cache_data
        assert not os.path.exists(
            os.path.join(cache_data["file_path"], "llm_summary.txt")
        )
        assert cache_data["llm_status"]["summary_status"] == SummaryStatus.DISABLED
        assert cm.get_task_by_id(task_id)["summary_status"] == SummaryStatus.DISABLED

    def test_recalibrate_preserves_existing_valid_summary(self, cm):
        from src.video_transcript_api.utils.llm_status import (
            LayerValidity,
            artifact_layer_validity,
        )

        assert not hasattr(llm_ops, "_should_backfill_summary")
        generation = _seed_recalibrate_cache(
            cm,
            summary_status=SummaryStatus.GENERATED,
            summary_text="existing valid summary",
        )
        snapshot = cm.get_cache(
            "youtube", "vid1", use_speaker_recognition=False, exact_variant=True
        )
        assert (
            artifact_layer_validity(snapshot, layer="summary")
            is LayerValidity.SATISFIED
        )

        task_id = cm.create_task(
            url="https://example.com/v1", platform="youtube", media_id="vid1",
        )["task_id"]
        cm.update_task_status(task_id, TaskStatus.CALIBRATING)

        captured_kwargs = {}

        def fake_process(**kwargs):
            captured_kwargs.update(kwargs)
            return {
                "calibrated_text": "recalibrated text",
                "summary_text": None,
                "stats": {
                    "calibration_status": CalibrationStatus.FULL,
                    "summary_status": None,
                },
                "models_used": {},
            }

        coordinator = MagicMock()
        coordinator.process.side_effect = fake_process

        ctxs = _patches(cm, coordinator)
        for c in ctxs:
            c.start()
        try:
            llm_ops._handle_llm_task(_recalibrate_task(task_id, generation))
        finally:
            for c in ctxs:
                c.stop()

        assert captured_kwargs["skip_calibration"] is False
        assert captured_kwargs["skip_summary"] is True
        cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        assert cache_data["llm_calibrated"] == "recalibrated text"
        assert cache_data["llm_summary"] == "existing valid summary"
        assert cache_data["llm_status"]["summary_status"] == SummaryStatus.GENERATED

    @pytest.mark.parametrize(
        "legacy_summary_text",
        [
            pytest.param(None, id="no_summary_file_no_status"),
            pytest.param("unverified legacy summary", id="file_without_status"),
        ],
    )
    def test_recalibrate_backfills_stateless_legacy_cache(
        self, cm, legacy_summary_text
    ):
        generation = _seed_recalibrate_cache(
            cm,
            summary_status=None,
            summary_text=legacy_summary_text,
            write_status=False,
        )
        task_id = cm.create_task(
            url="https://example.com/v1", platform="youtube", media_id="vid1",
        )["task_id"]
        cm.update_task_status(task_id, TaskStatus.CALIBRATING)

        captured_kwargs = {}

        def fake_process(**kwargs):
            captured_kwargs.update(kwargs)
            return {
                "calibrated_text": "recalibrated text",
                "summary_text": None if legacy_summary_text else "backfilled summary",
                "stats": {
                    "calibration_status": CalibrationStatus.FULL,
                    "summary_status": None if legacy_summary_text else SummaryStatus.GENERATED,
                },
                "models_used": {},
            }

        coordinator = MagicMock()
        coordinator.process.side_effect = fake_process

        log_lines = []
        sink_id = loguru_logger.add(
            lambda message: log_lines.append(str(message)), level="WARNING"
        )
        ctxs = _patches(cm, coordinator)
        for c in ctxs:
            c.start()
        try:
            llm_ops._handle_llm_task(_recalibrate_task(task_id, generation))
        finally:
            for c in ctxs:
                c.stop()
            loguru_logger.remove(sink_id)

        assert captured_kwargs["skip_calibration"] is False
        assert captured_kwargs["skip_summary"] is bool(legacy_summary_text)
        if not legacy_summary_text:
            assert any(
                "artifact-validity-not-satisfied" in line and "layer=summary" in line
                for line in log_lines
            ), f"expected artifact-validity-not-satisfied warning, got: {log_lines}"
        cache_data = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        assert cache_data["llm_summary"] == (legacy_summary_text or "backfilled summary")
        if not legacy_summary_text:
            assert cache_data["llm_status"]["summary_status"] == SummaryStatus.GENERATED
