"""Publish monotonicity for calibration artifacts (issues #418 / #417).

A later calibration round must not replace a published FULL or PARTIAL
artifact with a worse result (NONE, or PARTIAL over FULL) when the input
fingerprint still matches. The task and its notification must record this
round as failed. First-run placeholders and strictly better results still
replace. Publication is two-phase: every artifact and the status file are
staged first and only committed (os.replace) after the whole round wrote
successfully, so a mid-round failure leaves the previous version intact.

The "same input" judgment is not re-implemented here: it is the same
predicate the cache-hit path uses (transcription_cache_hit), so fixtures seed
the published fingerprint with that predicate's own candidate values.

Disk is the publish boundary: tests use a real CacheManager temp dir and
the real _save_llm_results / _handle_llm_task path, then read file bytes.

Console output is ASCII English only.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger as loguru_logger

from src.video_transcript_api.api.services import llm_ops
from src.video_transcript_api.api.processing_options import normalize_processing_options
from src.video_transcript_api.api.services.transcription_cache_hit import (
    calibration_input_fingerprints,
)
from src.video_transcript_api.cache import artifact_store
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.utils.llm_status import (
    CalibrationStatus,
    SummaryStatus,
)
from src.video_transcript_api.utils.task_status import TaskStatus

PLATFORM = "youtube"
MEDIA_ID = "monotonic-vid"
URL = "https://example.com/monotonic-vid"
OLD_TEXT = "OLD published calibrated text"
OLD_STRUCTURED = {
    "format_version": "v3",
    "dialogs": [{"id": 1, "text": "OLD published dialog"}],
    "speaker_mapping": {"S1": "Alice"},
}
NEW_NONE_TEXT = "NEW fallback original text that must not replace the published draft"
NEW_NONE_STRUCTURED = {
    "dialogs": [{"id": 1, "text": "NEW fallback dialog"}],
    "speaker_mapping": {"S1": "Placeholder"},
}
# A fabricated fingerprint that no recomputed input can produce: it stands
# for "the published draft was made from a different input".
FINGERPRINT_B = "b" * 64
DEFAULT_OPTIONS = {"calibrate": True, "summarize": False, "chapters": False}


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


class LogSink:
    def __init__(self):
        self.lines = []

    def write(self, message):
        self.lines.append(str(message))

    def flush(self):
        pass


class NotificationSpy:
    def __init__(self):
        self.calls = []

    def notify_task_status(self, **kwargs):
        self.calls.append(kwargs)
        return {"wechat": True}


def _seed_transcript(cm, *, speaker=False):
    published = cm.save_cache(
        platform=PLATFORM,
        url=URL,
        media_id=MEDIA_ID,
        use_speaker_recognition=speaker,
        transcript_data=(
            {"segments": [{"text": "raw", "speaker": "S1"}]}
            if speaker
            else "raw transcript text"
        ),
        transcript_type="funasr" if speaker else "capswriter",
        title="Demo",
        author="Alice",
    )
    return published["files_loc"]


def _provenance(status, fingerprint):
    return {
        "schema_version": "artifact-provenance-v1",
        "layers": {
            "calibration": {
                "schema_version": "artifact-record-v1",
                "recipe_version": "calibration-v1",
                "source_fingerprint": fingerprint,
                "output_sha256": "c" * 64,
                "generated_at": "2026-01-01T00:00:00+00:00",
                "producer_version": "test",
                "generation_kind": "llm",
                "actual_model": "unknown",
                "prompt_version": "unknown",
                "language": "zh-CN",
            }
        },
    }


def _input_fingerprint(cm, *, speaker=False, options=None):
    """The calibration input fingerprint the hit judgment computes right now.

    Both the hit judgment and the publish guard call the same predicate, so a
    fixture that wants "same input" must seed exactly these candidate values.
    """
    snapshot = cm.get_cache(
        PLATFORM, MEDIA_ID, use_speaker_recognition=speaker, exact_variant=True,
    )
    normalized = normalize_processing_options(options or DEFAULT_OPTIONS)
    return calibration_input_fingerprints(snapshot, normalized)[0]


def _seed_published(cm, generation, status, *, fingerprint=None, speaker=False):
    if fingerprint is None:
        fingerprint = _input_fingerprint(cm, speaker=speaker)
    assert cm.save_llm_result(
        platform=PLATFORM,
        media_id=MEDIA_ID,
        use_speaker_recognition=speaker,
        expected_files_loc=generation,
        llm_type="calibrated",
        content=OLD_TEXT,
    )
    assert cm.save_llm_result(
        platform=PLATFORM,
        media_id=MEDIA_ID,
        use_speaker_recognition=speaker,
        expected_files_loc=generation,
        llm_type="structured",
        content={
            "dialogs": OLD_STRUCTURED["dialogs"],
            "speaker_mapping": OLD_STRUCTURED["speaker_mapping"],
        },
    )
    assert cm.save_llm_result(
        platform=PLATFORM,
        media_id=MEDIA_ID,
        use_speaker_recognition=speaker,
        expected_files_loc=generation,
        llm_type="summary",
        content="OLD summary text",
    )
    cm.save_llm_status(
        platform=PLATFORM,
        media_id=MEDIA_ID,
        use_speaker_recognition=speaker,
        expected_files_loc=generation,
        calibration_status=status,
        calibration_stats={"total_segments": 2, "calibrated_segments": 2},
        summary_status=SummaryStatus.GENERATED,
        artifact_provenance=_provenance(status, fingerprint),
    )


def _artifact_dir(cm, *, speaker=False):
    snapshot = cm.get_cache(
        PLATFORM, MEDIA_ID, use_speaker_recognition=speaker, exact_variant=True,
    )
    return Path(snapshot["file_path"])


def _bytes(cm, name, *, speaker=False):
    return (_artifact_dir(cm, speaker=speaker) / name).read_bytes()


def _result_dict(generation, calibration_status, *, fingerprint, text=NEW_NONE_TEXT, structured=None):
    return {
        "expected_files_loc": generation,
        "校对文本": text,
        "内容总结": None,
        "skip_summary": True,
        "summary_status": None,
        "chapters_status": None,
        "calibrate_success": calibration_status != CalibrationStatus.NONE,
        "summary_success": False,
        "structured_data": dict(NEW_NONE_STRUCTURED if structured is None else structured),
        "stats": {
            "calibration_status": calibration_status,
            "calibration_stats": {"total_segments": 1, "fallback_segments": 1},
            "summary_status": None,
        },
        "models_used": {},
        "artifact_sources": {
            "calibration": {
                "recipe_version": "calibration-v1",
                "source_fingerprint": fingerprint,
                "generation_kind": "formatted_fallback",
            }
        },
    }


def _save(cm, generation, calibration_status, *, speaker=False, **kwargs):
    structured = kwargs.pop("structured", None)
    fingerprint = kwargs.pop("fingerprint", None)
    if fingerprint is None:
        fingerprint = _input_fingerprint(cm, speaker=speaker)
    result = _result_dict(
        generation, calibration_status,
        fingerprint=fingerprint, structured=structured, **kwargs,
    )
    with patch.object(llm_ops, "cache_manager", cm):
        return llm_ops._save_llm_results(
            task_id="monotonic-task",
            platform=PLATFORM,
            media_id=MEDIA_ID,
            use_speaker_recognition=speaker,
            result_dict=result,
            calibrate_only=True,
            processing_options={"calibrate": True, "summarize": False, "chapters": False},
        )


def _status_bytes(cm):
    return _bytes(cm, "llm_status.json")


class TestDowngradeDoesNotOverwrite:
    @pytest.mark.parametrize("prior", [CalibrationStatus.FULL, CalibrationStatus.PARTIAL])
    def test_none_keeps_published_bytes_and_logs_downgrade(self, cm, prior):
        generation = _seed_transcript(cm)
        _seed_published(cm, generation, prior)
        before_text = _bytes(cm, "llm_calibrated.txt")
        before_structured = _bytes(cm, "llm_processed.json")
        before_status = _status_bytes(cm)

        sink = LogSink()
        sink_id = loguru_logger.add(sink, level="WARNING")
        try:
            with pytest.raises(llm_ops.CalibrationPublishDowngrade):
                _save(cm, generation, CalibrationStatus.NONE)
        finally:
            loguru_logger.remove(sink_id)

        effective = {"calibration_status": prior}
        assert _bytes(cm, "llm_calibrated.txt") == before_text
        assert _bytes(cm, "llm_processed.json") == before_structured
        assert _status_bytes(cm) == before_status
        assert effective["calibration_status"] == prior
        assert any(
            "calibration-publish-downgrade-skipped" in line for line in sink.lines
        ), "downgrade rejection must log calibration-publish-downgrade-skipped"

    def test_partial_does_not_replace_published_full(self, cm):
        generation = _seed_transcript(cm)
        _seed_published(cm, generation, CalibrationStatus.FULL)
        before_text = _bytes(cm, "llm_calibrated.txt")
        before_structured = _bytes(cm, "llm_processed.json")
        before_status = _status_bytes(cm)

        sink = LogSink()
        sink_id = loguru_logger.add(sink, level="WARNING")
        try:
            with pytest.raises(llm_ops.CalibrationPublishDowngrade):
                _save(
                    cm, generation, CalibrationStatus.PARTIAL, text="PARTIAL replacement"
                )
        finally:
            loguru_logger.remove(sink_id)
        effective = {"calibration_status": CalibrationStatus.FULL}

        assert _bytes(cm, "llm_calibrated.txt") == before_text
        assert _bytes(cm, "llm_processed.json") == before_structured
        assert _status_bytes(cm) == before_status
        assert effective["calibration_status"] == CalibrationStatus.FULL
        assert any(
            "calibration-publish-downgrade-skipped" in line for line in sink.lines
        )

    def test_full_replaces_published_partial(self, cm):
        generation = _seed_transcript(cm, speaker=True)
        _seed_published(cm, generation, CalibrationStatus.PARTIAL, speaker=True)
        effective = _save(
            cm,
            generation,
            CalibrationStatus.FULL,
            speaker=True,
            text="BETTER calibrated text",
            structured={"dialogs": [{"id": 1, "text": "BETTER dialog"}], "speaker_mapping": {"S1": "Alice"}},
        )
        assert _bytes(cm, "llm_calibrated.txt", speaker=True) == b"BETTER calibrated text"
        structured = json.loads(_bytes(cm, "llm_processed.json", speaker=True))
        assert structured["dialogs"][0]["text"] == "BETTER dialog"
        status = json.loads(_bytes(cm, "llm_status.json", speaker=True))
        assert status["calibration_status"] == CalibrationStatus.FULL
        assert effective["calibration_status"] == CalibrationStatus.FULL

    def test_first_run_none_still_persists_placeholder(self, cm):
        generation = _seed_transcript(cm)
        effective = _save(cm, generation, CalibrationStatus.NONE)
        assert _bytes(cm, "llm_calibrated.txt") == NEW_NONE_TEXT.encode()
        status = json.loads(_status_bytes(cm))
        assert status["calibration_status"] == CalibrationStatus.NONE
        assert effective["calibration_status"] == CalibrationStatus.NONE

    def test_same_rank_none_replaces_prior_none(self, cm):
        generation = _seed_transcript(cm)
        _save(cm, generation, CalibrationStatus.NONE, text="first placeholder")
        _save(cm, generation, CalibrationStatus.NONE, text="second placeholder")
        assert _bytes(cm, "llm_calibrated.txt") == b"second placeholder"


class TestFingerprintAndOrder:
    def test_input_change_allows_none_to_replace_full(self, cm):
        """A published FULL draft does not prove a new input is calibrated."""
        generation = _seed_transcript(cm)
        # The published draft was produced from a different input: no candidate
        # fingerprint of the current input can equal this one.
        _seed_published(cm, generation, CalibrationStatus.FULL, fingerprint=FINGERPRINT_B)
        effective = _save(
            cm,
            generation,
            CalibrationStatus.NONE,
            text="fallback for the new input",
        )
        assert _bytes(cm, "llm_calibrated.txt") == b"fallback for the new input"
        status = json.loads(_status_bytes(cm))
        assert status["calibration_status"] == CalibrationStatus.NONE
        layers = status["artifact_provenance"]["layers"]
        assert layers["calibration"]["source_fingerprint"] == _input_fingerprint(cm)
        assert effective["calibration_status"] == CalibrationStatus.NONE

    @pytest.mark.parametrize("prior", [CalibrationStatus.FULL, CalibrationStatus.PARTIAL])
    def test_legacy_published_draft_without_fingerprint_is_protected(self, cm, prior):
        """A published FULL/PARTIAL without source provenance counts as the same
        input: the missing record must not strip the draft of its protection."""
        generation = _seed_transcript(cm)
        _seed_published(cm, generation, prior)
        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=False, exact_variant=True,
        )
        status_path = Path(snapshot["file_path"]) / "llm_status.json"
        payload = json.loads(status_path.read_text(encoding="utf-8"))
        payload.pop("artifact_provenance", None)
        status_path.write_text(json.dumps(payload), encoding="utf-8")
        before_text = _bytes(cm, "llm_calibrated.txt")
        before_status = _status_bytes(cm)

        with pytest.raises(llm_ops.CalibrationPublishDowngrade):
            _save(cm, generation, CalibrationStatus.NONE, text="rewrite without fingerprint")

        assert _bytes(cm, "llm_calibrated.txt") == before_text
        assert _status_bytes(cm) == before_status

    def test_success_then_failed_round_keeps_published_bytes(self, cm):
        generation = _seed_transcript(cm, speaker=True)
        _save(
            cm,
            generation,
            CalibrationStatus.FULL,
            speaker=True,
            text="first success",
            structured={"dialogs": [{"id": 1, "text": "first dialog"}], "speaker_mapping": {"S1": "Alice"}},
        )
        after_success_text = _bytes(cm, "llm_calibrated.txt", speaker=True)
        after_success_structured = _bytes(cm, "llm_processed.json", speaker=True)
        after_success_status = _bytes(cm, "llm_status.json", speaker=True)

        with pytest.raises(llm_ops.CalibrationPublishDowngrade):
            _save(
                cm, generation, CalibrationStatus.NONE, speaker=True, text="later failure",
            )
        assert _bytes(cm, "llm_calibrated.txt", speaker=True) == after_success_text
        assert _bytes(cm, "llm_processed.json", speaker=True) == after_success_structured
        assert _bytes(cm, "llm_status.json", speaker=True) == after_success_status

    def test_superseded_generation_does_not_touch_current_artifacts(self, cm):
        """A late writer from an old generation must not publish into the new one."""
        first = _seed_transcript(cm)
        _seed_published(cm, first, CalibrationStatus.FULL)
        second = cm.save_cache(
            platform=PLATFORM,
            url=URL,
            media_id=MEDIA_ID,
            use_speaker_recognition=False,
            transcript_data="replacement transcript",
            transcript_type="capswriter",
            title="Demo",
            author="Alice",
        )["files_loc"]
        assert second != first
        current_text = _bytes(cm, "llm_calibrated.txt")
        current_status = _status_bytes(cm)

        with pytest.raises(Exception):
            _save(cm, first, CalibrationStatus.NONE, text="stale writer")

        assert cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=False, exact_variant=True,
        )["files_loc"] == second
        assert _bytes(cm, "llm_calibrated.txt") == current_text
        assert _status_bytes(cm) == current_status

    def test_mid_write_failure_keeps_previous_version_consistent(self, cm):
        """Every artifact is staged before anything is replaced: a mid-round
        write failure leaves the published text, structured data and status
        untouched (no half-written mix, and no staged leftovers)."""
        generation = _seed_transcript(cm)
        _seed_published(cm, generation, CalibrationStatus.NONE)
        # Same rank, so this round is allowed to rewrite the text.
        before_text = _bytes(cm, "llm_calibrated.txt")
        before_structured = _bytes(cm, "llm_processed.json")
        before_status = _status_bytes(cm)
        real_save = cm.save_llm_result

        def fail_summary(*args, **kwargs):
            if kwargs.get("llm_type") == "summary":
                return False
            return real_save(*args, **kwargs)

        cm.save_llm_result = fail_summary
        with pytest.raises(OSError):
            with patch.object(llm_ops, "cache_manager", cm):
                llm_ops._save_llm_results(
                    task_id="monotonic-task",
                    platform=PLATFORM,
                    media_id=MEDIA_ID,
                    use_speaker_recognition=False,
                    result_dict={
                        "expected_files_loc": generation,
                        "校对文本": "partially written",
                        "内容总结": "summary that fails to land",
                        "skip_summary": False,
                        "summary_status": SummaryStatus.GENERATED,
                        "chapters_status": None,
                        "calibrate_success": False,
                        "summary_success": True,
                        "stats": {
                            "calibration_status": CalibrationStatus.NONE,
                            "summary_status": SummaryStatus.GENERATED,
                        },
                        "models_used": {},
                        "artifact_sources": {
                            "calibration": {
                                "recipe_version": "calibration-v1",
                                "source_fingerprint": _input_fingerprint(cm),
                                "generation_kind": "formatted_fallback",
                            }
                        },
                    },
                    calibrate_only=False,
                    processing_options={
                        "calibrate": True, "summarize": True, "chapters": False,
                    },
                )

        # Nothing reached its official name: the published version is intact.
        assert _bytes(cm, "llm_calibrated.txt") == before_text
        assert _bytes(cm, "llm_processed.json") == before_structured
        assert _status_bytes(cm) == before_status
        assert not list(_artifact_dir(cm).glob("*.staged"))


class TestAtomicSwap:
    def test_status_stage_failure_publishes_no_artifact(self, cm, monkeypatch):
        """llm_status.json is staged last: if it cannot be written, no artifact
        of this round may be replaced either (all-or-nothing publish)."""
        generation = _seed_transcript(cm, speaker=True)
        _seed_published(cm, generation, CalibrationStatus.FULL, speaker=True)
        before_text = _bytes(cm, "llm_calibrated.txt", speaker=True)
        before_structured = _bytes(cm, "llm_processed.json", speaker=True)
        before_status = _bytes(cm, "llm_status.json", speaker=True)

        original_dumps = artifact_store.json.dumps

        def fail_status(payload, *args, **kwargs):
            if isinstance(payload, dict) and "updated_at" in payload:
                raise RuntimeError("status staging failed")
            return original_dumps(payload, *args, **kwargs)

        monkeypatch.setattr(artifact_store.json, "dumps", fail_status)
        with pytest.raises(RuntimeError, match="status staging failed"):
            _save(
                cm,
                generation,
                CalibrationStatus.FULL,
                speaker=True,
                text="BETTER text that must not be published alone",
                structured={"dialogs": [{"id": 1, "text": "BETTER dialog"}], "speaker_mapping": {"S1": "Alice"}},
            )
        monkeypatch.undo()

        assert _bytes(cm, "llm_calibrated.txt", speaker=True) == before_text
        assert _bytes(cm, "llm_processed.json", speaker=True) == before_structured
        assert _bytes(cm, "llm_status.json", speaker=True) == before_status
        assert not list(_artifact_dir(cm, speaker=True).glob("*.staged"))


class TestPipelineNotifiesFailure:
    def test_recalibration_none_marks_task_failed_and_notifies(self, cm):
        generation = _seed_transcript(cm, speaker=True)
        _seed_published(cm, generation, CalibrationStatus.FULL, speaker=True)
        before_text = _bytes(cm, "llm_calibrated.txt", speaker=True)
        before_structured = _bytes(cm, "llm_processed.json", speaker=True)
        before_status = _bytes(cm, "llm_status.json", speaker=True)

        task_id = cm.create_task(
            url=URL, platform=PLATFORM, media_id=MEDIA_ID,
        )["task_id"]
        cm.update_task_status(task_id, TaskStatus.CALIBRATING)
        router = NotificationSpy()
        coordinator = MagicMock()
        # The publish guard reuses the hit judgment's fingerprint, which mixes in
        # the coordinator's selected models: the stub must report the same config
        # the fixture seeded with.
        coordinator.config.get_models.return_value = (
            llm_ops.llm_coordinator.config.get_models()
        )
        coordinator.process.return_value = {
            "calibrated_text": "fallback that must not publish",
            "summary_text": None,
            "stats": {
                "calibration_status": CalibrationStatus.NONE,
                "calibration_stats": {"total_chunks": 1, "fallback_count": 1},
                "summary_status": None,
            },
            "structured_data": {
                "dialogs": [{"id": 1, "text": "fallback dialog"}],
                "speaker_mapping": {"S1": "Placeholder"},
            },
            "models_used": {},
            "artifact_sources": {
                "calibration": {
                    "recipe_version": "calibration-v1",
                    "source_fingerprint": _input_fingerprint(cm, speaker=True),
                    "generation_kind": "formatted_fallback",
                }
            },
        }
        task = {
            "task_id": task_id,
            "url": URL,
            "display_url": URL,
            "platform": PLATFORM,
            "media_id": MEDIA_ID,
            "expected_files_loc": generation,
            "video_title": "Demo",
            "author": "Alice",
            "description": "",
            "transcript": "raw",
            "use_speaker_recognition": True,
            "transcription_data": {"segments": [{"text": "raw", "speaker": "S1"}]},
            "is_generic": False,
            "notification_channel": None,
            "notification_webhooks": {},
            "processing_options": {"calibrate": True, "summarize": False, "chapters": False},
            "calibrate_only": True,
        }
        queue = MagicMock()
        ctxs = [
            patch.object(llm_ops, "cache_manager", cm),
            patch.object(llm_ops, "llm_coordinator", coordinator),
            patch.object(llm_ops, "llm_task_queue", queue),
            patch.object(llm_ops, "get_notification_router", lambda: router),
            patch.object(llm_ops, "_generate_title_if_needed", lambda t, title, tr: title),
            patch.object(llm_ops, "_prepare_llm_content", lambda t, tr, spk: tr),
            patch.object(llm_ops, "config", {"llm": {}}),
        ]
        for ctx in ctxs:
            ctx.start()
        try:
            llm_ops._handle_llm_task(task)
        finally:
            for ctx in ctxs:
                ctx.stop()

        assert _bytes(cm, "llm_calibrated.txt", speaker=True) == before_text
        assert _bytes(cm, "llm_processed.json", speaker=True) == before_structured
        assert _bytes(cm, "llm_status.json", speaker=True) == before_status
        row = cm.get_task_by_id(task_id)
        assert row["status"] == TaskStatus.FAILED
        assert router.calls, "the failed round must notify"
        notified = router.calls[0]
        assert notified.get("status") == "【任务失败】"
        blob = " ".join(str(value) for value in notified.values())
        assert "calibration-publish-downgrade-skipped" in blob
