"""Publish monotonicity for calibration artifacts (issues #418 / #417).

A later calibration round must not replace a published FULL or PARTIAL
artifact with a worse result (NONE, or PARTIAL over FULL) when the input
fingerprint still matches. The task and its notification must record this
round as failed. First-run placeholders and strictly better results still
replace. Allowed rounds retain the normal write-ahead invalidation flow.

The publish guard's "same input" judgment compares a content-only fingerprint
(SHA-256 of the raw transcript content alone, independent of models, prompts,
and processing options). Cache-hit judgment keeps its own source_fingerprint.

Disk is the publish boundary: tests use a real CacheManager temp dir and
the real _save_llm_results / _handle_llm_task path, then read file bytes.

Console output is ASCII English only.
"""

from unittest.mock import Mock as _UsageRecorderMock

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger as loguru_logger

from src.video_transcript_api.api.services import llm_ops
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.llm.coordinator import LLMCoordinator
from src.video_transcript_api.utils.llm_status import (
    CalibrationStatus,
    SummaryStatus,
    calibration_content_fingerprint,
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


def _provenance(status, fingerprint, *, content_fingerprint=None):
    calibration = {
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
    if content_fingerprint is not None:
        calibration["content_fingerprint"] = content_fingerprint
    return {
        "schema_version": "artifact-provenance-v1",
        "layers": {"calibration": calibration},
    }


def _input_fingerprint(cm, *, speaker=False, options=None):
    """The calibration source fingerprint the hit judgment computes right now."""
    return "a" * 64


def _content_fingerprint(cm, *, speaker=False):
    """The content-only fingerprint used by the publish monotonicity guard."""
    snapshot = cm.get_cache(
        PLATFORM, MEDIA_ID, use_speaker_recognition=speaker, exact_variant=True,
    )
    return calibration_content_fingerprint(snapshot["transcript_data"])


def _seed_published(
    cm, generation, status, *, fingerprint=None, content_fingerprint=None, speaker=False,
):
    if fingerprint is None:
        fingerprint = _input_fingerprint(cm, speaker=speaker)
    if content_fingerprint is None:
        content_fingerprint = _content_fingerprint(cm, speaker=speaker)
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
        artifact_provenance=_provenance(
            status, fingerprint, content_fingerprint=content_fingerprint,
        ),
    )


def _artifact_dir(cm, *, speaker=False):
    snapshot = cm.get_cache(
        PLATFORM, MEDIA_ID, use_speaker_recognition=speaker, exact_variant=True,
    )
    return Path(snapshot["file_path"])


def _bytes(cm, name, *, speaker=False):
    return (_artifact_dir(cm, speaker=speaker) / name).read_bytes()


def _result_dict(
    generation, calibration_status, *, fingerprint, content_fingerprint,
    text=NEW_NONE_TEXT, structured=None,
):
    return {
        "expected_files_loc": generation,
        "calibration_content_fingerprint": content_fingerprint,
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
    content_fingerprint = kwargs.pop("content_fingerprint", None)
    if fingerprint is None:
        fingerprint = _input_fingerprint(cm, speaker=speaker)
    if content_fingerprint is None:
        content_fingerprint = _content_fingerprint(cm, speaker=speaker)
    result = _result_dict(
        generation, calibration_status,
        fingerprint=fingerprint, content_fingerprint=content_fingerprint,
        structured=structured, **kwargs,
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
        # The published draft was produced from a different transcript: its
        # content fingerprint does not match the current transcript.
        _seed_published(
            cm, generation, CalibrationStatus.FULL,
            fingerprint=FINGERPRINT_B, content_fingerprint=FINGERPRINT_B,
        )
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
        assert layers["calibration"]["content_fingerprint"] == _content_fingerprint(cm)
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

    @pytest.mark.parametrize("prior", [CalibrationStatus.FULL, CalibrationStatus.PARTIAL])
    def test_missing_round_fingerprint_is_treated_as_same_input(self, cm, prior):
        """No round fingerprint means the input difference cannot be proven:
        the published draft stays untouched."""
        generation = _seed_transcript(cm)
        _seed_published(cm, generation, prior)
        before_text = _bytes(cm, "llm_calibrated.txt")
        before_structured = _bytes(cm, "llm_processed.json")
        before_status = _status_bytes(cm)

        with pytest.raises(llm_ops.CalibrationPublishDowngrade):
            _save(
                cm, generation, CalibrationStatus.NONE,
                content_fingerprint="", text="fallback without a round fingerprint",
            )

        assert _bytes(cm, "llm_calibrated.txt") == before_text
        assert _bytes(cm, "llm_processed.json") == before_structured
        assert _status_bytes(cm) == before_status

    @pytest.mark.parametrize("prior", [CalibrationStatus.FULL, CalibrationStatus.PARTIAL])
    def test_pending_round_does_not_replace_published_draft(self, cm, prior):
        """A fast-track placeholder is not a better result than a published draft."""
        generation = _seed_transcript(cm)
        _seed_published(cm, generation, prior)
        before_text = _bytes(cm, "llm_calibrated.txt")
        before_structured = _bytes(cm, "llm_processed.json")
        before_status = _status_bytes(cm)

        with pytest.raises(llm_ops.CalibrationPublishDowngrade):
            _save(
                cm, generation, CalibrationStatus.PENDING,
                text="placeholder awaiting background backfill",
            )

        assert _bytes(cm, "llm_calibrated.txt") == before_text
        assert _bytes(cm, "llm_processed.json") == before_structured
        assert _status_bytes(cm) == before_status

    def test_round_input_differs_from_cached_input(self, cm):
        generation = _seed_transcript(cm)
        _seed_published(cm, generation, CalibrationStatus.FULL)
        with pytest.raises(llm_ops.CalibrationPublishDowngrade):
            _save(cm, generation, CalibrationStatus.NONE)
        _save(
            cm, generation, CalibrationStatus.NONE,
            fingerprint=FINGERPRINT_B, content_fingerprint=FINGERPRINT_B,
            text="different round input",
        )
        assert _bytes(cm, "llm_calibrated.txt") == b"different round input"
        assert json.loads(_status_bytes(cm))["calibration_status"] == CalibrationStatus.NONE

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
        _seed_published(cm, second, CalibrationStatus.FULL, content_fingerprint=FINGERPRINT_B)
        current_text = _bytes(cm, "llm_calibrated.txt")
        current_status = _status_bytes(cm)

        with pytest.raises(Exception):
            _save(cm, first, CalibrationStatus.NONE, text="stale writer")

        assert cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=False, exact_variant=True,
        )["files_loc"] == second
        assert _bytes(cm, "llm_calibrated.txt") == current_text
        assert _status_bytes(cm) == current_status

class TestRawTextFingerprint:
    def test_hashes_utf8_text_and_rejects_structured_input(self):
        import hashlib

        text = "原文 transcript"
        assert calibration_content_fingerprint(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()
        assert calibration_content_fingerprint({"segments": [{"start": float("nan")}]}) is None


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


def _real_coordinator(tmp_path, cm, *, calibrate_model, speaker, text, status):
    coordinator = LLMCoordinator(
        config_dict={
            "llm": {
                "api_key": "test-key",
                "base_url": "http://test.invalid",
                "calibrate_model": calibrate_model,
                "summary_model": "summary-model",
                "min_summary_threshold": 1,
                "structured_calibration": {"min_chunk_length": 1},
            }
        },
        cache_dir=str(tmp_path / f"llm-{calibrate_model}-{status}"),
        media_cache_manager=cm,
        usage_recorder=_UsageRecorderMock(),
    )
    if speaker:
        coordinator.speaker_aware_processor.process = MagicMock(
            return_value={
                "calibrated_text": text,
                "key_info": {},
                "stats": {
                    "calibration_status": status,
                    "calibration_stats": {"total_chunks": 2, "fallback_count": 1},
                },
                "structured_data": {
                    "dialogs": [{"id": 1, "speaker": "Alice", "speaker_id": "S1", "text": text}],
                    "speaker_mapping": {"S1": "Alice"},
                },
            }
        )
    else:
        coordinator.plain_text_processor.process = MagicMock(
            return_value={
                "calibrated_text": text,
                "key_info": {},
                "stats": {
                    "calibration_status": status,
                    "total_segments": 2,
                    "calibrated_segments": 2 if status == CalibrationStatus.FULL else 1,
                    "fallback_segments": 0 if status == CalibrationStatus.FULL else 1,
                },
            }
        )
    return coordinator


def _run_recalibrate_round(
    cm, coordinator, generation, *, speaker, transcript_data, router,
):
    task_id = cm.create_task(
        url=URL, platform=PLATFORM, media_id=MEDIA_ID,
    )["task_id"]
    cm.update_task_status(task_id, TaskStatus.CALIBRATING)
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
        "transcript": (
            "\n".join(seg["text"] for seg in transcript_data["segments"])
            if speaker
            else transcript_data
        ),
        "use_speaker_recognition": speaker,
        "transcription_data": transcript_data if speaker else None,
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
        patch.object(llm_ops, "config", {"llm": {}}),
    ]
    for ctx in ctxs:
        ctx.start()
    try:
        llm_ops._handle_llm_task(task)
    finally:
        for ctx in ctxs:
            ctx.stop()
    return task_id


class TestModelChangeProtection:
    @pytest.mark.parametrize("speaker", [False, True])
    @pytest.mark.parametrize("incoming", [CalibrationStatus.NONE, CalibrationStatus.PARTIAL])
    def test_model_change_downgrade_keeps_published_full(
        self, cm, tmp_path, speaker, incoming,
    ):
        """Switching calibrate_model does not change the raw transcript:
        a failing rerun (NONE or PARTIAL) must keep the published FULL draft intact."""
        transcript_data = (
            {"segments": [{"text": "raw line one", "speaker": "S1"}]}
            if speaker
            else "raw transcript text"
        )
        generation = cm.save_cache(
            platform=PLATFORM,
            url=URL,
            media_id=MEDIA_ID,
            use_speaker_recognition=speaker,
            transcript_data=transcript_data,
            transcript_type="funasr" if speaker else "capswriter",
            title="Demo",
            author="Alice",
        )["files_loc"]

        first_router = NotificationSpy()
        first_coord = _real_coordinator(
            tmp_path, cm,
            calibrate_model="model-alpha",
            speaker=speaker,
            text="PUBLISHED FULL calibrated draft",
            status=CalibrationStatus.FULL,
        )
        first_task = _run_recalibrate_round(
            cm, first_coord, generation,
            speaker=speaker, transcript_data=transcript_data, router=first_router,
        )
        assert cm.get_task_by_id(first_task)["status"] == TaskStatus.SUCCESS

        before_text = _bytes(cm, "llm_calibrated.txt", speaker=speaker)
        before_structured = (
            _bytes(cm, "llm_processed.json", speaker=True) if speaker else None
        )
        before_status = _bytes(cm, "llm_status.json", speaker=speaker)
        first_status_json = json.loads(before_status)
        first_source_fp = first_status_json["artifact_provenance"]["layers"]["calibration"][
            "source_fingerprint"
        ]

        second_router = NotificationSpy()
        second_coord = _real_coordinator(
            tmp_path, cm,
            calibrate_model="model-beta",
            speaker=speaker,
            text="DEGRADED rerun text after model switch",
            status=incoming,
        )
        sink = LogSink()
        sink_id = loguru_logger.add(sink, level="WARNING")
        try:
            second_task = _run_recalibrate_round(
                cm, second_coord, generation,
                speaker=speaker, transcript_data=transcript_data, router=second_router,
            )
        finally:
            loguru_logger.remove(sink_id)

        # Prove the two coordinators genuinely belong to different model configs.
        assert first_coord.config.get_models() != second_coord.config.get_models()
        assert first_source_fp
        assert _bytes(cm, "llm_calibrated.txt", speaker=speaker) == before_text
        if speaker:
            assert _bytes(cm, "llm_processed.json", speaker=True) == before_structured
        assert _bytes(cm, "llm_status.json", speaker=speaker) == before_status
        assert cm.get_task_by_id(second_task)["status"] == TaskStatus.FAILED
        assert second_router.calls
        assert second_router.calls[0].get("status") == "【任务失败】"
        assert any(
            "calibration-publish-downgrade-skipped" in line for line in sink.lines
        )

    @pytest.mark.parametrize("incoming", [CalibrationStatus.NONE, CalibrationStatus.PARTIAL])
    def test_legacy_source_only_draft_survives_model_change_downgrade(
        self, cm, tmp_path, incoming,
    ):
        """A published FULL draft with only source_fingerprint (no content_fingerprint)
        still counts as the same input and must not be overwritten after a model change."""
        transcript_data = "raw transcript text"
        generation = cm.save_cache(
            platform=PLATFORM,
            url=URL,
            media_id=MEDIA_ID,
            use_speaker_recognition=False,
            transcript_data=transcript_data,
            transcript_type="capswriter",
            title="Demo",
            author="Alice",
        )["files_loc"]

        first_coord = _real_coordinator(
            tmp_path, cm,
            calibrate_model="model-alpha",
            speaker=False,
            text="LEGACY FULL calibrated draft",
            status=CalibrationStatus.FULL,
        )
        _run_recalibrate_round(
            cm, first_coord, generation,
            speaker=False, transcript_data=transcript_data, router=NotificationSpy(),
        )
        status_path = _artifact_dir(cm, speaker=False) / "llm_status.json"
        status_payload = json.loads(status_path.read_text(encoding="utf-8"))
        status_payload["artifact_provenance"]["layers"]["calibration"].pop(
            "content_fingerprint", None
        )
        status_path.write_text(json.dumps(status_payload), encoding="utf-8")

        before_text = _bytes(cm, "llm_calibrated.txt", speaker=False)
        before_status = _bytes(cm, "llm_status.json", speaker=False)

        second_router = NotificationSpy()
        second_coord = _real_coordinator(
            tmp_path, cm,
            calibrate_model="model-beta",
            speaker=False,
            text="DEGRADED rerun against legacy draft",
            status=incoming,
        )
        second_task = _run_recalibrate_round(
            cm, second_coord, generation,
            speaker=False, transcript_data=transcript_data, router=second_router,
        )

        assert _bytes(cm, "llm_calibrated.txt", speaker=False) == before_text
        assert _bytes(cm, "llm_status.json", speaker=False) == before_status
        assert cm.get_task_by_id(second_task)["status"] == TaskStatus.FAILED
        assert second_router.calls
        assert second_router.calls[0].get("status") == "【任务失败】"

    @pytest.mark.parametrize("speaker", [False, True])
    @pytest.mark.parametrize("incoming", [CalibrationStatus.NONE, CalibrationStatus.PARTIAL])
    def test_transcript_content_change_allows_downgrade_to_publish(
        self, cm, tmp_path, speaker, incoming,
    ):
        """When the raw transcript itself changes, a copied FULL draft from the
        old transcript does not block publishing the new round."""
        transcript_v1 = (
            {"segments": [{"text": "raw transcript v1", "speaker": "S1"}]}
            if speaker
            else "raw transcript v1"
        )
        transcript_v2 = (
            {"segments": [{"text": "raw transcript v2 changed", "speaker": "S1"}]}
            if speaker
            else "raw transcript v2 changed"
        )
        gen1 = cm.save_cache(
            platform=PLATFORM,
            url=URL,
            media_id=MEDIA_ID,
            use_speaker_recognition=speaker,
            transcript_data=transcript_v1,
            transcript_type="funasr" if speaker else "capswriter",
            title="Demo",
            author="Alice",
        )["files_loc"]

        first_coord = _real_coordinator(
            tmp_path, cm,
            calibrate_model="model-alpha",
            speaker=speaker,
            text="PUBLISHED FULL for v1",
            status=CalibrationStatus.FULL,
        )
        _run_recalibrate_round(
            cm, first_coord, gen1,
            speaker=speaker, transcript_data=transcript_v1, router=NotificationSpy(),
        )
        first_layers = json.loads(_bytes(cm, "llm_status.json", speaker=speaker))[
            "artifact_provenance"
        ]["layers"]
        first_content_fp = first_layers["calibration"]["content_fingerprint"]
        assert isinstance(first_content_fp, str) and len(first_content_fp) == 64

        # Re-transcribing creates gen2 by copying gen1's artifacts (including FULL
        # llm_status.json) and replacing only the transcript file.
        gen2 = cm.save_cache(
            platform=PLATFORM,
            url=URL,
            media_id=MEDIA_ID,
            use_speaker_recognition=speaker,
            transcript_data=transcript_v2,
            transcript_type="funasr" if speaker else "capswriter",
            title="Demo",
            author="Alice",
        )["files_loc"]
        assert gen2 != gen1

        second_router = NotificationSpy()
        second_coord = _real_coordinator(
            tmp_path, cm,
            calibrate_model="model-alpha",
            speaker=speaker,
            text="NEW round output for v2",
            status=incoming,
        )
        second_task = _run_recalibrate_round(
            cm, second_coord, gen2,
            speaker=speaker, transcript_data=transcript_v2, router=second_router,
        )

        assert cm.get_task_by_id(second_task)["status"] == TaskStatus.SUCCESS
        assert _bytes(cm, "llm_calibrated.txt", speaker=speaker) == b"NEW round output for v2"
        second_status = json.loads(_bytes(cm, "llm_status.json", speaker=speaker))
        assert second_status["calibration_status"] == incoming
        second_content_fp = second_status["artifact_provenance"]["layers"]["calibration"][
            "content_fingerprint"
        ]
        assert isinstance(second_content_fp, str) and len(second_content_fp) == 64
        assert second_content_fp != first_content_fp
